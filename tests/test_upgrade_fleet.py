"""Offline unit tests for `code_mower.upgrade_fleet` connection and readiness helpers."""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import doctor_fleet, self_update, upgrade, upgrade_fleet, worker, worker_drain, worker_service  # noqa: E402

SECRET_TOKEN = "worker-cred-val"
DRAIN_TOKEN = "drain-cas-tok-" + ("8" * 16)
DRAIN_ID = hashlib.sha256(DRAIN_TOKEN.encode("ascii")).hexdigest()[:16]
GATE_URL = "https://gate.example.com"


def _readyz(ver: str = "3.2.0", status: str = "ok", **extra: object) -> bytes:
    return json.dumps({"schema": doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": status, "version": ver, **extra}).encode("utf-8")


def _wrow(wid: str = "mac-1", ver: str = "3.1.0", seen: float = 100.0, *, draining: bool = False) -> dict[str, Any]:
    return {"worker_id": wid, "status": "online", "stale": False, "version": ver, "last_seen_at": seen, "in_flight_jobs": 0, "active_jobs": 0, "draining": draining, "drained": draining}


def _wsnap(workers: list[dict[str, Any]], *, draining: list[dict[str, Any]] | None = None, g: bool = False) -> dict[str, Any]:
    return {"schema": worker_drain.WORKER_STATUS_SCHEMA, "ok": True, "draining": g, "global_draining": g, "drained": g, "in_flight_jobs": 0, "online_workers": len(workers), "draining_workers": list(draining or ()), "workers": workers}


class UpgradeFleetHelpersTests(unittest.TestCase):
    def test_resolve_fleet_connection_single_read_and_url_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            wenv = home / worker.DEFAULT_WORKER_ENV_REL
            wenv.parent.mkdir(parents=True)
            wenv.write_text(f"CODE_MOWER_CONTROL_PLANE_URL={GATE_URL}\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(wenv, 0o600)

            real_load = worker.load_worker_env
            loads = 0

            def _counting_load(*a: object, **kw: object) -> dict[str, str]:
                nonlocal loads
                loads += 1
                return real_load(*a, **kw)  # type: ignore[arg-type]

            def _conn(**ov: object) -> upgrade_fleet.FleetConnection:
                base: dict[str, object] = {
                    "cloud_gate_url": None, "cfg": {}, "fleet_config": None, "env_file": None, "ssh_host": None,
                    "allow_insecure_localhost": False, "skip_cloud_gate": False, "skip_worker": False,
                    "require_worker_token": True, "env": {"HOME": str(home)}, "home": home,
                }
                base.update(ov)
                return upgrade_fleet.resolve_fleet_connection(**base)  # type: ignore[arg-type]

            with mock.patch.object(worker, "load_worker_env", side_effect=_counting_load):
                conn = _conn(cfg={"cloud_gate_url": GATE_URL}, fleet_config=home / "fleet.json", ssh_host="mac-mini.local")
            self.assertEqual((loads, conn.gate_url, conn.worker_cp_url, conn.worker_token), (1, GATE_URL, GATE_URL, SECRET_TOKEN))
            self.assertNotIn(SECRET_TOKEN, repr(conn))

            # Explicit --fleet-config without URL rejects missing URL before ever loading default worker.env.
            with mock.patch.object(worker, "load_worker_env", side_effect=AssertionError("must not read worker.env")):
                for req_tok in (False, True):
                    with self.assertRaisesRegex(ValueError, "cloud_gate_url is required"):
                        _conn(fleet_config=home / "fleet.json", require_worker_token=req_tok, env={"HOME": str(home), "CODE_MOWER_CLOUD_GATE_URL": "https://ambient.example.com"})
                # skip_worker=True with missing cloud_gate_url also never touches default worker.env.
                with self.assertRaisesRegex(ValueError, "cloud_gate_url is required"):
                    _conn(skip_worker=True)
            # Ambient CODE_MOWER_CONTROL_PLANE_URL is honored when --fleet-config is not explicitly set.
            conn_env = _conn(env={"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: GATE_URL, worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN})
            self.assertEqual((conn_env.gate_url, conn_env.worker_token), (GATE_URL, SECRET_TOKEN))

            # Default worker.env with mismatched or missing URL fails closed before sending credentials.
            for content in (
                f"CODE_MOWER_CONTROL_PLANE_URL=https://other.example.com\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n",
                f"{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n",
                f"CODE_MOWER_CONTROL_PLANE_URL={GATE_URL}\nCODE_MOWER_CLOUD_GATE_URL=https://other.example.com\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n",
            ):
                wenv.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    _conn(cloud_gate_url=GATE_URL)

            # Explicit --env-file takes precedence over ambient URLs, never inherits ambient URLs/tokens, and resolves without HOME.
            custom_env = home / "custom.env"
            custom_env.write_text(f"CODE_MOWER_CLOUD_GATE_URL={GATE_URL}\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(custom_env, 0o600)
            conn_c = _conn(env_file=custom_env, env={"HOME": str(home), "CODE_MOWER_CLOUD_GATE_URL": "https://ambient.example.com"})
            self.assertEqual((conn_c.gate_url, conn_c.worker_token), (GATE_URL, SECRET_TOKEN))
            tok_only = home / "tok-only.env"
            tok_only.write_text(f"{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(tok_only, 0o600)
            with self.assertRaisesRegex(ValueError, "cloud_gate_url is required"):
                _conn(env_file=tok_only, env={"HOME": str(home), "CODE_MOWER_CLOUD_GATE_URL": "https://ambient.example.com"})
            no_tok_env = home / "no-tok.env"
            no_tok_env.write_text(f"CODE_MOWER_CONTROL_PLANE_URL={GATE_URL}\n", encoding="utf-8")
            os.chmod(no_tok_env, 0o600)
            with self.assertRaises(worker.WorkerError):
                _conn(env_file=no_tok_env, env={"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN})
            for amb_env in (
                {"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN},
                {"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: "https://other.example.com", worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN},
            ):
                with self.assertRaisesRegex(ValueError, "ambient CODE_MOWER_WORKER_TOKEN must be bound"):
                    _conn(cloud_gate_url=GATE_URL, env=amb_env)
            self.assertEqual(_conn(cloud_gate_url="http://not-a-valid-gate", env_file=home / "missing.env", ssh_host="mac-mini.local", skip_cloud_gate=True, skip_worker=True), upgrade_fleet.FleetConnection(None, None, None))
            with mock.patch.object(worker_service, "_home", side_effect=AssertionError("no home")):
                conn_no_home = _conn(env_file=custom_env, env={}, home=None)
            self.assertEqual((conn_no_home.gate_url, conn_no_home.worker_token), (GATE_URL, SECRET_TOKEN))
            # Symlinked --env-file is refused, and symlinked-parent '..' traversal preserves the real OS path.
            link_env = home / "link.env"
            link_env.symlink_to(custom_env)
            with self.assertRaises(worker.WorkerError):
                _conn(env_file=link_env, env={}, home=None)
            other_root = home / "alt" / "nested"
            other_root.mkdir(parents=True)
            (home / "alt" / "real.env").write_text(f"CODE_MOWER_CONTROL_PLANE_URL=https://alt.example.com\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(home / "alt" / "real.env", 0o600)
            alt_link = home / "alt_link"
            alt_link.symlink_to(other_root)
            self.assertEqual(_conn(env_file=Path(f"{alt_link}/../real.env"), env={}, home=None).gate_url, "https://alt.example.com")
            # Default worker.env under a symlinked HOME/.. traversal preserves OS path semantics too.
            (home / "alt" / worker.DEFAULT_WORKER_ENV_REL).parent.mkdir(parents=True, exist_ok=True)
            (home / "alt" / worker.DEFAULT_WORKER_ENV_REL).write_text(f"CODE_MOWER_CONTROL_PLANE_URL=https://def.example.com\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(home / "alt" / worker.DEFAULT_WORKER_ENV_REL, 0o600)
            self.assertEqual(_conn(home=Path(f"{alt_link}/.."), env={}).gate_url, "https://def.example.com")
            bad_url_env = home / "bad-url.env"
            bad_url_env.write_text(f"CODE_MOWER_CONTROL_PLANE_URL={GATE_URL}\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(bad_url_env, 0o600)
            with mock.patch.object(upgrade_fleet.worker_upgrade, "_validate_cp_url", side_effect=ValueError(f"bad url {SECRET_TOKEN}")), self.assertRaises(ValueError) as bad_ctx:
                _conn(env_file=bad_url_env, env={}, home=None)
            self.assertEqual(("bad url" in str(bad_ctx.exception), SECRET_TOKEN in str(bad_ctx.exception)), (True, False))

    def test_verify_control_plane_readyz_convergence_and_timeout(self) -> None:
        now = [0.0]
        it = iter([(503, b"", None), http.client.BadStatusLine("bad"), (200, _readyz("3.1.0"), None), (200, _readyz("3.2.0"), None)])
        ok = upgrade_fleet.verify_control_plane_readyz(
            f"{GATE_URL}/", target_version="3.2.0", timeout_seconds=10.0, poll_interval=1.0,
            http_get=lambda *_a: (_ for _ in ()).throw(x) if isinstance((x := next(it)), BaseException) else x,  # type: ignore[arg-type, return-value]
            sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0],
        )
        self.assertEqual((ok["ok"], ok["version"], ok["polls"]), (True, "3.2.0", 4))
        t_late = [0.0]
        late = upgrade_fleet.verify_control_plane_readyz(
            GATE_URL, target_version="3.2.0", timeout_seconds=3.0, poll_interval=1.0,
            http_get=lambda *_a: (t_late.__setitem__(0, t_late[0] + 5.0), (200, _readyz("3.2.0"), None))[1],
            sleep=lambda s: t_late.__setitem__(0, t_late[0] + s), monotonic=lambda: t_late[0],
        )
        self.assertEqual((late["ok"], "timed out" in late["error"], "docker/gate.Dockerfile" in late["remediation"]), (False, True, True))
        dup_json = f'{{"schema":"{doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA}","status":"ok","version":"3.1.0","version":"3.2.0"}}'.encode()
        nan_json = f'{{"schema":"{doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA}","status":"ok","version":"3.2.0","x":NaN}}'.encode()
        for raw_bad in ((b"[" * 2000) + (b"]" * 2000), dup_json, nan_json):
            t_bad = [0.0]
            bad_json = upgrade_fleet.verify_control_plane_readyz(GATE_URL, target_version="3.2.0", timeout_seconds=1.0, poll_interval=1.0, http_get=lambda *_a, _b=raw_bad: (200, _b, None), sleep=lambda s, _t=t_bad: _t.__setitem__(0, _t[0] + s), monotonic=lambda _t=t_bad: _t[0])
            self.assertEqual((bad_json["ok"], "invalid Cloud Gate health payload" in bad_json["error"]), (False, True))
        # Remote /readyz status control chars/newlines are sanitized and ambient/resolved secrets straddling 64 chars are redacted before truncation.
        t_ctl = [0.0]
        resolved_tok = "resolved-cred-val"
        with mock.patch.dict(os.environ, {worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}):
            ctl_res = upgrade_fleet.verify_control_plane_readyz(GATE_URL, target_version="3.2.0", timeout_seconds=1.0, poll_interval=1.0, redact_secrets=(resolved_tok,), http_get=lambda *_a: (200, _readyz("3.2.0", status=f"degraded\n\x1b[31m{resolved_tok}{'a' * 35}{SECRET_TOKEN}"), None), sleep=lambda s: t_ctl.__setitem__(0, t_ctl[0] + s), monotonic=lambda: t_ctl[0])
        self.assertEqual((ctl_res["ok"], "\n" in ctl_res["error"], "\x1b" in ctl_res["error"], "worker-cred" in ctl_res["error"], "resolved-cred" in ctl_res["error"], "degraded" in ctl_res["error"]), (False, False, False, False, False, True))

    def test_orchestrator_remote_vs_local_order_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "worker_host": "mac-mini.local"}), encoding="utf-8")
            bound_env = {"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: GATE_URL, worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}

            # Dry-run step ordering: remote SSH puts local_cli before worker; local worker (and legacy runners_host-only config) puts worker before local_cli.
            dr_rem = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, self_update_fn=lambda **_kw: {"ok": True, "status": "dry_run"}, env={"HOME": str(home)}, home=home)
            legacy_cfg = home / "legacy-runner.json"
            legacy_cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "runners_host": "runner.local"}), encoding="utf-8")
            dr_loc = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=legacy_cfg, self_update_fn=lambda **_kw: {"ok": True, "status": "dry_run"}, env={"HOME": str(home), "CODE_MOWER_FLEET_RUNNERS_HOST": "runner.local"}, home=home)
            self.assertEqual(([s["step"] for s in dr_rem["steps"]], [s["step"] for s in dr_loc["steps"]], dr_loc["worker_host"]), (["cloud_gate", "local_cli", "worker", "doctor"], ["cloud_gate", "worker", "local_cli", "doctor"], "local"))

            # Remote SSH apply order: cloud_gate -> local_cli -> drain -> worker_update -> resume -> doctor.
            order: list[str] = []
            seen_reason, polls, now = [""], [0], [0.0]

            def _mk_status(tag: str) -> Any:
                def _status(*_a: Any, **_kw: Any) -> dict[str, Any]:
                    polls[0] += 1
                    d_mk = [{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
                    if "drain" not in order:
                        return _wsnap([_wrow("mac-1", "3.1.0", 95.0)])
                    if tag not in order:
                        return _wsnap([_wrow("mac-1", "3.1.0", 98.0 + polls[0] * 2.0, draining=True)], draining=d_mk, g=True)
                    if "resume" not in order:
                        return _wsnap([_wrow("mac-1", "3.2.0", 120.0 + polls[0] * 2.0, draining=True)], draining=d_mk, g=True)
                    return _wsnap([_wrow("mac-1", "3.2.0", 160.0 + polls[0] * 5.0)])
                return _status

            w_st = lambda **_kw: {"ok": True, "healthy": True, "running": True, "version": "3.1.0", "worker_id": "mac-1", "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "worker_status": {"ok": True, "worker_online": True}}}  # noqa: E731
            w_upd = lambda **kw: (order.append(f"worker_update:{kw['host'] or 'local'}"), {"ok": True, "status": "updated", "host": kw["host"] or "local", "before_version": "3.1.0", "after_version": "3.2.0", "restart": {"ok": True, "restarted": True}, "service": {"ok": True, "healthy": True, "running": True, "version": "3.2.0", "worker_id": "mac-1", "control_plane_url": GATE_URL, "control_plane_auth_ready": True}})[1]  # noqa: E731
            no_local_worker = lambda argv, **_kw: subprocess.CompletedProcess(argv, 113, "", "Could not find service")  # noqa: E731
            common_kw: dict[str, Any] = {
                "apply": True, "version": "3.2.0", "fleet_config": cfg, "fetch_version": lambda: "3.2.0", "env": bound_env, "home": home, "run": no_local_worker,
                "http_get": lambda *_a: (order.append("cloud_gate"), (200, _readyz("3.2.0"), None))[1],
                "worker_status_fn": w_st, "worker_update_fn": w_upd,
                "drain_fn": lambda *_a, **kw: (order.append("drain"), seen_reason.__setitem__(0, kw["reason"]), {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": kw["reason"], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID, "drain_token": DRAIN_TOKEN})[2],
                "resume_fn": lambda *_a, **_kw: (order.append("resume"), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
                "doctor_fn": lambda **kw: (order.append(f"doctor:{kw['worker_host']}"), doctor_fleet.FleetReport("3.2.0", None, (), (), 5))[1],
                "sleep": lambda s: now.__setitem__(0, now[0] + s), "monotonic": lambda: now[0],
            }
            rep_rem = upgrade_fleet.run_fleet_upgrade(**common_kw, self_update_fn=lambda **kw: (order.append("local_cli"), {"ok": True, "status": "updated", "new_version": kw["version"]})[1], status_fn=_mk_status("worker_update:mac-mini.local"))
            self.assertEqual((rep_rem["ok"], rep_rem["status"], order), (True, "upgraded", ["cloud_gate", "local_cli", "drain", "worker_update:mac-mini.local", "resume", "doctor:mac-mini.local"]))
            rendered = json.dumps(rep_rem) + upgrade_fleet.render_fleet_upgrade_text(rep_rem)
            self.assertTrue(SECRET_TOKEN not in rendered and DRAIN_TOKEN not in rendered)

            # Local worker apply preflights local CLI (dry-run), upgrades drained worker FIRST, then skips pip when live CLI is at target_version.
            order.clear()
            polls[0], now[0] = 0, 0.0
            def _dry_only_self_update(**kw: Any) -> dict[str, Any]:
                if not kw.get("dry_run"):
                    raise AssertionError("must skip pip when shared CLI already upgraded")
                order.append("local_preflight")
                return {"ok": True, "status": "dry_run"}
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.2.0"), mock.patch.object(self_update, "run_self_update", side_effect=_dry_only_self_update):
                rep_loc = upgrade_fleet.run_fleet_upgrade(**common_kw, worker_host="local", status_fn=_mk_status("worker_update:local"))
            loc_step = next(s for s in rep_loc["steps"] if s["step"] == "local_cli")
            self.assertEqual((rep_loc["ok"], loc_step["status"], order), (True, "up_to_date", ["cloud_gate", "local_preflight", "drain", "worker_update:local", "resume", "doctor:local"]))

            # Failing local CLI preflight aborts before draining/mutating local worker; malformed fleet hosts/repos fail closed.
            w_called: list[bool] = []
            pre_loc_fail = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "worker_host": "local", "drain_fn": lambda *_a, **_kw: w_called.append(True), "self_update_fn": lambda **_kw: {"ok": False, "error": "editable install"}})
            self.assertEqual((pre_loc_fail["ok"], w_called), (False, []))
            bad_cfg = home / "bad-host.json"
            for bad_doc in ({"repos": [], "cloud_gate_url": GATE_URL, "worker_host": "   "}, {"repos": [], "cloud_gate_url": GATE_URL, "host": 123}, {"repos": ["not-a-repo"], "cloud_gate_url": GATE_URL}):
                bad_cfg.write_text(json.dumps(bad_doc), encoding="utf-8")
                with self.assertRaises((ValueError, upgrade_fleet.runners.RunnerError)):
                    upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=bad_cfg, env={"HOME": str(home)}, home=home)

            # Skipping local CLI with a local worker upgrade fails closed; skipping worker with an active local worker fails closed.
            with self.assertRaisesRegex(ValueError, "--skip-local cannot be combined"):
                upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, worker_host="local", skip_local=True, env={"HOME": str(home)}, home=home)
            local_mutated: list[bool] = []
            active_w_rep = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, worker_host="local", skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", worker_status_fn=lambda **_kw: {"loaded": True, "running": True}, self_update_fn=lambda **_kw: (local_mutated.append(True), {"ok": True, "new_version": "3.2.0"})[1], env=bound_env, home=home)
            self.assertEqual((active_w_rep["ok"], local_mutated, "local LaunchAgent worker is loaded/running" in active_w_rep["steps"][1]["error"]), (False, [], True))

            # Implicit version passes version=None, preserves fleet.json host alias under --skip-worker, honors --skip-cloud-gate, and sanitizes control chars.
            seen_loc_vers, seen_doc = [], []
            fail_chk = doctor_fleet.DoctorCheck("fleet.worker_version", doctor_fleet.STATUS_FAIL, f"stale\x1b[31m\n{SECRET_TOKEN}", remediation="re-run\x1b[0m worker upgrade")
            cfg_wh = home / "fleet-wh.json"
            cfg_wh.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "host": "mac-mini.local"}), encoding="utf-8")
            doc_rep = upgrade_fleet.run_fleet_upgrade(apply=True, fleet_config=cfg_wh, skip_cloud_gate=True, skip_worker=True, fetch_version=lambda: "99.0.0", self_update_fn=lambda **kw: (seen_loc_vers.append(kw["version"]), {"ok": True, "status": "updated", "new_version": "99.0.0"})[1], doctor_fn=lambda **kw: (seen_doc.append((kw["cloud_gate_url"], kw["worker_host"])), doctor_fleet.FleetReport("99.0.0", None, (), (fail_chk,), 5))[1], run=no_local_worker, env=bound_env, home=home)
            doc_step = next(s for s in doc_rep["steps"] if s["step"] == "doctor")
            doc_txt = upgrade_fleet.render_fleet_upgrade_text({**doc_rep, "steps": [*doc_rep["steps"], {"step": "worker", "status": "error", "error": "boom\x1b[31m\nraw"}]})
            self.assertEqual((doc_rep["ok"], seen_loc_vers, seen_doc, doc_step["failed_checks"][0]["name"], SECRET_TOKEN in json.dumps(doc_rep), "\x1b" in doc_step["failed_checks"][0]["message"], "\x1b" in doc_txt), (False, [None], [("", "mac-mini.local")], "fleet.worker_version", False, False, False))
            self.assertIn("fleet.worker_version", doc_txt)
            # Implicit up_to_date no-op verifies on-disk CLI and retries with current_version=disk_ver (keeping version=None); empty CODE_MOWER_FLEET_REPOS overrides invalid default fleet.json repos.
            seen_su: list[tuple[str | None, str | None]] = []
            (home / ".config" / "code-mower").mkdir(parents=True, exist_ok=True)
            (home / ".config" / "code-mower" / "fleet.json").write_text(json.dumps({"repos": ["not-a-repo"], "cloud_gate_url": GATE_URL}), encoding="utf-8")
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(self_update, "run_self_update", side_effect=lambda **kw: (seen_su.append((kw["version"], kw.get("current_version"))), {"ok": True, "status": "up_to_date" if kw.get("current_version") is None else "updated", "command": None if kw.get("current_version") is None else ["pip"], "new_version": "99.0.0"})[1]):
                noop_rep = upgrade_fleet.run_fleet_upgrade(apply=True, skip_cloud_gate=True, skip_worker=True, skip_doctor=False, fetch_version=lambda: "99.0.0", doctor_fn=lambda **_kw: doctor_fleet.FleetReport("99.0.0", None, (), (), 5), run=no_local_worker, env={"HOME": str(home), "CODE_MOWER_FLEET_REPOS": ""}, home=home)
            self.assertEqual((noop_rep["ok"], seen_su), (True, [(None, None), (None, "3.1.0")]))

            # Installed-CLI doctor subprocess strips PYTHONPATH/token, passes >=600s timeout, and verifies cli_version == target_version.
            seen_sub, sub_cli_ver = [], ["99.0.0"]
            _sub_run = lambda argv, **kw: subprocess.CompletedProcess(argv, 113, "", "Could not find service") if (argv and argv[0] == "launchctl") else (seen_sub.append((kw.get("timeout"), dict(kw.get("env") or {}))), subprocess.CompletedProcess(argv, 0, json.dumps({**doctor_fleet.FleetReport("99.0.0", None, (), (), 5).as_dict(), "cli_version": sub_cli_ver[0]}), ""))[1]  # noqa: E731
            sub_kw: dict[str, Any] = {"apply": True, "fleet_config": cfg, "skip_cloud_gate": True, "skip_worker": True, "fetch_version": lambda: "99.0.0", "self_update_fn": lambda **_kw: {"ok": True, "status": "updated", "new_version": "99.0.0"}, "cli_python": "/fake/bin/python", "run": _sub_run, "home": home}
            sub_rep = upgrade_fleet.run_fleet_upgrade(**sub_kw, env={**bound_env, "PYTHONPATH": "/stale/src"})
            self.assertEqual((sub_rep["ok"], seen_sub[0][0] >= 600.0, "PYTHONPATH" in seen_sub[0][1], worker.WORKER_TOKEN_ENV_KEY in seen_sub[0][1]), (True, True, False, False))
            sub_cli_ver[0] = "98.0.0"
            sub_stale = upgrade_fleet.run_fleet_upgrade(**sub_kw, env=bound_env)
            self.assertEqual((sub_stale["ok"], "instead of target 99.0.0" in next(s for s in sub_stale["steps"] if s["step"] == "doctor")["error"]), (False, True))

            skew_rep = upgrade_fleet.run_fleet_upgrade(apply=True, fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "99.0.0", self_update_fn=lambda **_kw: {"ok": True, "status": "up_to_date", "new_version": "100.0.0"}, run=no_local_worker, env={"HOME": str(home)}, home=home)
            self.assertEqual((skew_rep["ok"], "instead of target 99.0.0" in next(s for s in skew_rep["steps"] if s["step"] == "local_cli")["error"]), (False, True))
            skip_rep = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_local=True, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, env={"HOME": str(home)}, home=home)
            self.assertEqual((skip_rep["ok"], skip_rep["status"]), (True, "skipped"))
            local_called: list[bool] = []
            pre_rep = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, fetch_version=lambda: "3.2.0", env=bound_env, home=home, run=no_local_worker, http_get=lambda *_a: (200, _readyz("3.2.0"), None), worker_status_fn=lambda **_kw: (_ for _ in ()).throw(worker_service.WorkerServiceError(f"down {SECRET_TOKEN}")), self_update_fn=lambda **_kw: (local_called.append(True), {"ok": True})[1])
            self.assertEqual((pre_rep["ok"], local_called, SECRET_TOKEN not in json.dumps(pre_rep)), (False, [], True))

    def test_upgrade_cli_fleet_flag_conflicts(self) -> None:
        for argv, exp in ((["--fleet", "--repo", ".", "--json"], "--fleet cannot be combined"), (["--fleet", "--pin-only", "--json"], "--pin-only"), (["--worker-host", "mac-mini.local", "--json"], "require --fleet")):
            with contextlib.redirect_stdout(buf := io.StringIO()):
                rc = upgrade.main(argv)
            self.assertEqual((rc, exp in buf.getvalue()), (2, True))
        with contextlib.redirect_stdout(buf := io.StringIO()):
            rc = upgrade.main(["--fleet", "--dry-run", "--version", "3.2.0", "--skip-local", "--skip-cloud-gate", "--skip-worker", "--skip-doctor", "--json"])
        self.assertEqual((rc, json.loads(buf.getvalue())["status"]), (0, "planned"))


if __name__ == "__main__":
    unittest.main()
