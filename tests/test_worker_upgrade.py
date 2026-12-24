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
        d_resp = {"ok": True, "worker_id": "*", "draining": True, "drained": False, "in_flight_jobs": 1, "reason": "r", "requested_by": "ops", "requested_at": 1.0, "drain_id": DRAIN_ID, "drain_token": "tok-123"}
        with mock.patch.object(worker_drain, "request_worker_drain", return_value=d_resp), mock.patch.object(worker_drain, "fetch_worker_status", side_effect=KeyboardInterrupt("sigint")), self.assertRaises(KeyboardInterrupt):
            worker_drain.drain_and_wait(GATE_URL, SECRET_TOKEN, if_not_draining=True, on_acquired=lambda r: captured.append(str(r["drain_token"])))
        self.assertEqual(captured, ["tok-123"])

    def test_upgrade_worker_safely_happy_path_restart_checks_and_baseline_guards(self) -> None:
        order, seen_reason, polls, now = [], [""], [0], [0.0]

        def _status(*_a: Any, **_kw: Any) -> dict[str, Any]:
            polls[0] += 1
            if polls[0] == 1:
                order.append("preflight_status")
                return _status_snap([_wrow("mac-1", "3.1.0", 95.0)])
            if polls[0] == 2:
                order.append("wait_idle_hb")
                return _status_snap([_wrow("mac-1", "3.1.0", 0.5, draining=True, drained=True, active_jobs=1)], draining=[{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)
            if polls[0] == 3:
                order.append("revalidate_drain")
                return _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)
            if polls[0] == 4:
                return _status_snap([_wrow("mac-1", "3.2.0", 110.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)
            if polls[0] == 5:
                order.append("pre_resume_draining_ready")
                return _status_snap([_wrow("mac-1", "3.2.0", 112.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)
            if polls[0] == 6:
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
        self.assertEqual((res["ok"], order, polls[0]), (True, ["preflight_status", "drain", "wait_idle_hb", "revalidate_drain", "update", "pre_resume_draining_ready", "resume"], 7))
        for secret in (SECRET_TOKEN, DRAIN_TOKEN):
            self.assertNotIn(secret, json.dumps(res))

        # Rotated worker_id must confirm old_wid offline AND new_wid draining heartbeat at target_version BEFORE resume runs.
        rot_ord, rot_sr, rot_p, rot_now = [], [""], [0], [0.0]
        def _rot_st(*_a: Any, **_kw: Any) -> dict[str, Any]:
            rot_p[0] += 1
            d_mk = [{"worker_id": "*", "reason": rot_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
            if rot_p[0] == 1:
                return _status_snap([_wrow("mac-1", "3.1.0", 95.0)])
            if rot_p[0] == 2:
                return _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if rot_p[0] == 3:
                rot_ord.append("old_still_online")
                return _status_snap([_wrow("mac-1", "3.1.0", 101.0, draining=True, drained=True), _wrow("mac-2", "3.2.0", 108.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if rot_p[0] == 4:
                return _status_snap([_wrow("mac-1", "3.1.0", 101.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 110.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if rot_p[0] == 5:
                rot_ord.append("pre_resume_rotated_ready")
                return _status_snap([_wrow("mac-1", "3.1.0", 101.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 115.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            if rot_p[0] == 6:
                # Regressing old_wid timestamp (100.0 < 101.0 observed pre-resume) must NOT satisfy post-resume convergence!
                return _status_snap([_wrow("mac-1", "3.1.0", 100.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 118.0)])
            if rot_p[0] == 7:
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
        self.assertEqual((res_rot["ok"], rot_ord, rot_p[0]), (True, ["old_still_online", "pre_resume_rotated_ready", "resume"], 8))

        # Failed/timeout dicts, unverified restart/runtime, post-restart CP mismatch, missing/invalid post-restart worker_id, and rotated-ID collision all fail closed AND keep drain active.
        for bad_upd, exp_u, host_u in (({"ok": False, "error": "remote ssh timed out"}, "remote ssh timed out", "mac-mini.local"), (_upd_ok("mac-1", "3.2.0", restarted=False), "restart.restarted!=true", None), (_upd_ok("mac-1", "3.2.0", running=False), "runtime verification failed", None), (_upd_ok("mac-1", "3.2.0", auth_ready=False), "not auth-ready", None), (_upd_ok("mac-1", "3.2.0", cp_url="https://other.example.com"), "control-plane URL mismatch", None), (_upd_ok("", "3.2.0"), "valid post-restart worker_id", None), (_upd_ok("*", "3.2.0"), "valid post-restart worker_id", None), (_upd_ok("other-1", "3.2.0"), "already active on another worker", None)):
            sr_u, sc_u = [""], [0]
            res_bu = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", ssh_host=host_u, worker_status_fn=lambda **_kw: _host_ok(), drain_fn=lambda *_a, _sr=sr_u, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], worker_update_fn=lambda _u=bad_upd, **_kw: _u, resume_fn=lambda *_a, **_kw: self.fail("must leave drain active on failed or unverified update"), status_fn=lambda *_a, _sr=sr_u, _sc=sc_u, **_kw: (_sc.__setitem__(0, _sc[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0), _wrow("other-1", "3.1.0", 95.0)]) if _sc[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True), _wrow("other-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))[1])
            self.assertEqual((res_bu["ok"], exp_u in res_bu["error"], res_bu["resume"]["skipped"]), (False, True, True))

        # Targeted non-wildcard drain is rejected immediately before acquiring any drain.
        with self.assertRaisesRegex(ValueError, "requires global drain"):
            worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="mac-1", target_version="3.2.0", worker_status_fn=lambda **_kw: self.fail("must fail before host probe"), drain_fn=lambda *_a, **_kw: self.fail("must fail before drain"))

        for bad_post, expected_err, exp_lost, exp_ret, exp_unc in ((worker_drain.WorkerDrainError("status unreachable"), "status unreachable", False, False, True), ("empty_draining", "did not report a fresh draining heartbeat", False, True, False), ("lost_drain", "cleared or replaced", True, False, False)):
            sr_p, sc_p, clk_p = [""], [0], [0.0]
            def _st_bp(*_a: Any, _bp: Any = bad_post, _sr: list[str] = sr_p, _sc: list[int] = sc_p, **_kw: Any) -> dict[str, Any]:
                _sc[0] += 1
                d_mk = [{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
                if _sc[0] == 1:
                    return _status_snap([_wrow("mac-1", "3.2.0", 95.0)])
                if _sc[0] == 2:
                    return _status_snap([_wrow("mac-1", "3.2.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
                if isinstance(_bp, BaseException):
                    raise _bp
                if _bp == "lost_drain":
                    return _status_snap([_wrow("mac-1", "3.2.0", 110.0)])
                return _status_snap([], draining=d_mk, global_draining=True)
            res_fp = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", settle_timeout=5.0, worker_status_fn=lambda **_kw: _host_ok(ver="3.2.0"), drain_fn=lambda *_a, _sr=sr_p, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], worker_update_fn=lambda **_kw: _upd_ok("mac-1", "3.2.0"), resume_fn=lambda *_a, **_kw: self.fail("must not resume before draining heartbeat ready or after lost drain"), status_fn=_st_bp, sleep=lambda s, _c=clk_p: _c.__setitem__(0, _c[0] + s), monotonic=lambda _c=clk_p: _c[0])
            self.assertEqual((res_fp["ok"], expected_err in res_fp["error"], res_fp["resume"]["skipped"], bool(res_fp.get("drain_lost")), bool(res_fp.get("drain_retained")), bool(res_fp.get("drain_uncertain"))), (False, True, True, exp_lost, exp_ret, exp_unc))

        # Drain deadline is enforced across drain acquisition (subtracting POST latency from wait budget) and post-drain host recheck.
        clk_acq, acq_sr, acq_p = [0.0], [""], [0]
        def _acq_st(*_a: Any, **_kw: Any) -> dict[str, Any]:
            acq_p[0] += 1
            if acq_p[0] == 1:
                return _status_snap([_wrow("mac-1", "3.1.0", 95.0)])
            return _status_snap([{**_wrow("mac-1", "3.1.0", 96.0, draining=True), "in_flight_jobs": 1}], draining=[{"worker_id": "*", "reason": acq_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)
        with mock.patch.object(worker_drain, "request_worker_drain", side_effect=lambda *_a, **kw: (clk_acq.__setitem__(0, 4.0), acq_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"], drained=False, in_flight=1))[2]), mock.patch.object(worker_drain, "fetch_worker_status", side_effect=_acq_st):
            res_acq_to = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", drain_timeout=5.0, worker_status_fn=lambda **_kw: _host_ok(), worker_update_fn=lambda **_kw: self.fail("must not update after drain_and_wait timeout"), resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1}, sleep=lambda s: clk_acq.__setitem__(0, clk_acq[0] + s), monotonic=lambda: clk_acq[0])
        self.assertEqual((res_acq_to["ok"], "timed out" in res_acq_to["error"], clk_acq[0] <= 5.0, res_acq_to["resume"]["ok"]), (False, True, True, True))

        clk_dl = [0.0]
        res_dl = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", drain_timeout=5.0, worker_status_fn=lambda **_kw: (clk_dl.__setitem__(0, clk_dl[0] + 6.0), _host_ok())[1] if clk_dl[0] > 0 else _host_ok(), status_fn=lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 95.0)]), drain_fn=lambda *_a, **kw: (clk_dl.__setitem__(0, 1.0), _dres("*", kw["reason"]))[1], worker_update_fn=lambda **_kw: self.fail("must not update after drain deadline exceeded"), resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}, monotonic=lambda: clk_dl[0])
        self.assertEqual((res_dl["ok"], "drain_timeout" in res_dl["error"], res_dl["resume"]["ok"]), (False, True, True))

        # Post-drain SSH host probe timeout is capped to the remaining drain_deadline, and failed resume reports drain_uncertain=True (never drain_retained=True).
        seen_to: list[float] = []
        clk_b = [0.0]
        def _fake_ssh_run(_cmd: Any, **kw: Any) -> Any:
            seen_to.append(float(kw.get("timeout", 999.0)))
            return mock.Mock(returncode=0, stdout=json.dumps({"action": "service.status", **(_host_ok() if len(seen_to) == 1 else _host_ok(cp_ok=False))}), stderr="")
        res_b = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", ssh_host="mac-mini.local", drain_timeout=5.0, run=_fake_ssh_run, status_fn=lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 95.0)]), drain_fn=lambda *_a, **kw: (clk_b.__setitem__(0, 3.5), _dres("*", kw["reason"]))[1], worker_update_fn=lambda **_kw: self.fail("must not update"), resume_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError("resume network timeout")), monotonic=lambda: clk_b[0], sleep=lambda s: clk_b.__setitem__(0, clk_b[0] + s))
        self.assertEqual((res_b["ok"], len(seen_to) >= 2 and seen_to[1] <= 1.5, res_b.get("drain_uncertain"), res_b.get("drain_retained")), (False, True, True, None))

        # Local post-drain HTTP helper caps opener deadline to min(drain_deadline, now + t), and deadline check runs immediately before update.
        seen_op_dl: list[float] = []
        with mock.patch.object(worker_service, "run_worker_service_status", side_effect=lambda **kw: (kw["http_get"](f"{GATE_URL}/readyz", {}, 15.0), _host_ok())[1]), mock.patch.object(worker_drain, "_build_deadline_opener", side_effect=lambda dl, *_a, **_kw: (seen_op_dl.append(dl), mock.Mock(open=lambda *_oa, **_okw: (_ for _ in ()).throw(TimeoutError("t"))))[1]):
            worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", check_control_plane=True, check_active_drains=False, deadline=300.0, monotonic=lambda: 10.0)
        self.assertEqual(seen_op_dl, [25.0])

        clk_bu, sr_bu, sc_bu = [0.0], [""], [0]
        def _st_bu(*_a: Any, **_kw: Any) -> dict[str, Any]:
            sc_bu[0] += 1
            if sc_bu[0] == 1:
                return _status_snap([_wrow("mac-1", "3.1.0", 95.0)])
            clk_bu[0] = 5.0
            return _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": sr_bu[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)
        res_bu_dl = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", drain_timeout=5.0, worker_status_fn=lambda **_kw: _host_ok(), status_fn=_st_bu, drain_fn=lambda *_a, **kw: (sr_bu.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], worker_update_fn=lambda **_kw: self.fail("must not update at drain_deadline"), resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}, monotonic=lambda: clk_bu[0])
        self.assertEqual((res_bu_dl["ok"], "exceeded before worker update" in res_bu_dl["error"], res_bu_dl["resume"]["ok"]), (False, True, True))

        # Resume request timeout is capped to remaining settle_timeout (aborting cleanly if already expired).
        for end_t, exp_cap in ((6.0, None), (3.5, 2.5)):
            clk_sr, sr_rs, sc_rs, cap_to = [0.0], [""], [0], []
            def _st_rs(*_a: Any, _et: float = end_t, _c: list[float] = clk_sr, _sr: list[str] = sr_rs, _sc: list[int] = sc_rs, **_kw: Any) -> dict[str, Any]:
                _sc[0] += 1
                d_mk = [{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
                if _sc[0] == 1: return _status_snap([_wrow("mac-1", "3.1.0", 95.0)])  # noqa: E701
                if _sc[0] == 4: _c[0] = _et  # noqa: E701
                if _sc[0] >= 5: return _status_snap([_wrow("mac-1", "3.2.0", 110.0 + _sc[0] * 3.0)])  # noqa: E701
                return _status_snap([_wrow("mac-1", "3.1.0" if _sc[0] == 2 else "3.2.0", 98.0 + _sc[0] * 3.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
            with mock.patch.object(worker_drain, "request_worker_resume", side_effect=lambda *_a, _ct=cap_to, **kw: (_ct.append(kw.get("timeout_seconds")), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1]):
                res_rs_to = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", settle_timeout=6.0, worker_status_fn=lambda **_kw: _host_ok(), status_fn=_st_rs, drain_fn=lambda *_a, _sr=sr_rs, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], worker_update_fn=lambda **_kw: _upd_ok("mac-1", "3.2.0"), sleep=lambda s, _c=clk_sr: _c.__setitem__(0, _c[0] + s), monotonic=lambda _c=clk_sr: _c[0])
            self.assertEqual((res_rs_to["ok"], cap_to), (exp_cap is not None, [] if exp_cap is None else [exp_cap]))

    def test_upgrade_worker_safely_guards_conflicts_lost_response_and_remote_interrupts(self) -> None:
        # Unregistered worker aborts BEFORE acquiring global drain; immediate drain still revalidates host before update.
        res_unreg = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=lambda *_a, **_kw: _status_snap([_wrow("other-1", "3.1.0", 100.0)]), drain_fn=lambda *_a, **_kw: self.fail("must not drain unregistered worker"), worker_update_fn=lambda **_kw: self.fail("must not update"))
        self.assertEqual((res_unreg["ok"], "not registered" in res_unreg["error"]), (False, True))

        for post_st, exp_post in (({**_host_ok(), "running": False}, "not verified running"), (_host_ok(wid="mac-rotated"), "worker_id changed during drain"), (_host_ok(cp_ok=False), "credential check failed")):
            ws_imm, imm_res = [_host_ok(), post_st], []
            res_imm = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda _q=ws_imm, **_kw: _q.pop(0), status_fn=lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 95.0)]), drain_fn=lambda *_a, **kw: {**_dres("*", kw["reason"]), "waited": False}, worker_update_fn=lambda **_kw: self.fail("must not update"), resume_fn=lambda *_a, _r=imm_res, **kw: (_r.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1])
            self.assertEqual((res_imm["ok"], exp_post in res_imm["error"], imm_res), (False, True, [DRAIN_TOKEN]))

        # Post-drain live running-version downgrade guard, active_jobs>0, and pre-drain stale heartbeat all block update cleanly and release drain.
        for bad_row, exp_b in ((_wrow("mac-1", "3.5.0", 100.0, draining=True, drained=True), "running worker version 3.5.0 is ahead"), (_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True, active_jobs=1), "fresh idle post-drain heartbeat"), (_wrow("mac-1", "3.1.0", 0.5, draining=True, drained=True), "fresh idle post-drain heartbeat")):
            sr_dg, sc_dg, clk_dg = [""], [0], [0.0]
            res_dg = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", drain_timeout=5.0, worker_status_fn=lambda **_kw: _host_ok(ver="3.1.0"), drain_fn=lambda *_a, _sr=sr_dg, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], status_fn=lambda *_a, _br=bad_row, _sr=sr_dg, _sc=sc_dg, **_kw: (_sc.__setitem__(0, _sc[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if _sc[0] == 1 else _status_snap([_br], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))[1], worker_update_fn=lambda **_kw: self.fail("must not update when guarded"), resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}, sleep=lambda s, _c=clk_dg: _c.__setitem__(0, _c[0] + s), monotonic=lambda _c=clk_dg: _c[0])
            self.assertEqual((res_dg["ok"], exp_b in res_dg["error"], res_dg["resume"]["ok"]), (False, True, True))

        # Any exception during update (remote SSH disconnect, local wrapped timeout, or Ctrl-C) leaves drain active.
        for exc_case, host_case in ((runners.RunnerError("ssh connection closed"), "mac-mini.local"), (worker_service.WorkerServiceError("worker command timed out"), None)):
            sr_ri, sc_ri = [""], [0]
            res_rto = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", ssh_host=host_case, worker_status_fn=lambda **_kw: _host_ok(), drain_fn=lambda *_a, _sr=sr_ri, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], status_fn=lambda *_a, _sr=sr_ri, _sc=sc_ri, **_kw: (_sc.__setitem__(0, _sc[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if _sc[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))[1], worker_update_fn=lambda _e=exc_case, **_kw: (_ for _ in ()).throw(_e), resume_fn=lambda *_a, **_kw: self.fail("must leave drain active when update raises"))
            self.assertEqual((res_rto["ok"], res_rto["resume"]["skipped"]), (False, True))

        sr_li, sc_li = [""], [0]
        with self.assertRaises(KeyboardInterrupt):
            worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), drain_fn=lambda *_a, **kw: (sr_li.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], status_fn=lambda *_a, **_kw: (sc_li.__setitem__(0, sc_li[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if sc_li[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": sr_li[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))[1], worker_update_fn=lambda **_kw: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c")), resume_fn=lambda *_a, **_kw: self.fail("must leave drain active when local update is interrupted"))

        # Lost HTTP response on POST /worker/drain (no drain_token) NEVER calls resume and reports drain_uncertain=True.
        ok_st = lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 95.0)])  # noqa: E731
        res_lost_resp = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError("connection reset")), worker_update_fn=lambda **_kw: self.fail("must not update"), resume_fn=lambda *_a, **_kw: self.fail("must not resume without drain_token"))
        self.assertEqual((res_lost_resp["ok"], res_lost_resp.get("drain_uncertain"), res_lost_resp["resume"]["ok"], res_lost_resp["resume"]["drain_uncertain"]), (False, True, False, True))

        # 409 on acquire NEVER calls resume; timeout carrying exc.drain_token & KeyboardInterrupt during poll release exact token.
        res_409 = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainConflictError("HTTP 409", status_code=409)), worker_update_fn=lambda **_kw: self.fail("must not update"), resume_fn=lambda *_a, **_kw: self.fail("must not resume on 409 acquire"))
        self.assertEqual((res_409["ok"], res_409["resume"]), (False, None))

        to_tok: list[str] = []
        res_dto = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError("drain timed out", drain_token=DRAIN_TOKEN)), worker_update_fn=lambda **_kw: self.fail("must not update"), resume_fn=lambda *_a, **kw: (to_tok.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1])
        self.assertEqual((res_dto["ok"], to_tok, res_dto["resume"]["ok"]), (False, [DRAIN_TOKEN], True))

        int_tok: list[str] = []
        with mock.patch.object(worker_drain, "request_worker_drain", side_effect=lambda *_a, **kw: _dres("*", kw["reason"], drained=False, in_flight=1)), mock.patch.object(worker_drain, "fetch_worker_status", side_effect=[_status_snap([_wrow("mac-1", "3.1.0", 95.0)]), KeyboardInterrupt("sigint")]), self.assertRaises(KeyboardInterrupt):
            worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), resume_fn=lambda *_a, **kw: (int_tok.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1])
        self.assertEqual(int_tok, [DRAIN_TOKEN])


if __name__ == "__main__":
    unittest.main()
