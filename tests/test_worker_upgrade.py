"""Offline unit tests for `code_mower.worker_upgrade` preflight and convergence checks."""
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

from code_mower import runners, worker, worker_drain, worker_service, worker_upgrade  # noqa: E402

SECRET_TOKEN, DRAIN_TOKEN, GATE_URL = "cmw-secret-tok-999", "drain-cas-tok-777", "https://gate.example.com"
DRAIN_ID, OTHER_DRAIN_ID = "1111222233334444", "aaaa222233334444"


def _dres(wid: str = "*", reason: str = "r", *, drained: bool = True, in_flight: int = 0, tok: str = DRAIN_TOKEN, did: str = DRAIN_ID) -> dict[str, Any]:
    return {"ok": True, "worker_id": wid, "draining": True, "drained": drained, "in_flight_jobs": in_flight, "reason": reason, "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did, "drain_token": tok}


def _upd_ok(wid: str = "mac-1", ver: str = "3.2.0", host: str | None = "mac-mini.local", *, restarted: bool = True, running: bool = True, cp_url: str = GATE_URL, auth_ready: bool = True, status: str = "updated") -> dict[str, Any]:
    return {"ok": True, "status": status, "host": host or "local", "before_version": "3.1.0", "after_version": ver, "restart": {"ok": True, "restarted": restarted}, "service": {"ok": True, "healthy": True, "running": running, "version": ver, "worker_id": wid, "control_plane_url": cp_url, "control_plane_auth_ready": auth_ready}}


def _host_ok(wid: str = "mac-1", ver: str = "3.1.0", url: str = GATE_URL, *, cp_ok: bool = True, worker_online: bool = True) -> dict[str, Any]:
    return {"ok": True, "healthy": True, "running": True, "control_plane_auth_ready": True, "control_plane_checked": cp_ok, "control_plane_ok": cp_ok, "control_plane": {"ok": cp_ok, "worker_status": {"ok": cp_ok, "worker_online": worker_online}}, "worker_id": wid, "control_plane_url": url, "version": ver}


def _status_snap(workers: list[dict[str, Any]], *, draining: list[dict[str, Any]] | None = None, global_draining: bool = False) -> dict[str, Any]:
    d_list = draining or []
    in_flight = sum(int(w.get("in_flight_jobs", 0)) for w in workers)
    return {"schema": worker_drain.WORKER_STATUS_SCHEMA, "draining": bool(d_list), "global_draining": global_draining, "drained": global_draining and in_flight == 0, "in_flight_jobs": in_flight, "draining_workers": d_list, "workers": workers}


def _wrow(wid: str, ver: str, seen: float, *, stale: bool = False, status: str = "online", draining: bool = False, drained: bool = False, active_jobs: int = 0) -> dict[str, Any]:
    return {"worker_id": wid, "version": ver, "last_seen_at": seen, "stale": stale, "status": status, "in_flight_jobs": 0, "active_jobs": active_jobs, "draining": draining, "drained": drained}


class WorkerUpgradeChecksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_preflight_checks_service_env_loopback_running_version_and_ssh_env(self) -> None:
        seen_kw, cp_called = [], [0]
        with mock.patch.object(worker_service, "run_worker_service_status", side_effect=lambda **kw: (seen_kw.append((kw.get("env_file"), kw.get("check_control_plane"), kw.get("control_plane_url"), kw.get("http_get"))), _host_ok())[1]), mock.patch.object(worker_drain, "fetch_worker_status", side_effect=lambda *_a, **_kw: (cp_called.__setitem__(0, cp_called[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 50.0)]))[1]):
            wid, err = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=f"{GATE_URL}/", token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", env={}, home=self.tmp)
        self.assertEqual((wid, err, seen_kw, cp_called[0]), ("mac-1", None, [(None, True, GATE_URL, None)], 1))
        # Local http://localhost credential verification disables HTTP proxies via _no_proxy_http_get.
        loc_getters: list[Any] = []
        with mock.patch.object(worker_service, "run_worker_service_status", side_effect=lambda **kw: (loc_getters.append(kw.get("http_get")), _host_ok(url="http://127.0.0.1:8080"))[1]), mock.patch.object(worker_drain, "fetch_worker_status", return_value=_status_snap([_wrow("mac-1", "3.1.0", 50.0)])):
            wid_loc, err_loc = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url="http://127.0.0.1:8080", token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", allow_insecure_localhost=True, env={}, home=self.tmp)
        self.assertEqual((wid_loc, err_loc, loc_getters), ("mac-1", None, [worker_upgrade._no_proxy_http_get]))
        # Unverified, failing, or contradictory host-side control-plane registration fails closed when check_control_plane=True.
        _, err_cred = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(cp_ok=False), status_fn=lambda *_a, **_kw: self.fail("must fail before drain check"))
        self.assertIn("credential check failed", err_cred or "")
        _, err_contra = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(worker_online=False), status_fn=lambda *_a, **_kw: self.fail("must fail before drain check"))
        self.assertIn("not confirm worker is registered online", err_contra or "")
        _, err_nocp = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", worker_status_fn=lambda **_kw: {k: v for k, v in _host_ok().items() if k != "control_plane"}, status_fn=lambda *_a, **_kw: self.fail("must fail before drain check"))
        self.assertIn("not confirm worker is registered online", err_nocp or "")

        for bad_st, expected in (
            ({**_host_ok(), "healthy": False, "issues": ["launchd down"]}, "launchd down"),
            ({**_host_ok(), "running": False}, "not verified running"),
            ({**_host_ok(), "control_plane_url_conflict": True}, "conflicting control_plane_url"),
            ({k: v for k, v in _host_ok().items() if k != "control_plane_auth_ready"}, "not auth-ready"),
            (_host_ok(url="https://other.example.com"), "control-plane mismatch"),
            (_host_ok(wid="mac-2"), "worker_id mismatch"),
            (_host_ok(wid="*"), "wildcard worker_id"),
            (_host_ok(wid="bad id.."), "invalid worker_id"),
            (_host_ok(ver="9.0.0"), "ahead of target"),
            ({k: v for k, v in _host_ok().items() if k != "version"}, "missing or invalid version"),
            (_host_ok(ver="not-a-ver"), "missing or invalid version"),
        ):
            _, err_bad = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id=("mac-1" if "worker_id" in expected else "*"), target_version="3.2.0", check_control_plane=False, worker_status_fn=lambda _st=bad_st, **_kw: _st)
            self.assertIn(expected, err_bad or "")

        # Active drain, unregistered worker, and live running worker ahead of target_version all fail closed.
        _, err_dr = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="mac-1", target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=lambda *_a, **_kw: _status_snap([], draining=[{"worker_id": "*", "reason": "ops", "requested_by": "alice", "requested_at": 5.0, "drain_id": OTHER_DRAIN_ID}], global_draining=True))
        self.assertIn("already active", err_dr or "")
        _, err_unreg = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="mac-1", target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=lambda *_a, **_kw: _status_snap([_wrow("other-1", "3.1.0", 50.0)]))
        self.assertIn("not registered", err_unreg or "")
        _, err_run_ahead = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="mac-1", target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(ver="3.1.0"), status_fn=lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.5.0", 50.0)]))
        self.assertIn("running worker version 3.5.0 is ahead", err_run_ahead or "")
        # Explicit --version allows intentional pin even when running worker is ahead.
        wid_pin, err_pin = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="mac-1", target_version="3.2.0", explicit_version=True, worker_status_fn=lambda **_kw: _host_ok(ver="3.1.0"), status_fn=lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.5.0", 50.0)]))
        self.assertEqual((wid_pin, err_pin), ("mac-1", None))

        # SSH runner strips CODE_MOWER_WORKER_TOKEN; remote loopback URLs rejected across HTTP/HTTPS/IPv4/IPv6.
        ssh_envs: list[dict[str, str]] = []
        wid_ssh, err_ssh = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", check_control_plane=False, run=lambda cmd, **kw: (ssh_envs.append(dict(kw.get("env") or {})), mock.Mock(returncode=0, stdout=json.dumps({"action": "service.status", **_host_ok()}), stderr=""))[1], env={"PATH": "/usr/bin", worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}, home=self.tmp)
        self.assertEqual((wid_ssh, err_ssh, worker.WORKER_TOKEN_ENV_KEY in ssh_envs[0]), ("mac-1", None, False))
        for loop_url in ("http://127.0.0.1:8080", "https://127.0.0.1:8443", "https://localhost.:8443", "https://foo.localhost.:8443", "https://%6cocalhost:8443", "https://127%2e0%2e0%2e1:8443", "https://0.0.0.0:8443", "https://[::]:8443", "https://[::ffff:0.0.0.0]:8443", "https://127.1:8443", "https://2130706433:8443", "https://[::ffff:127.0.0.1]:8443", "https://[::1]:8443"):
            _, err_loop = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=loop_url, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", allow_insecure_localhost=True, check_control_plane=False, worker_status_fn=lambda _u=loop_url, **_kw: _host_ok(url=_u))
            self.assertIsNotNone(err_loop, msg=f"url={loop_url}")

    def test_convergence_requires_fresh_post_offline_non_draining_heartbeat_and_blocks_collisions(self) -> None:
        # 1. Rotated worker_id waits for old_wid confirmed offline AND drain cleared AND valid target heartbeat barrier before accepting strictly newer heartbeat.
        snaps = [
            _status_snap([_wrow("mac-1", "3.1.0", 95.0)]),  # old still online at 95.0 (max_old_seen=95.0)
            _status_snap([_wrow("mac-1", "3.1.0", 90.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 120.0)]),  # regressing offline timestamp 90 < 95 fails closed!
            _status_snap([_wrow("mac-1", "3.1.0", 95.0, stale=False, status="unknown"), _wrow("mac-2", "3.2.0", 120.0)]),  # ambiguous old_wid liveness fails closed
            _status_snap([_wrow("mac-1", "3.1.0", 95.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 130.0, draining=True, drained=True)]),  # draining records min_seen=130.0
            _status_snap([_wrow("mac-1", "3.1.0", 95.0, stale=True, status="stale")]),  # target_row absent -> barrier MUST NOT clear yet!
            _status_snap([_wrow("mac-1", "3.1.0", 95.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 135.0, draining=False)]),  # valid heartbeat clears barrier & snapshots min_seen=135.0
            _status_snap([_wrow("mac-1", "3.1.0", 95.0, stale=True, status="stale")]),  # target disappears -> resets barrier!
            _status_snap([_wrow("mac-1", "3.1.0", 95.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 138.0, draining=False)]),  # re-clears barrier at 138.0 (must not converge yet!)
            _status_snap([_wrow("mac-1", "3.1.0", 95.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 140.0, draining=False)]),  # strictly fresher AFTER re-cleared barrier!
        ]
        now = [0.0]
        ok = worker_upgrade.wait_worker_converged(lambda *_a, **_kw: snaps.pop(0), GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-2", target_version="3.2.0", pre_upgrade_seen={"mac-1": 90.0}, pre_upgrade_online={"mac-1"}, timeout_seconds=20.0, sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0])
        self.assertEqual((ok, snaps), (True, []))
        self.assertGreaterEqual(worker_upgrade.DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS, 180.0)

        # Ambiguous, omitted, invalid-timestamp, or regressing-timestamp old_wid never converges on rotated worker IDs.
        for bad_old_rows in (
            [{"worker_id": "mac-1", "version": "3.1.0", "last_seen_at": 90.0, "stale": None, "status": "unknown"}],
            [{"worker_id": "mac-1", "version": "3.1.0", "last_seen_at": float("nan"), "stale": True, "status": "stale"}],
            [{"worker_id": "mac-1", "version": "3.1.0", "last_seen_at": 85.0, "stale": True, "status": "stale"}],  # 85.0 < baseline 90.0
            [],
        ):
            amb_now, amb_seen = [0.0], [140.0]
            self.assertFalse(worker_upgrade.wait_worker_converged(lambda *_a, _br=bad_old_rows, _as=amb_seen, **_kw: (_as.__setitem__(0, _as[0] + 5.0), _status_snap([*_br, _wrow("mac-2", "3.2.0", _as[0])]))[1], GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-2", target_version="3.2.0", pre_upgrade_seen={"mac-1": 90.0}, pre_upgrade_online={"mac-1"}, timeout_seconds=8.0, sleep=lambda s, _an=amb_now: _an.__setitem__(0, _an[0] + s), monotonic=lambda _an=amb_now: _an[0]))
            self.assertGreaterEqual(amb_seen[0], 160.0)
        # Regressing below a dynamically observed high-water mark (92.0 < observed 95.0, even though 92.0 > baseline 90.0) also fails closed.
        hw_now, hw_calls = [0.0], [0]
        self.assertFalse(worker_upgrade.wait_worker_converged(lambda *_a, **_kw: (hw_calls.__setitem__(0, hw_calls[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if hw_calls[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 92.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 130.0 + hw_calls[0] * 5.0)]))[1], GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-2", target_version="3.2.0", pre_upgrade_seen={"mac-1": 90.0}, pre_upgrade_online={"mac-1"}, timeout_seconds=8.0, sleep=lambda s: hw_now.__setitem__(0, hw_now[0] + s), monotonic=lambda: hw_now[0]))
        self.assertGreaterEqual(hw_calls[0], 4)

        # Active target drain marker in draining_workers blocks convergence even if row.draining is False, requiring a fresh heartbeat after marker clears.
        mk_snaps = [
            _status_snap([_wrow("mac-1", "3.2.0", 110.0, draining=False)], draining=[{"worker_id": "mac-1", "reason": "ops", "requested_by": "alice", "requested_at": 5.0, "drain_id": OTHER_DRAIN_ID}]),
            _status_snap([_wrow("mac-1", "3.2.0", 115.0, draining=False)]),
            _status_snap([_wrow("mac-1", "3.2.0", 120.0, draining=False)]),
        ]
        mk_now = [0.0]
        self.assertTrue(worker_upgrade.wait_worker_converged(lambda *_a, **_kw: mk_snaps.pop(0), GATE_URL, SECRET_TOKEN, wid="mac-1", old_wid="mac-1", expected_wid="mac-1", target_version="3.2.0", pre_upgrade_seen={"mac-1": 100.0}, timeout_seconds=15.0, sleep=lambda s: mk_now.__setitem__(0, mk_now[0] + s), monotonic=lambda: mk_now[0]))
        self.assertEqual(mk_snaps, [])

        # Same-ID convergence advances min_seen independently on version mismatches AND on non-online target rows, rejecting regressing timestamps.
        for block_row in (_wrow("mac-1", "3.1.0", 115.0), _wrow("mac-1", "3.2.0", 115.0, stale=True, status="stale")):
            same_snaps = [
                _status_snap([block_row]),  # wrong version OR non-online target advances min_seen=115.0 and holds barrier
                _status_snap([_wrow("mac-1", "3.2.0", 110.0)]),  # regressing timestamp clears barrier at 115.0 (max(115, 110))
                _status_snap([_wrow("mac-1", "3.2.0", 114.0)]),  # still <= 115.0 -> rejected!
                _status_snap([_wrow("mac-1", "3.2.0", 120.0)]),  # strictly > 115.0 -> converges!
            ]
            same_now = [0.0]
            self.assertTrue(worker_upgrade.wait_worker_converged(lambda *_a, _s=same_snaps, **_kw: _s.pop(0), GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-1", target_version="3.2.0", pre_upgrade_seen={"mac-1": 100.0}, timeout_seconds=15.0, sleep=lambda s, _n=same_now: _n.__setitem__(0, _n[0] + s), monotonic=lambda _n=same_now: _n[0]))
            self.assertEqual(same_snaps, [])

        # 2. Pre-loop guards (missing same-ID baseline, missing pre_upgrade_online, active collision) fail closed BEFORE polling; heartbeat <= old_wid fails across multiple increasing polls; stale historical ID allowed once fresher.
        fail_poll = lambda *_a, **_kw: self.fail("must fail closed before polling")  # noqa: E731
        self.assertFalse(worker_upgrade.wait_worker_converged(fail_poll, GATE_URL, SECRET_TOKEN, wid="*", old_wid=None, expected_wid="mac-2", target_version="3.2.0", pre_upgrade_seen={"mac-1": 90.0}, pre_upgrade_online={"mac-1"}, timeout_seconds=5.0))
        self.assertIsNone(worker_upgrade._finite_float(10**400))
        for bad_base in ({"mac-1": float("nan")}, {"mac-1": True}, {"mac-1": "bad"}, {"mac-1": None}):
            self.assertFalse(worker_upgrade.wait_worker_converged(fail_poll, GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-1", target_version="3.2.0", pre_upgrade_seen=bad_base, timeout_seconds=5.0))
        self.assertFalse(worker_upgrade.wait_worker_converged(fail_poll, GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-1", target_version="3.2.0", pre_upgrade_seen={}, timeout_seconds=5.0))
        self.assertFalse(worker_upgrade.wait_worker_converged(fail_poll, GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-2", target_version="3.2.0", pre_upgrade_seen={"mac-1": 90.0}, pre_upgrade_online=None, timeout_seconds=5.0))
        self.assertFalse(worker_upgrade.wait_worker_converged(fail_poll, GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-2", target_version="3.2.0", pre_upgrade_seen={}, pre_upgrade_online={"mac-1"}, timeout_seconds=5.0))
        self.assertFalse(worker_upgrade.wait_worker_converged(fail_poll, GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-2", target_version="3.2.0", pre_upgrade_seen={"mac-1": 90.0}, pre_upgrade_online="mac-1", timeout_seconds=5.0))  # type: ignore[arg-type]
        self.assertFalse(worker_upgrade.wait_worker_converged(fail_poll, GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="other-1", target_version="3.2.0", pre_upgrade_seen={"mac-1": 100.0, "other-1": 105.0}, pre_upgrade_online={"mac-1", "other-1"}, timeout_seconds=5.0))
        old_clk, old_seen_seq = [0.0], [85.0, 90.0, 94.0, 95.0]
        self.assertFalse(worker_upgrade.wait_worker_converged(lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 95.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", old_seen_seq.pop(0) if old_seen_seq else 95.0)]), GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-2", target_version="3.2.0", pre_upgrade_seen={"mac-1": 90.0}, pre_upgrade_online={"mac-1"}, timeout_seconds=8.0, sleep=lambda s: old_clk.__setitem__(0, old_clk[0] + s), monotonic=lambda: old_clk[0]))
        self.assertEqual(old_seen_seq, [])
        old_snaps = [_status_snap([_wrow("mac-1", "3.1.0", 90.0, stale=True, status="stale"), _wrow("mac-old", "3.2.0", 130.0)]), _status_snap([_wrow("mac-1", "3.1.0", 90.0, stale=True, status="stale"), _wrow("mac-old", "3.2.0", 135.0)])]
        old_now = [0.0]
        self.assertTrue(worker_upgrade.wait_worker_converged(lambda *_a, **_kw: old_snaps.pop(0), GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-old", target_version="3.2.0", pre_upgrade_seen={"mac-1": 90.0, "mac-old": 10.0}, pre_upgrade_online={"mac-1"}, timeout_seconds=10.0, sleep=lambda s: old_now.__setitem__(0, old_now[0] + s), monotonic=lambda: old_now[0]))
        self.assertEqual(old_snaps, [])

        # 3. Invalid/nonpositive timeouts and post-deadline responses fail closed.
        for bad_to in (0.0, -1.0, float("nan")):
            with self.assertRaises(worker_drain.WorkerDrainError):
                worker_upgrade.wait_worker_converged(lambda *_a, **_kw: _status_snap([]), GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-1", target_version="3.2.0", pre_upgrade_seen={"mac-1": 10.0}, timeout_seconds=bad_to)
        clk, late_calls = [0.0], [0]
        def _late_status(*_a: Any, **_kw: Any) -> dict[str, Any]:
            late_calls[0] += 1
            if late_calls[0] == 1:
                return _status_snap([_wrow("mac-1", "3.2.0", 105.0)])
            clk[0] += 10.0
            return _status_snap([_wrow("mac-1", "3.2.0", 200.0)])
        self.assertFalse(worker_upgrade.wait_worker_converged(_late_status, GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-1", target_version="3.2.0", pre_upgrade_seen={"mac-1": 100.0}, timeout_seconds=5.0, sleep=lambda s: clk.__setitem__(0, clk[0] + s), monotonic=lambda: clk[0]))
        self.assertEqual(late_calls[0], 2)

    def test_drain_and_wait_on_acquired_fires_before_poll_interrupt(self) -> None:
        captured: list[str] = []
        d_resp = {"ok": True, "worker_id": "*", "draining": True, "drained": False, "in_flight_jobs": 1, "reason": "r", "requested_by": "ops", "requested_at": 1.0, "drain_id": "1111222233334444", "drain_token": "tok-123"}
        with mock.patch.object(worker_drain, "request_worker_drain", return_value=d_resp), mock.patch.object(worker_drain, "fetch_worker_status", side_effect=KeyboardInterrupt("sigint")), self.assertRaises(KeyboardInterrupt):
            worker_drain.drain_and_wait(GATE_URL, SECRET_TOKEN, if_not_draining=True, on_acquired=lambda r: captured.append(str(r["drain_token"])))
        self.assertEqual(captured, ["tok-123"])

    def test_verify_active_drain_and_wait_draining_worker_ready_helpers(self) -> None:
        d_resp = {"reason": "upg [1]", "requested_by": "fleet-upgrade", "requested_at": 10.0, "drain_id": "1111222233334444"}
        d_mk = [{**d_resp, "worker_id": "*"}]
        clk = [0.0]
        snaps = [
            _status_snap([_wrow("mac-1", "3.1.0", 5.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            _status_snap([_wrow("mac-1", "3.1.0", 10.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            _status_snap([_wrow("mac-1", "3.1.0", 12.0, draining=True, drained=True, active_jobs=1)], draining=d_mk, global_draining=True),
            _status_snap([_wrow("mac-1", "3.1.0", 15.0, draining=True, drained=True), {"worker_id": "ambig-1", "version": "3.1.0", "last_seen_at": 15.0, "in_flight_jobs": 0, "draining": True, "drained": True}], draining=d_mk, global_draining=True),
        ]
        seen_map, online_ids, err, lost = worker_upgrade._verify_active_drain_and_baseline(
            lambda *_a, **_kw: snaps.pop(0), GATE_URL, SECRET_TOKEN, wid="*", target_worker_id="mac-1",
            target_version="3.2.0", explicit_version=False, drain_resp=d_resp, allow_insecure_localhost=False,
            deadline=10.0, sleep=lambda s: clk.__setitem__(0, clk[0] + s), monotonic=lambda: clk[0],
        )
        self.assertEqual((err, lost, seen_map, "ambig-1" in online_ids), (None, False, {"mac-1": 15.0, "ambig-1": 15.0}, True))

        # Lost drain ownership, uncovered drain target, and running-version downgrade fail immediately.
        _, _, err_cov, lost_cov = worker_upgrade._verify_active_drain_and_baseline(
            lambda *_a, **_kw: self.fail("must reject uncovered target before polling"), GATE_URL, SECRET_TOKEN, wid="mac-2",
            target_worker_id="mac-1", target_version="3.2.0", explicit_version=False, drain_resp=d_resp,
            allow_insecure_localhost=False, deadline=10.0, sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertEqual((lost_cov, "does not cover" in str(err_cov)), (False, True))
        _, _, err_lost, is_lost = worker_upgrade._verify_active_drain_and_baseline(
            lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 15.0)]), GATE_URL, SECRET_TOKEN, wid="*",
            target_worker_id="mac-1", target_version="3.2.0", explicit_version=False, drain_resp=d_resp,
            allow_insecure_localhost=False, deadline=10.0, sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertEqual((is_lost, "cleared or replaced" in str(err_lost)), (True, True))
        # Malformed snapshot before update never reports drain_lost=True; polling errors scrub bearer token.
        m_clk = [0.0]
        _, _, m_err, m_lost = worker_upgrade._verify_active_drain_and_baseline(
            lambda *_a, **_kw: {"schema": "wrong.v1", "draining_workers": [], "workers": []}, GATE_URL, SECRET_TOKEN, wid="*",
            target_worker_id="mac-1", target_version="3.2.0", explicit_version=False, drain_resp=d_resp,
            allow_insecure_localhost=False, deadline=2.0, sleep=lambda s: m_clk.__setitem__(0, m_clk[0] + s), monotonic=lambda: m_clk[0],
        )
        self.assertEqual((m_lost, "invalid payload" in str(m_err)), (False, True))
        e_clk = [0.0]
        _, _, e_err, _ = worker_upgrade._verify_active_drain_and_baseline(
            lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError(f"boom {SECRET_TOKEN}")), GATE_URL, SECRET_TOKEN, wid="*",
            target_worker_id="mac-1", target_version="3.2.0", explicit_version=False, drain_resp=d_resp,
            allow_insecure_localhost=False, deadline=2.0, sleep=lambda s: e_clk.__setitem__(0, e_clk[0] + s), monotonic=lambda: e_clk[0],
        )
        self.assertNotIn(SECRET_TOKEN, str(e_err))
        r_eclk = [0.0]
        _, _, re_err, _, _ = worker_upgrade._wait_draining_worker_ready(
            lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError(f"boom {SECRET_TOKEN}")), GATE_URL, SECRET_TOKEN, wid="*",
            old_wid="mac-1", new_wid="mac-1", target_version="3.2.0", drain_resp=d_resp, pre_upgrade_seen={"mac-1": 15.0},
            allow_insecure_localhost=False, deadline=2.0, sleep=lambda s: r_eclk.__setitem__(0, r_eclk[0] + s), monotonic=lambda: r_eclk[0],
        )
        self.assertNotIn(SECRET_TOKEN, str(re_err))
        _, _, err_dg, lost_dg = worker_upgrade._verify_active_drain_and_baseline(
            lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.5.0", 15.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            GATE_URL, SECRET_TOKEN, wid="*", target_worker_id="mac-1", target_version="3.2.0",
            explicit_version=False, drain_resp=d_resp, allow_insecure_localhost=False, deadline=10.0,
            sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertEqual((lost_dg, "ahead of target 3.2.0" in str(err_dg)), (False, True))

        # _wait_draining_worker_ready rejects rotated IDs already online before upgrade, requires old_wid offline + barrier, and preserves max_old_seen.
        _, _, col_err, _, _ = worker_upgrade._wait_draining_worker_ready(
            lambda *_a, **_kw: self.fail("must reject colliding rotated ID before polling"), GATE_URL, SECRET_TOKEN,
            wid="*", old_wid="mac-1", new_wid="other-1", target_version="3.2.0", drain_resp=d_resp,
            pre_upgrade_seen={"mac-1": 15.0}, pre_upgrade_online={"mac-1", "other-1"},
            allow_insecure_localhost=False, deadline=10.0, sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertIn("already active before upgrade", str(col_err))
        r_clk = [0.0]
        r_snaps = [
            _status_snap([_wrow("mac-1", "3.1.0", 16.0, draining=True, drained=True), _wrow("mac-2", "3.2.0", 18.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            _status_snap([_wrow("mac-1", "3.1.0", 16.0, stale=True, status="stale", draining=True, drained=True), _wrow("mac-2", "3.2.0", 20.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            _status_snap([_wrow("mac-1", "3.1.0", 16.0, stale=True, status="stale", draining=True, drained=True), _wrow("mac-2", "3.2.0", 25.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
        ]
        ready_seen, max_old, r_err, r_lost, r_conf = worker_upgrade._wait_draining_worker_ready(
            lambda *_a, **_kw: r_snaps.pop(0), GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", new_wid="mac-2",
            target_version="3.2.0", drain_resp=d_resp, pre_upgrade_seen={"mac-1": 15.0}, pre_upgrade_online={"mac-1"},
            allow_insecure_localhost=False, deadline=10.0, sleep=lambda s: r_clk.__setitem__(0, r_clk[0] + s), monotonic=lambda: r_clk[0],
        )
        self.assertEqual((ready_seen, max_old, r_err, r_lost, r_conf), (25.0, 16.0, None, False, True))

        # Same-ID worker upgrade passes readiness after barrier + strictly newer heartbeat.
        same_clk = [0.0]
        same_snaps = [
            _status_snap([_wrow("mac-1", "3.2.0", 20.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            _status_snap([_wrow("mac-1", "3.2.0", 25.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
        ]
        same_seen, same_old, same_err, same_lost, same_conf = worker_upgrade._wait_draining_worker_ready(
            lambda *_a, **_kw: same_snaps.pop(0), GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", new_wid="mac-1",
            target_version="3.2.0", drain_resp=d_resp, pre_upgrade_seen={"mac-1": 15.0},
            allow_insecure_localhost=False, deadline=10.0, sleep=lambda s: same_clk.__setitem__(0, same_clk[0] + s), monotonic=lambda: same_clk[0],
        )
        self.assertEqual((same_seen, same_old, same_err, same_lost, same_conf), (25.0, 15.0, None, False, True))

        # Rotated worker readiness validates drain_resp ownership fields, drain coverage, old_wid baseline, and heartbeat anchoring.
        for bad_dr in ({"reason": "r"}, {**d_resp, "drain_id": "bad"}, {**d_resp, "worker_id": "mac-9"}, {**d_resp, "requested_at": "bad"}):
            _, _, own_err, _, _ = worker_upgrade._wait_draining_worker_ready(
                lambda *_a, **_kw: self.fail("must reject invalid drain ownership before polling"), GATE_URL, SECRET_TOKEN,
                wid="*", old_wid="mac-1", new_wid="mac-1", target_version="3.2.0", drain_resp=bad_dr,
                pre_upgrade_seen={"mac-1": 15.0}, allow_insecure_localhost=False,
                deadline=10.0, sleep=lambda _s: None, monotonic=lambda: 0.0,
            )
            self.assertIn("worker drain response", str(own_err))
        for bad_wid in ("mac-1", "mac-2"):
            _, _, cov_err, _, _ = worker_upgrade._wait_draining_worker_ready(
                lambda *_a, **_kw: self.fail("must reject uncovered rotated worker_id before polling"), GATE_URL, SECRET_TOKEN,
                wid=bad_wid, old_wid="mac-1", new_wid="mac-2", target_version="3.2.0", drain_resp=d_resp,
                pre_upgrade_seen={"mac-1": 15.0}, pre_upgrade_online={"mac-1"}, allow_insecure_localhost=False,
                deadline=10.0, sleep=lambda _s: None, monotonic=lambda: 0.0,
            )
            self.assertIn("must cover both", str(cov_err))
        _, _, no_base_err, _, _ = worker_upgrade._wait_draining_worker_ready(
            lambda *_a, **_kw: self.fail("must reject missing old_wid baseline before polling"), GATE_URL, SECRET_TOKEN,
            wid="*", old_wid="mac-1", new_wid="mac-2", target_version="3.2.0", drain_resp=d_resp,
            pre_upgrade_seen={}, pre_upgrade_online={"mac-1"}, allow_insecure_localhost=False,
            deadline=10.0, sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertIn("heartbeat baseline", str(no_base_err))
        stale_clk = [0.0]
        stale_snaps = [
            _status_snap([_wrow("mac-1", "3.1.0", 16.0, stale=True, status="stale", draining=True, drained=True), _wrow("mac-2", "3.2.0", 12.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            _status_snap([_wrow("mac-1", "3.1.0", 16.0, stale=True, status="stale", draining=True, drained=True), _wrow("mac-2", "3.2.0", 14.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
        ]
        stale_seen, stale_old, stale_err, _, _ = worker_upgrade._wait_draining_worker_ready(
            lambda *_a, **_kw: stale_snaps.pop(0) if stale_snaps else _status_snap([_wrow("mac-1", "3.1.0", 16.0, stale=True, status="stale", draining=True, drained=True), _wrow("mac-2", "3.2.0", 14.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", new_wid="mac-2", target_version="3.2.0",
            drain_resp=d_resp, pre_upgrade_seen={"mac-1": 15.0}, pre_upgrade_online={"mac-1"},
            allow_insecure_localhost=False, deadline=4.0, sleep=lambda s: stale_clk.__setitem__(0, stale_clk[0] + s), monotonic=lambda: stale_clk[0],
        )
        self.assertEqual((stale_seen, stale_old, stale_err is not None), (None, 16.0, True))
        # Malformed/inconsistent drain snapshot fails closed without confirming drain ownership.
        bad_clk = [0.0]
        bad_seen, _, bad_err, _, bad_conf = worker_upgrade._wait_draining_worker_ready(
            lambda *_a, **_kw: {**_status_snap([_wrow("mac-1", "3.2.0", 25.0, draining=True, drained=True)], draining=d_mk, global_draining=True), "schema": "wrong.v1"},
            GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", new_wid="mac-1", target_version="3.2.0",
            drain_resp=d_resp, pre_upgrade_seen={"mac-1": 15.0}, allow_insecure_localhost=False,
            deadline=2.0, sleep=lambda s: bad_clk.__setitem__(0, bad_clk[0] + s), monotonic=lambda: bad_clk[0],
        )
        self.assertEqual((bad_seen, bad_conf, "invalid payload" in str(bad_err)), (None, False, True))

        # Late response past deadline never reports confirmed_drain=True; local HTTP preflight caps opener deadline and rejects late host status.
        late_c = [0.0]
        _, _, _, _, late_conf = worker_upgrade._wait_draining_worker_ready(
            lambda *_a, **_kw: (late_c.__setitem__(0, 11.0), _status_snap([_wrow("mac-1", "3.2.0", 25.0, draining=True, drained=True)], draining=d_mk, global_draining=True))[1],
            GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", new_wid="mac-1", target_version="3.2.0",
            drain_resp=d_resp, pre_upgrade_seen={"mac-1": 15.0}, allow_insecure_localhost=False,
            deadline=10.0, sleep=lambda _s: None, monotonic=lambda: late_c[0],
        )
        self.assertFalse(late_conf)
        seen_op_dl, seen_http_err = [], []
        with mock.patch.object(worker_service, "run_worker_service_status", side_effect=lambda **kw: (seen_http_err.append(kw["http_get"](f"{GATE_URL}/readyz", {}, 15.0)[2]), _host_ok())[1]), mock.patch.object(worker_drain, "_build_deadline_opener", side_effect=lambda dl, *_a, **_kw: (seen_op_dl.append(dl), mock.Mock(open=lambda *_oa, **_okw: (_ for _ in ()).throw(OSError("raw-secret-http-detail"))))[1]):
            worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", check_control_plane=True, check_active_drains=False, deadline=300.0, monotonic=lambda: 10.0)
        self.assertEqual((seen_op_dl, seen_http_err), ([25.0, 25.0], ["OSError"]))
        pf_clk = [0.0]
        pf_wid, pf_err = worker_upgrade.preflight_worker_host(
            ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0",
            check_control_plane=True, check_active_drains=False, deadline=10.0, monotonic=lambda: pf_clk[0],
            worker_status_fn=lambda **_kw: (pf_clk.__setitem__(0, 12.0), _host_ok())[1],
        )
        self.assertEqual((pf_wid, "deadline exceeded during host preflight" in str(pf_err)), (None, True))
        # check_active_drains=False still enforces running-worker registration and downgrade checks even while drained.
        skip_wid, skip_err = worker_upgrade.preflight_worker_host(
            ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0",
            check_control_plane=True, check_active_drains=False, worker_status_fn=lambda **_kw: _host_ok(),
            status_fn=lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.5.0", 20.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
        )
        self.assertEqual((skip_wid, "running worker version 3.5.0 is ahead of target 3.2.0" in str(skip_err)), (None, True))
        # Non-finite deadlines fail closed before any host probe or /worker/status polling.
        for bad_dl in (float("nan"), float("inf"), float("-inf"), True):
            self.assertIn("non-finite deadline", str(worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", deadline=bad_dl, worker_status_fn=lambda **_kw: self.fail("must not probe"))[1]))  # type: ignore[arg-type]
            self.assertIn("non-finite deadline", str(worker_upgrade._verify_active_drain_and_baseline(lambda *_a, **_kw: self.fail("must not poll"), GATE_URL, SECRET_TOKEN, wid="*", target_worker_id="mac-1", target_version="3.2.0", explicit_version=False, drain_resp=d_resp, allow_insecure_localhost=False, deadline=bad_dl, sleep=lambda _s: None, monotonic=lambda: 0.0)[2]))  # type: ignore[arg-type]
            self.assertIn("non-finite deadline", str(worker_upgrade._wait_draining_worker_ready(lambda *_a, **_kw: self.fail("must not poll"), GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", new_wid="mac-1", target_version="3.2.0", drain_resp=d_resp, pre_upgrade_seen={"mac-1": 15.0}, allow_insecure_localhost=False, deadline=bad_dl, sleep=lambda _s: None, monotonic=lambda: 0.0)[2]))  # type: ignore[arg-type]

    def test_upgrade_worker_safely_happy_path_rotation_and_resume_guards(self) -> None:
        order: list[str] = []
        seen_reason, polls, now = [""], [0], [0.0]

        def _status(*_a: Any, **_kw: Any) -> dict[str, Any]:
            polls[0] += 1
            d_mk = [{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
            if polls[0] == 1:
                order.append("preflight_status")
                return _status_snap([_wrow("mac-1", "3.1.0", 95.0)])
            if polls[0] == 2:
                return _status_snap([_wrow("mac-1", "3.1.0", 0.5, draining=True, drained=True, active_jobs=1)], draining=d_mk, global_draining=True)
            if polls[0] in (3, 4):
                return _status_snap([_wrow("mac-1", "3.1.0", 105.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if polls[0] == 5:
                order.append("revalidate_drain")
                return _status_snap([_wrow("mac-1", "3.1.0", 105.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if polls[0] == 6:
                return _status_snap([_wrow("mac-1", "3.2.0", 103.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if polls[0] == 7:
                return _status_snap([_wrow("mac-1", "3.2.0", 104.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if polls[0] == 8:
                order.append("pre_resume_ready")
                return _status_snap([_wrow("mac-1", "3.2.0", 112.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if polls[0] == 9:
                return _status_snap([_wrow("mac-1", "3.2.0", 115.0)])
            return _status_snap([_wrow("mac-1", "3.2.0", 120.0)])

        res = worker_upgrade.upgrade_worker_safely(
            cp_url=f"{GATE_URL}/", token=SECRET_TOKEN, target_version="3.2.0", ssh_host="mac-mini.local",
            worker_status_fn=lambda **_kw: _host_ok(ver="3.1.0"),
            drain_fn=lambda *_a, **kw: (order.append("drain"), seen_reason.__setitem__(0, kw["reason"]), self.assertTrue(kw["if_not_draining"]), _dres("*", kw["reason"]))[3],
            worker_update_fn=lambda **kw: (order.append("update"), {**_upd_ok("mac-1", "3.2.0", kw["host"], status=f"updated {SECRET_TOKEN}"), "before_version": f"bad {DRAIN_TOKEN}"})[1],
            resume_fn=lambda *_a, **kw: (order.append("resume"), self.assertEqual((kw["expected_drain_token"], kw["expected_reason"]), (DRAIN_TOKEN, seen_reason[0])), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[2],
            status_fn=_status, sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0],
        )
        self.assertEqual((res["ok"], order, polls[0]), (True, ["preflight_status", "drain", "revalidate_drain", "update", "pre_resume_ready", "resume"], 10))
        for secret in (SECRET_TOKEN, DRAIN_TOKEN):
            self.assertNotIn(secret, json.dumps(res))

        # Rotated worker_id waits for old_wid offline before resume and rejects regressing old_wid timestamps after resume.
        rot_ord, rot_sr, rot_p, rot_now = [], [""], [0], [0.0]

        def _rot_st(*_a: Any, **_kw: Any) -> dict[str, Any]:
            rot_p[0] += 1
            d_mk = [{"worker_id": "*", "reason": rot_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
            if rot_p[0] == 1:
                return _status_snap([_wrow("mac-1", "3.1.0", 95.0)])
            if rot_p[0] in (2, 3, 4):
                return _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if rot_p[0] == 5:
                rot_ord.append("old_online")
                return _status_snap([_wrow("mac-1", "3.1.0", 101.0, draining=True, drained=True), _wrow("mac-2", "3.2.0", 108.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if rot_p[0] == 6:
                return _status_snap([_wrow("mac-1", "3.1.0", 101.0, stale=True, status="stale", draining=True, drained=True), _wrow("mac-2", "3.2.0", 110.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if rot_p[0] == 7:
                rot_ord.append("pre_resume_ready")
                return _status_snap([_wrow("mac-1", "3.1.0", 101.0, stale=True, status="stale", draining=True, drained=True), _wrow("mac-2", "3.2.0", 115.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if rot_p[0] == 8:
                return _status_snap([_wrow("mac-1", "3.1.0", 100.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 118.0)])
            if rot_p[0] == 9:
                return _status_snap([_wrow("mac-1", "3.1.0", 101.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 120.0)])
            return _status_snap([_wrow("mac-1", "3.1.0", 101.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 125.0)])

        res_rot = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
            worker_status_fn=lambda **_kw: _host_ok(wid="mac-1", ver="3.1.0"),
            drain_fn=lambda *_a, **kw: (rot_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1],
            worker_update_fn=lambda **_kw: _upd_ok("mac-2", "3.2.0"),
            resume_fn=lambda *_a, **_kw: (rot_ord.append("resume"), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
            status_fn=_rot_st, sleep=lambda s: rot_now.__setitem__(0, rot_now[0] + s), monotonic=lambda: rot_now[0],
        )
        self.assertEqual((res_rot["ok"], rot_ord, rot_p[0]), (True, ["old_online", "pre_resume_ready", "resume"], 10))

        # Resume request timeout is capped to remaining settle_timeout (and aborts cleanly when already expired).
        for end_t, exp_cap in ((6.0, None), (3.5, 2.5)):
            clk_sr, sr_rs, sc_rs, cap_to = [0.0], [""], [0], []

            def _st_rs(*_a: Any, _et: float = end_t, _c: list[float] = clk_sr, _sr: list[str] = sr_rs, _sc: list[int] = sc_rs, **_kw: Any) -> dict[str, Any]:
                _sc[0] += 1
                d_mk = [{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
                if _sc[0] == 1:
                    return _status_snap([_wrow("mac-1", "3.1.0", 95.0)])
                if _sc[0] == 6:
                    _c[0] = _et
                if _sc[0] >= 7:
                    return _status_snap([_wrow("mac-1", "3.2.0", 110.0 + _sc[0] * 3.0)])
                return _status_snap([_wrow("mac-1", "3.1.0" if _sc[0] <= 4 else "3.2.0", 98.0 + _sc[0] * 3.0, draining=True, drained=True)], draining=d_mk, global_draining=True)

            with mock.patch.object(worker_drain, "request_worker_resume", side_effect=lambda *_a, _ct=cap_to, **kw: (_ct.append(kw.get("timeout_seconds")), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1]):
                res_rs = worker_upgrade.upgrade_worker_safely(
                    cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", settle_timeout=6.0,
                    worker_status_fn=lambda **_kw: _host_ok(), status_fn=_st_rs,
                    drain_fn=lambda *_a, _sr=sr_rs, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1],
                    worker_update_fn=lambda **_kw: _upd_ok("mac-1", "3.2.0"),
                    sleep=lambda s, _c=clk_sr: _c.__setitem__(0, _c[0] + s), monotonic=lambda _c=clk_sr: _c[0],
                )
            self.assertEqual((res_rs["ok"], cap_to), (exp_cap is not None, [] if exp_cap is None else [exp_cap]))

    def test_upgrade_worker_safely_fail_closed_ownership_and_deadlines(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires global drain"):
            worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="mac-1", target_version="3.2.0", worker_status_fn=lambda **_kw: self.fail("must fail before host probe"))

        # Unverified update dicts & exceptions leave drain untouched (reporting drain_uncertain=True, drain_retained=False).
        for bad_upd, exp_u in (({"ok": False, "error": "ssh timed out"}, "ssh timed out"), (_upd_ok("mac-1", "3.2.0", restarted=False), "restart.restarted!=true"), (_upd_ok("mac-1", "3.2.0", cp_url="https://other.example.com"), "control-plane URL mismatch"), (_upd_ok("*", "3.2.0"), "valid post-restart worker_id"), (runners.RunnerError("ssh closed"), "ssh closed")):
            sr_u, sc_u = [""], [0]
            res_bu = worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", ssh_host="mac-mini.local",
                worker_status_fn=lambda **_kw: _host_ok(),
                drain_fn=lambda *_a, _sr=sr_u, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1],
                worker_update_fn=(lambda _u=bad_upd, **_kw: (_ for _ in ()).throw(_u) if isinstance(_u, BaseException) else _u),
                resume_fn=lambda *_a, **_kw: self.fail("must not resume on unverified update"),
                status_fn=lambda *_a, _sr=sr_u, _sc=sc_u, **_kw: (_sc.__setitem__(0, _sc[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if _sc[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))[1],
            )
            self.assertEqual((res_bu["ok"], exp_u in res_bu["error"], res_bu["resume"]["skipped"], bool(res_bu.get("drain_uncertain")), bool(res_bu.get("drain_retained"))), (False, True, True, True, False))

        # Post-drain host change / cred failure after jobs drain abort before update and release drain.
        for post_st, exp_post in ((_host_ok(wid="mac-rotated"), "worker_id changed during drain"), (_host_ok(cp_ok=False), "credential check failed")):
            ws_q, res_toks, sr_p, sc_p = [_host_ok(), post_st], [], [""], [0]
            res_p = worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
                worker_status_fn=lambda _q=ws_q, **_kw: _q.pop(0),
                status_fn=lambda *_a, _sr=sr_p, _sc=sc_p, **_kw: (_sc.__setitem__(0, _sc[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if _sc[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True), _wrow("mac-rotated", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))[1],
                drain_fn=lambda *_a, _sr=sr_p, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1],
                worker_update_fn=lambda **_kw: self.fail("must not update"),
                resume_fn=lambda *_a, _rt=res_toks, **kw: (_rt.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
            )
            self.assertEqual((res_p["ok"], exp_post in res_p["error"], res_toks), (False, True, [DRAIN_TOKEN]))

        # Ambiguous drain acquisition (no token) never calls resume and sets drain_uncertain=True; 409 never calls resume; exc.drain_token releases exact token; pre-acquisition timeout does NOT set drain_uncertain.
        ok_st = lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 95.0)])  # noqa: E731
        res_amb = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError("connection reset")), resume_fn=lambda *_a, **_kw: self.fail("must not resume without drain_token"))
        self.assertEqual((res_amb["ok"], res_amb.get("drain_uncertain")), (False, True))

        res_409 = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainConflictError("HTTP 409", status_code=409)), resume_fn=lambda *_a, **_kw: self.fail("must not resume on 409"))
        self.assertEqual((res_409["ok"], res_409["resume"], res_409.get("drain_uncertain")), (False, None, None))

        to_tok: list[str] = []
        res_to = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError("timed out", drain_token=DRAIN_TOKEN)), resume_fn=lambda *_a, **kw: (to_tok.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1])
        self.assertEqual((res_to["ok"], to_tok, res_to["resume"]["ok"]), (False, [DRAIN_TOKEN], True))

        pre_clk = iter([0.0, 0.0, 0.0, 0.0, 0.0, 10.0]).__next__
        res_pre_exp = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", drain_timeout=5.0, worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: self.fail("must not dispatch drain after deadline"), resume_fn=lambda *_a, **_kw: self.fail("must not resume when drain was never dispatched"), monotonic=pre_clk)
        self.assertEqual((res_pre_exp["ok"], "exceeded before drain acquisition" in res_pre_exp["error"], res_pre_exp.get("drain_uncertain")), (False, True, None))

        # Lost drain ownership during pre-resume wait sets drain_lost=True, drain_retained=False without calling resume.
        sr_l, sc_l, clk_l = [""], [0], [0.0]
        res_lost = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", settle_timeout=5.0,
            worker_status_fn=lambda **_kw: _host_ok(),
            drain_fn=lambda *_a, **kw: (sr_l.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1],
            worker_update_fn=lambda **_kw: _upd_ok("mac-1", "3.2.0"),
            resume_fn=lambda *_a, **_kw: self.fail("must not resume after lost drain"),
            status_fn=lambda *_a, **_kw: (sc_l.__setitem__(0, sc_l[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if sc_l[0] == 1 else (_status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": sr_l[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True) if sc_l[0] <= 4 else _status_snap([_wrow("mac-1", "3.2.0", 110.0)])))[1],
            sleep=lambda s: clk_l.__setitem__(0, clk_l[0] + s), monotonic=lambda: clk_l[0],
        )
        self.assertEqual((res_lost["ok"], res_lost.get("drain_lost"), res_lost.get("drain_retained")), (False, True, False))

        # Default drain path shares one drain_deadline across POST /worker/drain and in-flight drain polling.
        sh_clk, sh_sr, sh_res = [0.0], [""], []
        def _slow_post(*_a: Any, **kw: Any) -> dict[str, Any]:
            self.assertEqual(kw["timeout_seconds"], 5.0)
            sh_sr[0] = kw["reason"]
            sh_clk[0] = 4.0
            return {**_dres("*", kw["reason"]), "drained": False, "in_flight_jobs": 1}
        with mock.patch.object(worker_drain, "request_worker_drain", side_effect=_slow_post):
            res_sh = worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", drain_timeout=5.0,
                worker_status_fn=lambda **_kw: _host_ok(),
                worker_update_fn=lambda **_kw: self.fail("must time out before update"),
                resume_fn=lambda *_a, **kw: (sh_res.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1],
                status_fn=lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if not sh_sr[0] else _status_snap([{**_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=False), "in_flight_jobs": 1}], draining=[{"worker_id": "*", "reason": sh_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True),
                sleep=lambda s: sh_clk.__setitem__(0, sh_clk[0] + s), monotonic=lambda: sh_clk[0],
            )
        self.assertEqual((res_sh["ok"], sh_clk[0], sh_res), (False, 5.0, [DRAIN_TOKEN]))

        # Host revalidation runs AFTER in-flight jobs drain; injected drain_fn captures drain_token via on_acquired even on failure without exc.drain_token.
        dr_ord, dr_sr, dr_p, dr_res = [], [""], [0], []
        with mock.patch.object(worker_drain, "request_worker_drain", side_effect=lambda *_a, **kw: (dr_sr.__setitem__(0, kw["reason"]), {**_dres("*", kw["reason"]), "drained": False, "in_flight_jobs": 1})[1]):
            res_dr = worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", drain_timeout=10.0,
                worker_status_fn=lambda **_kw: (dr_ord.append("host"), _host_ok(ver="3.1.0" if len(dr_ord) == 1 else "3.5.0"))[1],
                worker_update_fn=lambda **_kw: self.fail("must catch post-drain version drift before update"),
                resume_fn=lambda *_a, **kw: (dr_res.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
                status_fn=lambda *_a, **_kw: (dr_p.__setitem__(0, dr_p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if dr_p[0] == 1 else (_status_snap([{**_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=False), "in_flight_jobs": 1}], draining=[{"worker_id": "*", "reason": dr_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True) if dr_p[0] == 2 else (dr_ord.append("drained"), _status_snap([_wrow("mac-1", "3.1.0", 105.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": dr_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))[1]))[1],
                sleep=lambda _s: None, monotonic=lambda: 0.0,
            )
        self.assertEqual((res_dr["ok"], dr_ord, "ahead of target 3.2.0" in res_dr["error"], dr_res), (False, ["host", "drained", "host"], True, [DRAIN_TOKEN]))
        oa_res: list[str] = []
        res_oa = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
            worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st,
            drain_fn=lambda *_a, **kw: (kw["on_acquired"](_dres("*", kw["reason"])), (_ for _ in ()).throw(worker_drain.WorkerDrainError("poll timeout")))[1],
            resume_fn=lambda *_a, **kw: (oa_res.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1],
        )
        self.assertEqual((res_oa["ok"], oa_res, res_oa["resume"]["ok"]), (False, [DRAIN_TOKEN], True))
        # Injected drain_fn returning mismatched owner or mismatched drain_token preserves acquired token for cleanup; mid-poll regression aborts before update.
        for bad_dr in (lambda r: {**_dres("*", r), "requested_by": "other-op"}, lambda r: {**_dres("*", r), "drain_token": "wrong-tok-999"}):
            own_res: list[str] = []
            res_own = worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
                worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st,
                drain_fn=lambda *_a, _bd=bad_dr, **kw: (kw["on_acquired"](_dres("*", kw["reason"])), _bd(kw["reason"]))[1],
                worker_update_fn=lambda **_kw: self.fail("must not update with mismatched drain response"),
                resume_fn=lambda *_a, _or=own_res, **kw: (_or.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
            )
            self.assertEqual((res_own["ok"], "did not complete cleanly" in res_own["error"], own_res), (False, True, [DRAIN_TOKEN]))
        rg_sr, rg_p, rg_res = [""], [0], []
        res_rg = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
            worker_status_fn=lambda **_kw: _host_ok(),
            drain_fn=lambda *_a, **kw: (rg_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1],
            worker_update_fn=lambda **_kw: self.fail("must abort on mid-poll heartbeat regression"),
            resume_fn=lambda *_a, **kw: (rg_res.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
            status_fn=lambda *_a, **_kw: (rg_p.__setitem__(0, rg_p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if rg_p[0] == 1 else (_status_snap([_wrow("mac-1", "3.1.0", 110.0, draining=True, drained=True, active_jobs=1)], draining=[{"worker_id": "*", "reason": rg_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True) if rg_p[0] == 2 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": rg_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)))[1],
            sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertEqual((res_rg["ok"], "heartbeat regressed" in res_rg["error"], rg_res), (False, True, [DRAIN_TOKEN]))
        # Worker seen on an intermediate drain poll is preserved in pre_upgrade_online; mismatched resume worker_id fails closed.
        ob_sr, ob_p = [""], [0]
        res_ob = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
            worker_status_fn=lambda **_kw: _host_ok(),
            drain_fn=lambda *_a, **kw: (ob_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1],
            worker_update_fn=lambda **_kw: _upd_ok("ghost-1", "3.2.0"),
            resume_fn=lambda *_a, **_kw: self.fail("must not resume after colliding rotation"),
            status_fn=lambda *_a, **_kw: (ob_p.__setitem__(0, ob_p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if ob_p[0] == 1 else (_status_snap([_wrow("mac-1", "3.1.0", 96.0, draining=True, drained=True, active_jobs=1), _wrow("ghost-1", "3.1.0", 96.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": ob_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True) if ob_p[0] == 2 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": ob_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)))[1],
            sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertEqual((res_ob["ok"], "already active on another worker" in res_ob["error"]), (False, True))
        rm_sr, rm_p = [""], [0]
        res_rm = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
            worker_status_fn=lambda **_kw: _host_ok(),
            drain_fn=lambda *_a, **kw: (rm_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1],
            worker_update_fn=lambda **_kw: _upd_ok("mac-1", "3.2.0"),
            resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "mac-1", "draining": False, "in_flight_jobs": 0},
            status_fn=lambda *_a, **_kw: (rm_p.__setitem__(0, rm_p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if rm_p[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0" if rm_p[0] <= 4 else "3.2.0", 98.0 + rm_p[0] * 3.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": rm_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))[1],
            sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertEqual((res_rm["ok"], res_rm.get("drain_uncertain"), "invalid resume response" in res_rm["error"]), (False, True, True))


if __name__ == "__main__":
    unittest.main()
