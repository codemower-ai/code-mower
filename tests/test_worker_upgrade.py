"""Offline unit tests for `code_mower.worker_upgrade` preflight and convergence checks."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import worker, worker_drain, worker_service, worker_upgrade  # noqa: E402

SECRET_TOKEN, GATE_URL, OTHER_DRAIN_ID = "cmw-secret-tok-999", "https://gate.example.com", "aaaa222233334444"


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

        # Invalid/errored status polls after clearing the barrier reset the barrier so two fresh valid polls are required (#1508).
        for bad_poll in (
            worker_drain.WorkerDrainError("transient 503"),
            ValueError("bad json"),
            None,
            {"schema": "wrong.v1", "global_draining": False, "draining_workers": [], "workers": [_wrow("mac-1", "3.2.0", 121.0)]},
            {"schema": worker_drain.WORKER_STATUS_SCHEMA, "global_draining": False, "draining_workers": [], "workers": "not-a-list"},
            {**_status_snap([_wrow("mac-1", "3.2.0", 121.0)]), "draining": True},
        ):
            inv_snaps: list[Any] = [
                _status_snap([_wrow("mac-1", "3.2.0", 115.0)]),  # clears initial barrier (min_seen=115.0)
                bad_poll,  # invalid poll MUST reset barrier!
                _status_snap([_wrow("mac-1", "3.2.0", 120.0)]),  # re-clears barrier only (must NOT converge yet)
                _status_snap([_wrow("mac-1", "3.2.0", 125.0)]),  # strictly fresher AFTER re-cleared barrier -> converges!
            ]
            inv_now = [0.0]
            self.assertTrue(
                worker_upgrade.wait_worker_converged(
                    lambda *_a, _s=inv_snaps, **_kw: (_ for _ in ()).throw(x) if isinstance((x := _s.pop(0)), BaseException) else x,
                    GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-1", target_version="3.2.0",
                    pre_upgrade_seen={"mac-1": 100.0}, timeout_seconds=20.0,
                    sleep=lambda s, _n=inv_now: _n.__setitem__(0, _n[0] + s), monotonic=lambda _n=inv_now: _n[0],
                ),
            )
            self.assertEqual(inv_snaps, [])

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

        # Same-ID worker upgrade passes readiness after barrier + strictly newer heartbeat; invalid polls reset need_barrier.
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
        for bad_mid in (worker_drain.WorkerDrainError("hiccup"), {"schema": "wrong.v1", "workers": []}):
            rst_clk = [0.0]
            rst_snaps: list[Any] = [
                _status_snap([_wrow("mac-1", "3.2.0", 20.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
                bad_mid,
                _status_snap([_wrow("mac-1", "3.2.0", 25.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
                _status_snap([_wrow("mac-1", "3.2.0", 30.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
            ]
            r_seen, _, r_err2, _, r_conf2 = worker_upgrade._wait_draining_worker_ready(
                lambda *_a, _s=rst_snaps, **_kw: (_ for _ in ()).throw(x) if isinstance((x := _s.pop(0)), BaseException) else x,
                GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", new_wid="mac-1", target_version="3.2.0",
                drain_resp=d_resp, pre_upgrade_seen={"mac-1": 15.0}, allow_insecure_localhost=False,
                deadline=20.0, sleep=lambda s, _c=rst_clk: _c.__setitem__(0, _c[0] + s), monotonic=lambda _c=rst_clk: _c[0],
            )
            self.assertEqual((r_seen, r_err2, r_conf2, rst_snaps), (30.0, None, True, []))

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

    def test_upgrade_status_observer_validates_rows_and_host_heartbeats(self) -> None:
        obs = worker_upgrade._UpgradeStatusObserver(status_fn=lambda *_a, **_kw: {})
        # Malformed status payloads (wrong schema or inconsistent rows) never pollute seen/online/regressed.
        for bad_st in ("bad", {"schema": "wrong.v1", "workers": [_wrow("mac-1", "3.1.0", 500.0)]}, {**_status_snap([_wrow("mac-1", "3.1.0", 500.0)]), "draining": True}):
            obs.observe_status(bad_st)
        self.assertEqual((obs.seen, obs.online, obs.regressed), ({}, set(), set()))
        # Valid status snapshots and host-side worker_seen observations both advance high-water marks and flag regressions.
        obs.observe_status(_status_snap([_wrow("mac-1", "3.1.0", 95.0), _wrow("ghost-1", "3.1.0", 96.0)]))
        obs.observe_host_status({**_host_ok(wid="mac-1"), "control_plane": {"ok": True, "worker_status": {"ok": True, "worker_online": True, "worker_seen": 110.0}}})
        self.assertEqual((obs.seen["mac-1"], "ghost-1" in obs.online, obs.regressed), (110.0, True, set()))
        obs.observe_status(_status_snap([_wrow("mac-1", "3.1.0", 105.0)]))
        self.assertEqual((obs.seen["mac-1"], "mac-1" in obs.regressed), (110.0, True))
        # fetch_status preserves tighter caller timeout_seconds and tighter of self.deadline vs caller _deadline.
        seen_kw: list[dict[str, Any]] = []
        with mock.patch.object(worker_drain, "fetch_worker_status", side_effect=lambda *_a, **kw: (seen_kw.append(kw), _status_snap([_wrow("mac-1", "3.1.0", 120.0)]))[1]):
            obs_dl = worker_upgrade._UpgradeStatusObserver(status_fn=worker_drain.fetch_worker_status, monotonic=lambda: 10.0, deadline=14.0)
            obs_dl.fetch_status(GATE_URL, SECRET_TOKEN, allow_insecure_localhost=False)
            obs_dl.fetch_status(GATE_URL, SECRET_TOKEN, timeout_seconds=1.5, _deadline=20.0)
            obs_dl.fetch_status(GATE_URL, SECRET_TOKEN, timeout_seconds=10.0, _deadline=12.0)
        self.assertEqual([(k["timeout_seconds"], k["_deadline"]) for k in seen_kw], [(4.0, 14.0), (1.5, 14.0), (2.0, 12.0)])
        self.assertEqual(obs_dl.seen["mac-1"], 120.0)
        # Wrapped custom status_fn also enforces observer.deadline before and after returning.
        late_clk = [10.0]
        obs_cust = worker_upgrade._UpgradeStatusObserver(status_fn=lambda *_a, **_k: (late_clk.__setitem__(0, 15.0), _status_snap([_wrow("mac-1", "3.1.0", 999.0)]))[1], monotonic=lambda: late_clk[0], deadline=14.0)
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "drain_timeout exceeded", obs_cust.fetch_status, GATE_URL, SECRET_TOKEN)
        self.assertEqual(obs_cust.seen, {})
        # Caller-only _deadline is also enforced when observer.deadline is None.
        cdl_clk = [10.0]
        obs_nodl = worker_upgrade._UpgradeStatusObserver(status_fn=lambda *_a, **_k: (cdl_clk.__setitem__(0, 15.0), _status_snap([_wrow("mac-1", "3.1.0", 999.0)]))[1], monotonic=lambda: cdl_clk[0], deadline=None)
        self.assertRaisesRegex(worker_drain.WorkerDrainError, "drain_timeout exceeded", obs_nodl.fetch_status, GATE_URL, SECRET_TOKEN, _deadline=14.0)
        self.assertEqual(obs_nodl.seen, {})

    def test_acquire_verified_drain_validation_token_preservation_and_regressions(self) -> None:
        tok = f"drain-test-tok-{'0' * 16}"
        did = hashlib.sha256(tok.encode("ascii")).hexdigest()[:16]
        reason = "fleet upgrade to 3.2.0 [deadbeef]"
        d_ok = {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": reason, "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did, "drain_token": tok}
        d_mk = [{"worker_id": "*", "reason": reason, "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did}]

        def _run_acq(**kw: Any) -> tuple[worker_upgrade._DrainSession, worker_upgrade._UpgradeStatusObserver]:
            mono = kw.pop("monotonic", lambda: 0.0)
            dl = kw.pop("drain_deadline", 10.0)
            obs = kw.pop("observer", worker_upgrade._UpgradeStatusObserver(status_fn=kw.pop("status_fn", lambda *_a, **_k: _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True)), monotonic=mono, deadline=dl))
            sess = worker_upgrade._acquire_verified_drain(
                norm_cp_url=GATE_URL, clean_tok=SECRET_TOKEN, wid=kw.pop("wid", "*"), old_wid="mac-1", valid_ver="3.2.0",
                explicit_version=False, drain_reason=reason, clean_requested_by="fleet-upgrade", ssh_host=None,
                allow_insecure_localhost=False, valid_drain_timeout=10.0, drain_deadline=dl,
                observer=obs, worker_status_fn=kw.pop("worker_status_fn", lambda **_k: _host_ok()), sleep=lambda _s: None, monotonic=mono, **kw,
            )
            return sess, obs

        # Targeted drain, non-finite deadline, and pre-acquisition timeout fail closed without marking drain_attempted; reused session raises ValueError before dispatch.
        with self.assertRaisesRegex(ValueError, "fresh _DrainSession"):
            _run_acq(session=worker_upgrade._DrainSession(drain_attempted=True), drain_fn=lambda *_a, **_k: self.fail("must reject reused session"))
        self.assertEqual((_run_acq(wid="mac-1")[0].drain_attempted, _run_acq(drain_deadline=float("nan"))[0].drain_attempted, _run_acq(monotonic=lambda: 15.0)[0].drain_attempted), (False, False, False))
        # Invalid drain_token from injected drain_fn is rejected; valid on_acquired token is preserved across response mismatch.
        s_bad_tok, _ = _run_acq(drain_fn=lambda *_a, **_k: {**d_ok, "drain_token": "bad token with spaces"})
        self.assertEqual((s_bad_tok.drain_token, "did not complete cleanly" in str(s_bad_tok.error)), (None, True))
        s_bad_id, _ = _run_acq(drain_fn=lambda *_a, **_k: {**d_ok, "drain_id": "fedcba9876543210"})
        self.assertEqual((s_bad_id.drain_token, "did not complete cleanly" in str(s_bad_id.error)), (None, True))
        for bad_dr in ({**d_ok, "requested_by": "other"}, {**d_ok, "drain_token": f"drain-other-tok-{'9' * 16}"}, {**d_ok, "drain_id": "fedcba9876543210"}):
            s_mis, _ = _run_acq(drain_fn=lambda *_a, _bd=bad_dr, **kw: (kw["on_acquired"](d_ok), _bd)[1])
            self.assertEqual((s_mis.drain_token, "did not complete cleanly" in str(s_mis.error)), (tok, True))
        s_bad_oa, _ = _run_acq(drain_fn=lambda *_a, **kw: (kw["on_acquired"]({**d_ok, "requested_by": "other"}), d_ok)[1])
        self.assertEqual((s_bad_oa.drain_token, "did not complete cleanly" in str(s_bad_oa.error)), (None, True))
        s_fail_ok, _ = _run_acq(drain_fn=lambda *_a, **kw: (kw["on_acquired"]({**d_ok, "ok": False}), {**d_ok, "ok": False})[1])
        self.assertEqual((s_fail_ok.drain_token, "did not complete cleanly" in str(s_fail_ok.error)), (None, True))
        s_dup_oa, _ = _run_acq(drain_fn=lambda *_a, **kw: (kw["on_acquired"](d_ok), kw["on_acquired"]({**d_ok, "drain_id": "fedcba9876543210"}), d_ok)[2])
        self.assertEqual((s_dup_oa.drain_token, "did not complete cleanly" in str(s_dup_oa.error)), (tok, True))
        s_unver_exc, _ = _run_acq(drain_fn=lambda *_a, **_k: (_ for _ in ()).throw(worker_drain.WorkerDrainError("timed out", drain_token=tok)))
        self.assertEqual((s_unver_exc.drain_attempted, s_unver_exc.drain_token), (True, None))
        # Unexpected exception raised after verified on_acquired still preserves session.drain_token; rejected callback tokens are scrubbed; BaseException interrupt preserves caller-owned session.
        s_unexp, _ = _run_acq(drain_fn=lambda *_a, **kw: (kw["on_acquired"](d_ok), (_ for _ in ()).throw(RuntimeError(f"unexpected {tok}")))[1])
        self.assertEqual((s_unexp.drain_token, tok in str(s_unexp.error), "unexpected" in str(s_unexp.error)), (tok, False, True))
        rej_tok = f"drain-rej-tok-{'7' * 16}"
        s_rej, _ = _run_acq(drain_fn=lambda *_a, **kw: (kw["on_acquired"]({**d_ok, "requested_by": "other", "drain_token": rej_tok}), (_ for _ in ()).throw(RuntimeError(f"boom {rej_tok}")))[1])
        self.assertEqual((s_rej.drain_token, rej_tok in str(s_rej.error)), (None, False))
        shared_sess = worker_upgrade._DrainSession()
        with self.assertRaises(KeyboardInterrupt):
            _run_acq(session=shared_sess, drain_fn=lambda *_a, **_k: d_ok, status_fn=lambda *_a, **_k: (_ for _ in ()).throw(KeyboardInterrupt("sigint")))
        self.assertEqual((shared_sess.drain_attempted, shared_sess.drain_token), (True, tok))
        s_409, _ = _run_acq(drain_fn=lambda *_a, **_k: (_ for _ in ()).throw(worker_drain.WorkerDrainConflictError("HTTP 409", status_code=409)))
        self.assertEqual((s_409.drain_attempted, s_409.drain_token), (False, None))

        # Default drain path waits for in-flight jobs BEFORE host revalidation, catches host version drift, and preserves drain_token.
        dr_ord, dr_p = [], [0]
        with mock.patch.object(worker_drain, "request_worker_drain", return_value={**d_ok, "drained": False, "in_flight_jobs": 1}):
            s_drift, _ = _run_acq(
                worker_status_fn=lambda **_k: (dr_ord.append("host"), _host_ok(ver="3.5.0"))[1],
                status_fn=lambda *_a, **_k: (dr_p.__setitem__(0, dr_p[0] + 1), _status_snap([{**_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=False), "in_flight_jobs": 1}], draining=d_mk, global_draining=True) if dr_p[0] == 1 else (dr_ord.append("drained"), _status_snap([_wrow("mac-1", "3.1.0", 105.0, draining=True, drained=True)], draining=d_mk, global_draining=True))[1])[1],
            )
        self.assertEqual((dr_ord, s_drift.drain_token, "ahead of target 3.2.0" in str(s_drift.error)), (["drained", "host"], tok, True))

        # Host-side worker_seen higher than final status poll flags regression and fails closed before update.
        s_hreg, _ = _run_acq(
            drain_fn=lambda *_a, **_k: d_ok,
            worker_status_fn=lambda **_k: {**_host_ok(), "control_plane": {"ok": True, "worker_status": {"ok": True, "worker_online": True, "worker_seen": 120.0}}},
            status_fn=lambda *_a, **_k: _status_snap([_wrow("mac-1", "3.1.0", 105.0, draining=True, drained=True)], draining=d_mk, global_draining=True),
        )
        self.assertEqual((s_hreg.drain_token, "heartbeat regressed" in str(s_hreg.error)), (tok, True))

        # Happy path succeeds with validated drain_out (dropping invalid optional metrics & extra keys), redacted session repr, wait=False + capped timeout on injected drain_fn, and observed intermediate polls.
        seen_dkw: list[dict[str, Any]] = []
        inj_p = [0]
        s_ok, obs_ok = _run_acq(
            drain_deadline=6.0, monotonic=lambda: 2.0,
            drain_fn=lambda *_a, **kw: (seen_dkw.append(kw), {**d_ok, "drained": False, "in_flight_jobs": 1, "waited": "yes", "polls": -1, "elapsed_seconds": float("nan"), "secret_extra": tok})[1],
            status_fn=lambda *_a, **_k: (inj_p.__setitem__(0, inj_p[0] + 1), _status_snap([{**_wrow("mac-1", "3.1.0", 98.0, draining=True, drained=False), "in_flight_jobs": 1}, _wrow("peer-9", "3.1.0", 98.0, draining=True, drained=True)], draining=d_mk, global_draining=True) if inj_p[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True))[1],
        )
        self.assertEqual((s_ok.error, s_ok.drain_token, s_ok.drain_out and s_ok.drain_out["drained"], obs_ok.seen["mac-1"], "peer-9" in obs_ok.online, seen_dkw[0]["wait"], seen_dkw[0]["timeout_seconds"], seen_dkw[0]["request_timeout_seconds"], tok in repr(s_ok), "drain_token" in (s_ok.drain_resp or {}), "secret_extra" in (s_ok.drain_resp or {}), any(k in (s_ok.drain_out or {}) for k in ("waited", "polls", "elapsed_seconds"))), (None, tok, True, 100.0, True, False, 4.0, 4.0, False, False, False, False))

        # Tighter observer.deadline caps initial drain acquisition; drain cleared during post-drain host revalidation sets drain_lost=True.
        tight_obs = worker_upgrade._UpgradeStatusObserver(status_fn=lambda *_a, **_k: self.fail("must not poll"), monotonic=lambda: 5.0, deadline=4.0)
        s_tight, _ = _run_acq(observer=tight_obs, drain_deadline=10.0, monotonic=lambda: 5.0, drain_fn=lambda *_a, **_k: self.fail("must not acquire past observer.deadline"))
        self.assertEqual((s_tight.drain_attempted, "exceeded before drain acquisition" in str(s_tight.error)), (False, True))
        lost_p = [0]
        s_lost_post, _ = _run_acq(
            drain_fn=lambda *_a, **_k: d_ok,
            worker_status_fn=lambda **_k: _host_ok(wid="mac-rotated"),
            status_fn=lambda *_a, **_k: (lost_p.__setitem__(0, lost_p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True) if lost_p[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 105.0), _wrow("mac-rotated", "3.1.0", 105.0)]))[1],
        )
        self.assertEqual((s_lost_post.drain_lost, "cleared or replaced during post-drain host check" in str(s_lost_post.error)), (True, True))
        bad_p = [0]
        s_bad_post, _ = _run_acq(
            drain_fn=lambda *_a, **_k: d_ok,
            status_fn=lambda *_a, **_k: (bad_p.__setitem__(0, bad_p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True) if bad_p[0] == 1 else {"schema": "wrong.v1", "workers": [_wrow("mac-1", "3.1.0", 105.0)]})[1],
        )
        self.assertEqual((s_bad_post.drain_lost, "invalid payload during post-drain host check" in str(s_bad_post.error)), (False, True))
        # Deadline expiring right after final _verify_idle fails closed on session.
        fin_t, fin_n = [0.0], [0]
        def _fin_st(*_a: Any, **_k: Any) -> dict[str, Any]:
            fin_n[0] += 1
            if fin_n[0] == 3:
                fin_t[0] = 10.0
            return _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True)
        s_fin_to, _ = _run_acq(drain_fn=lambda *_a, **_k: d_ok, status_fn=_fin_st, drain_deadline=10.0, monotonic=lambda: fin_t[0])
        self.assertEqual((s_fin_to.drain_token, "exceeded after final drain verification" in str(s_fin_to.error)), (tok, True))
        # Post-drain worker_id mismatch scrubs any secret/drain token embedded in worker_id.
        s_wid_ch, _ = _run_acq(drain_fn=lambda *_a, **_k: d_ok, worker_status_fn=lambda **_k: _host_ok(wid=tok), status_fn=lambda *_a, **_k: _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True), _wrow(tok, "3.1.0", 100.0, draining=True, drained=True)], draining=d_mk, global_draining=True))
        self.assertEqual(("worker_id changed during drain" in str(s_wid_ch.error), tok in str(s_wid_ch.error)), (True, False))

        # Host revalidation runs AFTER pre_update_check (PyPI check) and catches host drift occurring during it (#1541).
        puc_ord: list[str] = []
        drifted = [False]
        s_post_puc, _ = _run_acq(
            drain_fn=lambda *_a, **_k: d_ok,
            pre_update_check=lambda rem: (self.assertGreater(rem, 0.0), puc_ord.append("pre_update_check"), drifted.__setitem__(0, True)),
            worker_status_fn=lambda **_k: (puc_ord.append("host_check"), _host_ok(ver="3.5.0" if drifted[0] else "3.1.0"))[1],
        )
        self.assertEqual((puc_ord, s_post_puc.drain_token, "ahead of target 3.2.0" in str(s_post_puc.error)), (["pre_update_check", "host_check"], tok, True))

    def test_upgrade_worker_safely_happy_path_rotation_and_resume_guards(self) -> None:
        tok = f"drain-test-tok-{'0' * 16}"
        did = hashlib.sha256(tok.encode("ascii")).hexdigest()[:16]
        dres = lambda r: {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": r, "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did, "drain_token": tok}  # noqa: E731
        updok = lambda wid, ver, host="local", **extra: {"ok": True, "status": extra.pop("status", "updated"), "before_version": "3.1.0", "restart": {"ok": True, "restarted": extra.pop("restarted", True)}, "service": {**_host_ok(wid=wid, ver=ver, url=extra.pop("cp_url", GATE_URL)), "host": host}}  # noqa: E731

        # Happy path with rotation, secret scrubbing, and post-resume non-draining convergence.
        rot_ord, rot_sr, rot_p, rot_now = [], [""], [0], [0.0]

        def _rot_st(*_a: Any, **_kw: Any) -> dict[str, Any]:
            rot_p[0] += 1
            d_mk = [{"worker_id": "*", "reason": rot_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did}]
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
                return _status_snap([_wrow("mac-1", "3.1.0", 101.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 118.0)])
            return _status_snap([_wrow("mac-1", "3.1.0", 101.0, stale=True, status="stale"), _wrow("mac-2", "3.2.0", 125.0)])

        res_rot = worker_upgrade.upgrade_worker_safely(
            cp_url=f"{GATE_URL}/", token=SECRET_TOKEN, env_token="3.1.0", target_version="3.2.0", ssh_host="mac-mini.local",
            worker_status_fn=lambda **_kw: _host_ok(wid="mac-1", ver="3.1.0"),
            drain_fn=lambda *_a, **kw: (rot_sr.__setitem__(0, kw["reason"]), dres(kw["reason"]))[1],
            worker_update_fn=lambda **kw: {**updok("mac-2", "3.2.0", kw["host"], status=f"updated {SECRET_TOKEN}"), "before_version": "3.1.0"},
            resume_fn=lambda *_a, **kw: (rot_ord.append("resume"), self.assertEqual((kw["expected_drain_token"], kw["expected_reason"]), (tok, rot_sr[0])), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[2],
            status_fn=_rot_st, sleep=lambda s: rot_now.__setitem__(0, rot_now[0] + s), monotonic=lambda: rot_now[0],
        )
        self.assertEqual((res_rot["ok"], rot_ord, rot_p[0]), (True, ["old_online", "pre_resume_ready", "resume"], 9))
        for secret in (SECRET_TOKEN, tok, "3.1.0"):
            self.assertNotIn(secret, json.dumps(res_rot))

        # Targeted drain and invalid remote URL raise scrubbed validation errors without leaking secrets.
        with self.assertRaisesRegex(ValueError, "requires global drain") as vctx:
            worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, worker_id=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: self.fail("must fail before probe"))
        self.assertNotIn(SECRET_TOKEN, str(vctx.exception))
        with self.assertRaises(worker_drain.WorkerDrainError) as uctx:
            worker_upgrade.upgrade_worker_safely(cp_url=f"https://127.0.0.1/{SECRET_TOKEN}", token=SECRET_TOKEN, ssh_host=f"ops@{SECRET_TOKEN}.local", target_version="3.2.0")
        self.assertNotIn(SECRET_TOKEN, str(uctx.exception))
        esc_tok = "cmw-esc\nsecret-1"
        with self.assertRaises(worker_drain.WorkerDrainError) as ectx:
            worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, env_token=esc_tok, worker_id=esc_tok, target_version="3.2.0")
        self.assertNotIn("secret-1", str(ectx.exception))
        with self.assertRaisesRegex(ValueError, "requires global drain") as evctx:
            worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, env={"CODE_MOWER_WORKER_TOKEN": "cmw-env-val-88"}, worker_id="cmw-env-val-88", target_version="3.2.0")
        self.assertNotIn("cmw-env-val-88", str(evctx.exception))
        for bad_upd, exp_u in (({"ok": False, "error": "ssh timed out"}, "ssh timed out"), (updok("mac-1", "3.2.0", restarted=False), "restart.restarted!=true"), (updok("mac-1", "3.2.0", cp_url="https://other.example.com"), "control-plane URL mismatch"), (updok("*", "3.2.0"), "valid post-restart worker_id"), (RuntimeError(f"boom {SECRET_TOKEN} cmw-env-tok-99"), "boom")):
            sr_u, sc_u = [""], [0]
            res_bu = worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", env={"CODE_MOWER_WORKER_TOKEN": "cmw-env-tok-99"},
                worker_status_fn=lambda **_kw: _host_ok(),
                drain_fn=lambda *_a, _sr=sr_u, **kw: (_sr.__setitem__(0, kw["reason"]), dres(kw["reason"]))[1],
                worker_update_fn=lambda _u=bad_upd, **_kw: (_ for _ in ()).throw(_u) if isinstance(_u, BaseException) else _u,
                resume_fn=lambda *_a, **_kw: self.fail("must not resume on unverified update"),
                status_fn=lambda *_a, _sr=sr_u, _sc=sc_u, **_kw: (_sc.__setitem__(0, _sc[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if _sc[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did}], global_draining=True))[1],
            )
            self.assertEqual((res_bu["ok"], exp_u in res_bu["error"], res_bu["drain"] is not None, res_bu["resume"]["skipped"], bool(res_bu.get("drain_uncertain")), bool(res_bu.get("drain_retained")), "cmw-env-tok-99" in json.dumps(res_bu)), (False, True, True, True, True, False, False))

        # Ambiguous acquire sets drain_uncertain; 409 skips resume; mismatched resume worker_id fails closed; lost drain sets drain_lost.
        ok_st = lambda *_a, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 95.0)])  # noqa: E731
        res_amb = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError("reset")), resume_fn=lambda *_a, **_kw: self.fail("no token"))
        self.assertEqual((res_amb["ok"], res_amb.get("drain_uncertain")), (False, True))
        res_409 = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=ok_st, drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainConflictError("409", status_code=409)), resume_fn=lambda *_a, **_kw: self.fail("no resume on 409"))
        self.assertEqual((res_409["ok"], res_409["resume"], res_409.get("drain_uncertain")), (False, None, None))
        for bad_res in ({"ok": True, "worker_id": "mac-1", "draining": False, "in_flight_jobs": 0}, {"ok": True, "worker_id": "*", "draining": True, "in_flight_jobs": 0}, {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": -1}):
            rm_sr, rm_p = [""], [0]
            sec_url = f"https://gate.example.com/{SECRET_TOKEN}"
            res_rm = worker_upgrade.upgrade_worker_safely(
                cp_url=sec_url, token=SECRET_TOKEN, target_version="3.2.0", ssh_host=f"ops@{SECRET_TOKEN}.example.com",
                worker_status_fn=lambda _u=sec_url, **_kw: _host_ok(url=_u),
                drain_fn=lambda *_a, _sr=rm_sr, **kw: (_sr.__setitem__(0, kw["reason"]), dres(kw["reason"]))[1],
                worker_update_fn=lambda _u=sec_url, **_kw: updok("mac-1", "3.2.0", cp_url=_u),
                resume_fn=lambda *_a, _br=bad_res, **_kw: _br,
                status_fn=lambda *_a, _sr=rm_sr, _p=rm_p, **_kw: (_p.__setitem__(0, _p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if _p[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0" if _p[0] <= 4 else "3.2.0", 98.0 + _p[0] * 3.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did}], global_draining=True))[1],
                sleep=lambda _s: None, monotonic=lambda: 0.0,
            )
            self.assertEqual((res_rm["ok"], res_rm.get("drain_uncertain"), bool(res_rm.get("drain_retained")), "invalid resume response" in res_rm["error"], SECRET_TOKEN in json.dumps(res_rm)), (False, True, False, True, False))
        sr_l, sc_l = [""], [0]
        res_lost = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", settle_timeout=5.0,
            worker_status_fn=lambda **_kw: _host_ok(),
            drain_fn=lambda *_a, **kw: (sr_l.__setitem__(0, kw["reason"]), dres(kw["reason"]))[1],
            worker_update_fn=lambda **_kw: updok("mac-1", "3.2.0"),
            resume_fn=lambda *_a, **_kw: self.fail("must not resume after lost drain"),
            status_fn=lambda *_a, **_kw: (sc_l.__setitem__(0, sc_l[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if sc_l[0] == 1 else (_status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": sr_l[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did}], global_draining=True) if sc_l[0] <= 4 else _status_snap([_wrow("mac-1", "3.2.0", 110.0)])))[1],
            sleep=lambda _s: None, monotonic=lambda: 0.0,
        )
        self.assertEqual((res_lost["ok"], res_lost.get("drain_lost"), res_lost.get("drain_retained")), (False, True, False))
        # KeyboardInterrupt during drain verification still runs CAS resume via shared caller-owned session.
        ki_res, ki_p = [], [0]
        with self.assertRaises(KeyboardInterrupt):
            worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
                worker_status_fn=lambda **_kw: _host_ok(),
                drain_fn=lambda *_a, **kw: dres(kw["reason"]),
                worker_update_fn=lambda **_kw: self.fail("must not update on interrupt"),
                resume_fn=lambda *_a, **kw: (ki_res.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
                status_fn=lambda *_a, **_kw: (ki_p.__setitem__(0, ki_p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if ki_p[0] == 1 else (_ for _ in ()).throw(KeyboardInterrupt("sigint")))[1],
            )
        self.assertEqual(ki_res, [tok])

        # Non-UTF-8 (surrogateescape / lone surrogate) env values never crash _scrub and are redacted in raw, repr, and percent-encoded forms (#1529).
        surr_tok, lone_tok = "cmw-surr\udcffval", "cmw-lone\ud800val"
        scrubbed_surr = worker_upgrade._scrub(f"err {surr_tok} {surr_tok!r} cmw-surr%FFval {lone_tok} {lone_tok!r}", surr_tok, lone_tok)
        self.assertTrue(all(x not in scrubbed_surr for x in (surr_tok, "cmw-surr%FFval", "\\udcff", lone_tok, "\\ud800")))
        self.assertIn("[REDACTED]", scrubbed_surr)

        # Unexpected exceptions from initial worker preflight are caught and scrubbed (including non-UTF-8 env secrets) without leaking or draining (#1529).
        for exc_obj, exp_sub in ((RuntimeError(f"boom {SECRET_TOKEN} {surr_tok}"), "preflight: boom"), (RuntimeError(), "preflight: RuntimeError")):
            res_pf_exc = worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
                env={worker.WORKER_TOKEN_ENV_KEY: surr_tok},
                worker_status_fn=lambda _e=exc_obj, **_kw: (_ for _ in ()).throw(_e),
                drain_fn=lambda *_a, **_kw: self.fail("must not drain after initial preflight exception"),
                resume_fn=lambda *_a, **_kw: self.fail("must not resume after initial preflight exception"),
            )
            dumped = json.dumps(res_pf_exc)
            self.assertEqual((res_pf_exc["ok"], res_pf_exc["drain"], res_pf_exc["resume"], exp_sub in res_pf_exc["error"], SECRET_TOKEN in dumped, surr_tok in dumped, "\\udcff" in dumped), (False, None, None, True, False, False, False))

        # Host drift during pre_update_check aborts before worker_update_fn and cleanly resumes the drain (#1541).
        puc_res, puc_sr, puc_p, puc_drift = [], [""], [0], [False]
        res_puc = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
            worker_status_fn=lambda **_kw: _host_ok(wid="mac-drifted" if puc_drift[0] else "mac-1"),
            drain_fn=lambda *_a, **kw: (puc_sr.__setitem__(0, kw["reason"]), dres(kw["reason"]))[1],
            pre_update_check=lambda _rem: puc_drift.__setitem__(0, True),
            worker_update_fn=lambda **_kw: self.fail("must not update worker after post-PyPI host drift"),
            resume_fn=lambda *_a, **kw: (puc_res.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
            status_fn=lambda *_a, **_kw: (puc_p.__setitem__(0, puc_p[0] + 1), _status_snap([_wrow("mac-1", "3.1.0", 95.0)]) if puc_p[0] == 1 else _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True), _wrow("mac-drifted", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": puc_sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did}], global_draining=True))[1],
        )
        self.assertEqual((res_puc["ok"], puc_res, "worker_id changed during drain" in res_puc["error"]), (False, [tok], True))

    def test_rolling_upgrade_resolves_pid_to_deterministic_worker_id_and_bonjour_shift(self) -> None:
        tok = f"drain-roll-tok-{'0' * 16}"
        did = hashlib.sha256(tok.encode("ascii")).hexdigest()[:16]
        reason = "fleet upgrade to 4.1.1 [a1b2c3d4]"
        d_resp = {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": reason, "requested_by": "fleet-upgrade", "requested_at": 10.0, "drain_id": did}
        d_mk = [{"worker_id": "*", "reason": reason, "requested_by": "fleet-upgrade", "requested_at": 10.0, "drain_id": did}]
        # 1. Rolling upgrade from legacy PID-suffixed v4.1.0 (MacStudio.local-48219) -> deterministic v4.1.1 (MacStudio.local-a1b2c3d4)
        #    where the in-memory old remote self-update reports synthesized MacStudio.local-51234.
        polls, resolved, clk = [0], [], [20.0]
        def _status_roll(*_a: Any, **_kw: Any) -> dict[str, Any]:
            polls[0] += 1
            old_row = {**_wrow("MacStudio.local-48219", "4.1.0", 95.0, draining=True, drained=True), "stale": True, "status": "stale"}
            new_row = {**_wrow("MacStudio.local-a1b2c3d4", "4.1.1", 100.0 + polls[0] * 5.0, draining=True, drained=True), "host": "MacStudio.local", "lanes": ["codex", "claude"]}
            other_install_row = {**_wrow("MacStudio.local-deadbeef", "4.1.1", 100.0 + polls[0] * 5.0, draining=True, drained=True), "host": "MacStudio.local", "lanes": ["codex", "claude"]}
            other_row = {**_wrow("MacMini.local-a1b2c3d4", "4.1.1", 100.0 + polls[0] * 5.0, draining=True, drained=True), "host": "MacMini.local", "lanes": ["codex", "claude"]}
            return _status_snap([old_row, new_row, other_install_row, other_row], draining=d_mk, global_draining=True)
        seen_r, _, err_r, lost_r, conf_r = worker_upgrade._wait_draining_worker_ready(
            _status_roll, GATE_URL, SECRET_TOKEN, wid="*", old_wid="MacStudio.local-48219", new_wid="MacStudio.local-51234",
            target_version="4.1.1", drain_resp=d_resp, pre_upgrade_seen={"MacStudio.local-48219": 95.0},
            pre_upgrade_online={"MacStudio.local-48219"}, inferred_new_pid=51234, host_aliases=["MacStudio.local", "MacStudio"],
            expected_lanes=["codex", "claude"], expected_install_suffix="a1b2c3d4", on_resolved_wid=resolved.append,
            allow_insecure_localhost=False, deadline=60.0, sleep=lambda dt: clk.__setitem__(0, clk[0] + dt), monotonic=lambda: clk[0],
        )
        self.assertEqual((err_r, lost_r, conf_r, resolved, seen_r is not None), (None, False, True, ["MacStudio.local-a1b2c3d4"], True))
        # 2. v4.1.1 -> v4.1.2 deterministic upgrade when Bonjour shifts service.status to Mac-a1b2c3d4 while daemon keeps MacStudio.local-a1b2c3d4.
        polls2, resolved2, clk2 = [0], [], [20.0]
        def _status_shift(*_a: Any, **_kw: Any) -> dict[str, Any]:
            polls2[0] += 1
            same_row = {**_wrow("MacStudio.local-a1b2c3d4", "4.1.2", 200.0 + polls2[0] * 5.0, draining=True, drained=True), "host": "MacStudio.local", "lanes": ["codex", "claude"]}
            return _status_snap([same_row], draining=d_mk, global_draining=True)
        seen_s, _, err_s, lost_s, conf_s = worker_upgrade._wait_draining_worker_ready(
            _status_shift, GATE_URL, SECRET_TOKEN, wid="*", old_wid="MacStudio.local-a1b2c3d4", new_wid="Mac-a1b2c3d4",
            target_version="4.1.2", drain_resp=d_resp, pre_upgrade_seen={"MacStudio.local-a1b2c3d4": 195.0},
            pre_upgrade_online={"MacStudio.local-a1b2c3d4"}, inferred_new_pid=59123, host_aliases=["Mac", "MacStudio"],
            expected_lanes=["codex", "claude"], on_resolved_wid=resolved2.append,
            allow_insecure_localhost=False, deadline=60.0, sleep=lambda dt: clk2.__setitem__(0, clk2[0] + dt), monotonic=lambda: clk2[0],
        )
        self.assertEqual((err_s, lost_s, conf_s, resolved2, seen_s is not None), (None, False, True, ["MacStudio.local-a1b2c3d4"], True))


if __name__ == "__main__":
    unittest.main()
