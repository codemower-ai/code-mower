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

from code_mower import __version__, doctor_fleet, fleet_exec, fleet_thin_upgrade, self_update, upgrade, upgrade_fleet, worker, worker_drain, worker_service, worker_upgrade  # noqa: E402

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

    def test_target_config_installed_doctor_and_render_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "fleet.json"
            # Decouples worker targeting from legacy runners_host / CODE_MOWER_FLEET_RUNNERS_HOST, honors empty CODE_MOWER_FLEET_REPOS override, and rejects malformed hosts/repos.
            cfg.write_text(json.dumps({"repos": ["owner/repo"], "runners_host": "runner.local"}), encoding="utf-8")
            t1 = upgrade_fleet._resolve_fleet_target_config(fleet_config=cfg, worker_host=None, skip_doctor=False, env={"HOME": str(home), "CODE_MOWER_FLEET_RUNNERS_HOST": "runner.local"}, home=home)
            self.assertEqual((t1.repos, t1.raw_host, t1.ssh_host, t1.host_label), (["owner/repo"], None, None, "local"))
            (home / ".config" / "code-mower").mkdir(parents=True)
            (home / ".config" / "code-mower" / "fleet.json").write_text(json.dumps({"repos": ["not-a-repo"], "worker_host": "mac-mini.local"}), encoding="utf-8")
            t2 = upgrade_fleet._resolve_fleet_target_config(fleet_config=None, worker_host=None, skip_doctor=False, env={"HOME": str(home), "CODE_MOWER_FLEET_REPOS": ""}, home=home)
            self.assertEqual((t2.repos, t2.raw_host, t2.ssh_host, t2.host_label), ([], "mac-mini.local", "mac-mini.local", "mac-mini.local"))
            # Unset repos resolves to None (preserving cwd auto-detection); explicit [] or env repo list resolves explicitly.
            cfg_no_repos = home / "no-repos.json"
            cfg_no_repos.write_text(json.dumps({}), encoding="utf-8")
            self.assertIsNone(upgrade_fleet._resolve_fleet_target_config(fleet_config=cfg_no_repos, worker_host=None, skip_doctor=False, env={"HOME": str(home)}, home=home).repos)
            cfg_no_repos.write_text(json.dumps({"repos": []}), encoding="utf-8")
            self.assertEqual(upgrade_fleet._resolve_fleet_target_config(fleet_config=cfg_no_repos, worker_host=None, skip_doctor=False, env={"HOME": str(home)}, home=home).repos, [])
            self.assertEqual(upgrade_fleet._resolve_fleet_target_config(fleet_config=None, worker_host=None, skip_doctor=False, env={"HOME": str(home), "CODE_MOWER_FLEET_REPOS": "a/b"}, home=home).repos, ["a/b"])
            for bad_doc in ({"worker_host": "   "}, {"host": 123}, {"worker_host": "a.local", "host": "b.local"}, {"repos": ["not-a-repo"]}):
                cfg.write_text(json.dumps(bad_doc), encoding="utf-8")
                with self.assertRaises((ValueError, fleet_exec.RunnerError)):
                    upgrade_fleet._resolve_fleet_target_config(fleet_config=cfg, worker_host=None, skip_doctor=False, env={"HOME": str(home)}, home=home)

            # _run_installed_cli_doctor checks __version__ BEFORE running doctor_fleet, forwards validated fleet_repos, strips ambient overrides, preserves PYTHONUSERBASE, and skips workers cleanly when worker_host is None.
            sub_env = {**os.environ, "PYTHONPATH": "/stale/src", "PYTHONUSERBASE": "/custom/userbase", "CODE_MOWER_FLEET_REPOS": "other/repo", "CODE_MOWER_FLEET_RUNNERS_HOST": "other.local", worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}
            seen_envs: list[dict[str, str]] = []
            seen_payloads: list[dict[str, Any]] = []
            def _real_py_mismatch(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                seen_envs.append(dict(kw["env"]))
                seen_payloads.append(json.loads(kw["input"]))
                # Inject current repo src so the real subprocess script runs and exits early on version mismatch without touching network/doctor_fleet.
                return subprocess.run(argv, **{**kw, "env": {**kw["env"], "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}})
            with self.assertRaisesRegex(ValueError, f"ran code-mower {__version__} instead of target 99.9.9"):
                upgrade_fleet._run_installed_cli_doctor(cli_python=sys.executable, fleet_config=cfg, cloud_gate_url="", worker_host=t1.host_label, target_version="99.9.9", skip_smoke=True, doc_env=sub_env, home=home, runner=_real_py_mismatch, fleet_repos=t1.repos, timeout=60.0)
            self.assertEqual(("PYTHONPATH" in seen_envs[0], worker.WORKER_TOKEN_ENV_KEY in seen_envs[0], "CODE_MOWER_FLEET_REPOS" in seen_envs[0], "CODE_MOWER_FLEET_RUNNERS_HOST" in seen_envs[0], seen_envs[0].get("PYTHONUSERBASE"), seen_payloads[0]["fleet_repos"]), (False, False, False, False, "/custom/userbase", ["owner/repo"]))
            # doctor_fleet.run_fleet_doctor(skip_worker=True, worker_host=None) skips worker checks even when runners_host + worker_enabled are set in fleet.json.
            cfg_rw = home / "runner-worker.json"
            cfg_rw.write_text(json.dumps({"repos": [], "runners_host": "runner.local", "worker_enabled": True}), encoding="utf-8")
            skip_w_rep = doctor_fleet.run_fleet_doctor(fleet_repos=[], fleet_config=cfg_rw, cloud_gate_url="", worker_host=None, skip_worker=True, target_version="3.2.0", offline=False, skip_smoke=True, pypi_fetcher=lambda _t: "3.2.0", gh_api=lambda *_a, **_kw: ({}, 200, None), rules_check_fn=lambda: ({"status": "ok", "drifted_count": 0}, 0), runner_status_fn=lambda *_a: {"ok": True, "venv_version": "3.2.0", "runners": [], "issues": []}, worker_status_fn=lambda *_a: (_ for _ in ()).throw(AssertionError("must not probe runners_host when worker skipped")), env={"HOME": str(home)}, home=home)
            self.assertEqual({c.name: c.status for c in skip_w_rep.checks if c.name.startswith("fleet.worker_")}, {"fleet.worker_online": doctor_fleet.STATUS_SKIP, "fleet.worker_version": doctor_fleet.STATUS_SKIP})
            # Subprocess script only requires the parameter needed for the selected mode (worker_host without skip_worker succeeds when worker_host is set).
            stub_root = home / "stub_pkg"
            (stub_root / "code_mower").mkdir(parents=True)
            (stub_root / "code_mower" / "__init__.py").write_text('__version__ = "3.2.0"\n', encoding="utf-8")
            (stub_root / "code_mower" / "self_update.py").write_text("def _parse_version(v):\n    return tuple(int(x) for x in v.split('.'))\n", encoding="utf-8")
            (stub_root / "code_mower" / "doctor_fleet.py").write_text("class _R:\n    def as_dict(self): return {'status':'pass','summary':{'passed':1,'warnings':0,'failures':0},'checks':[]}\ndef run_fleet_doctor(*, fleet_repos=None, fleet_config=None, cloud_gate_url=None, target_version=None, skip_smoke=False, home=None, worker_host=None):\n    return _R()\n", encoding="utf-8")
            stub_rep = upgrade_fleet._run_installed_cli_doctor(cli_python=sys.executable, fleet_config=None, cloud_gate_url="", worker_host="local", target_version="3.2.0", skip_smoke=True, doc_env=os.environ, home=home, fleet_repos=[], runner=lambda argv, **kw: subprocess.run(argv, **{**kw, "env": {**kw["env"], "PYTHONPATH": str(stub_root)}}), timeout=60.0)
            self.assertEqual(stub_rep["summary"]["failures"], 0)
            with self.assertRaisesRegex(RuntimeError, "does not support isolated worker verification"):
                upgrade_fleet._run_installed_cli_doctor(cli_python=sys.executable, fleet_config=None, cloud_gate_url="", worker_host=None, target_version="3.2.0", skip_smoke=True, doc_env=os.environ, home=home, fleet_repos=[], runner=lambda argv, **kw: subprocess.run(argv, **{**kw, "env": {**kw["env"], "PYTHONPATH": str(stub_root)}}), timeout=60.0)
            ok_rep = upgrade_fleet._run_installed_cli_doctor(
                cli_python="/fake/py", fleet_config=None, cloud_gate_url="", worker_host="local", target_version="3.2.0", skip_smoke=True, doc_env={}, home=home, fleet_repos=[],
                runner=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps({**doctor_fleet.FleetReport("3.2.0", None, (), (), 5).as_dict(), "cli_version": "3.2.0"}), ""),
            )
            self.assertEqual(ok_rep["summary"]["failures"], 0)

            # _local_worker_active_error fails closed on active, inconclusive, or errored local worker status and allows confirmed inactive status.
            self.assertIn("loaded/running", upgrade_fleet._local_worker_active_error(ssh_host=None, worker_status_fn=lambda **_kw: {"loaded": True, "running": True}, runner=subprocess.run, safe_env={}, home=home) or "")
            for bad_st in ({"ok": False, "loaded": False, "running": False}, {"loaded": None, "running": False}, {"running": False}, {"loaded": False, "running": False, "launchctl_checked": False}, {"loaded": False, "running": False, "issues": ["launchctl print failed"]}):
                self.assertIn("unable to verify", upgrade_fleet._local_worker_active_error(ssh_host=None, worker_status_fn=lambda _s=bad_st, **_kw: _s, runner=subprocess.run, safe_env={}, home=home) or "")
            self.assertIn("unable to verify", upgrade_fleet._local_worker_active_error(ssh_host=None, worker_status_fn=lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom")), runner=subprocess.run, safe_env={}, home=home) or "")
            self.assertIsNone(upgrade_fleet._local_worker_active_error(ssh_host=None, worker_status_fn=lambda **_kw: {"ok": True, "loaded": False, "running": False, "issues": []}, runner=subprocess.run, safe_env={}, home=home))

            # render_fleet_upgrade_text strips terminal escape sequences and explicitly surfaces drain_retained / drain_uncertain / resume_error.
            txt = upgrade_fleet.render_fleet_upgrade_text({
                "mode": "apply", "status": "error", "target_version": "3.2.0", "worker_host": "mac-mini.local",
                "steps": [{"step": "worker", "status": "error", "error": "boom\x1b[31m\nraw", "drain_retained": True, "drain_uncertain": True, "resume_error": "500\x1b[0m failed", "remediation": "resume\nnow"}],
            })
            self.assertEqual(("\x1b" in txt, "worker drain retained" in txt, "worker drain state uncertain" in txt, "resume_error: 500 failed" in txt, "remediation: resume now" in txt), (False, True, True, True, True))

    def test_orchestrator_flow_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "worker_host": "mac-mini.local"}), encoding="utf-8")
            bound_env = {"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: GATE_URL, worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}
            no_local_worker = lambda argv, **_kw: subprocess.CompletedProcess(argv, 113, "", "Could not find service")  # noqa: E731

            dr_rem = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, fetch_version=lambda: "3.2.0", self_update_fn=lambda **_kw: {"ok": True, "status": "dry_run"}, run=no_local_worker, env={"HOME": str(home)}, home=home)
            self.assertEqual([s["step"] for s in dr_rem["steps"]], ["cloud_gate", "local_cli", "worker", "doctor"])
            # In-process local worker upgrades fail closed (both explicit "local" and unset worker_host without --skip-worker).
            cfg_no_host = home / "no-host.json"
            cfg_no_host.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "in-process local worker upgrades are unsupported"):
                upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, worker_host="local", fetch_version=lambda: "3.2.0", env={"HOME": str(home)}, home=home)
            with self.assertRaisesRegex(ValueError, "in-process local worker upgrades are unsupported"):
                upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg_no_host, fetch_version=lambda: "3.2.0", env={"HOME": str(home)}, home=home)
            with self.assertRaisesRegex(ValueError, "does not match requested version 9.9.9"):
                upgrade_fleet.run_fleet_upgrade(apply=False, version="9.9.9", fleet_config=cfg, fetch_version=lambda: "3.2.0", env={"HOME": str(home)}, home=home)
            # Dry-run with self_update_fn=None probes on-disk CLI without locking venv and returns up_to_date without calling run_self_update.
            with mock.patch.object(self_update, "_cli_venv_root", return_value=home / "venv"), mock.patch.object(fleet_exec, "_venv_upgrade_lock", side_effect=AssertionError("dry-run must not lock venv")), mock.patch.object(self_update, "_verify_installed_version", return_value="3.2.0"), mock.patch.object(upgrade_fleet, "_verify_path_cli_version", return_value="/usr/local/bin/code-mower"), mock.patch.object(self_update, "run_self_update", side_effect=AssertionError("must not call run_self_update when dry-run sees on-disk up_to_date")):
                dr_noop = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, fetch_version=lambda: "3.2.0", run=no_local_worker, env={"HOME": str(home)}, home=home)
            self.assertEqual(next(s for s in dr_noop["steps"] if s["step"] == "local_cli")["status"], "up_to_date")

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

            w_st = lambda **_kw: {"ok": True, "healthy": True, "running": True, "version": "3.1.0", "worker_id": "mac-1", "daemon_python": sys.executable, "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "worker_status": {"ok": True, "worker_online": True}}}  # noqa: E731
            w_upd = lambda **kw: (order.append(f"worker_update:{kw['host'] or 'local'}"), {"ok": True, "status": "updated", "host": kw["host"] or "local", "before_version": "3.1.0", "after_version": "3.2.0", "restart": {"ok": True, "restarted": True}, "service": {"ok": True, "healthy": True, "running": True, "version": "3.2.0", "worker_id": "mac-1", "control_plane_url": GATE_URL, "control_plane_auth_ready": True}})[1]  # noqa: E731
            ok_simple = lambda v, **_kw: {"ok": True, "version": v}  # noqa: E731
            common_kw: dict[str, Any] = {
                "apply": True, "version": "3.2.0", "fleet_config": cfg, "fetch_version": lambda: "3.2.0", "wait_for_simple_index_fn": ok_simple, "env": bound_env, "home": home, "run": no_local_worker,
                "http_get": lambda *_a: (order.append("cloud_gate"), (200, _readyz("3.2.0"), None))[1],
                "worker_status_fn": w_st, "worker_update_fn": w_upd,
                "drain_fn": lambda *_a, **kw: (order.append("drain"), seen_reason.__setitem__(0, kw["reason"]), {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": kw["reason"], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID, "drain_token": DRAIN_TOKEN})[2],
                "resume_fn": lambda *_a, **_kw: (order.append("resume"), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
                "doctor_fn": lambda **kw: (order.append(f"doctor:{kw['worker_host']}"), doctor_fleet.FleetReport("3.2.0", None, (), (), 5))[1],
                "sleep": lambda s: now.__setitem__(0, now[0] + s), "monotonic": lambda: now[0],
            }
            rep_rem = upgrade_fleet.run_fleet_upgrade(**common_kw, self_update_fn=lambda **kw: {"ok": True, "status": "dry_run"} if kw.get("dry_run") else (order.append("local_cli"), {"ok": True, "status": "updated", "new_version": kw["version"]})[1], status_fn=_mk_status("worker_update:mac-mini.local"))
            self.assertEqual((rep_rem["ok"], rep_rem["status"], order), (True, "upgraded", ["cloud_gate", "local_cli", "drain", "worker_update:mac-mini.local", "resume", "doctor:mac-mini.local", "cloud_gate"]))
            rendered = json.dumps(rep_rem) + upgrade_fleet.render_fleet_upgrade_text(rep_rem)
            self.assertTrue(SECRET_TOKEN not in rendered and DRAIN_TOKEN not in rendered)
            # Final fleet verification rechecks Cloud Gate /readyz version and fails closed if Cloud Gate rolled back mid-upgrade (#1541).
            cg_calls, cg_now = [0], [0.0]
            cg_drift = upgrade_fleet.run_fleet_upgrade(
                **{
                    **common_kw, "skip_local": True, "skip_worker": True, "cloud_gate_timeout": 5.0,
                    "http_get": lambda *_a: (cg_calls.__setitem__(0, cg_calls[0] + 1), (200, _readyz("3.2.0" if cg_calls[0] == 1 else "3.1.0"), None))[1],
                    "sleep": lambda s: cg_now.__setitem__(0, cg_now[0] + s), "monotonic": lambda: cg_now[0],
                },
            )
            doc_step = next(s for s in cg_drift["steps"] if s["step"] == "doctor")
            self.assertEqual((cg_drift["ok"], cg_drift["status"], doc_step["ok"], doc_step["status"], doc_step["failures"], doc_step["failed_checks"][0]["name"], "v3.1.0" in doc_step["error"]), (False, "error", False, "fail", 1, "fleet.cloud_gate.version", True))
            # Already-current healthy online remote worker skips drain/update/resume and reports up_to_date; re-verifies after local CLI install if worker drifted.
            cur_w_rep = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "skip_local": True, "worker_status_fn": lambda **_kw: {**w_st(), "version": "3.2.0"}, "status_fn": lambda *_a, **_kw: _wsnap([_wrow("mac-1", "3.2.0", 200.0)]), "drain_fn": lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not drain already-current worker")), "worker_update_fn": lambda **_kw: (_ for _ in ()).throw(AssertionError("must not update already-current worker")), "resume_fn": lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not resume already-current worker"))})
            self.assertEqual((cur_w_rep["ok"], cur_w_rep["status"], next(s for s in cur_w_rep["steps"] if s["step"] == "worker")["status"]), (True, "up_to_date", "up_to_date"))
            drift_calls = [0]
            drift_w_rep = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "skip_cloud_gate": True, "skip_doctor": True, "self_update_fn": lambda **kw: {"ok": True, "status": "dry_run"} if kw.get("dry_run") else {"ok": True, "status": "updated", "new_version": "3.2.0"}, "worker_status_fn": lambda **_kw: (drift_calls.__setitem__(0, drift_calls[0] + 1), {**w_st(), "version": "3.2.0" if drift_calls[0] == 1 else "3.1.0"})[1], "status_fn": lambda *_a, **_kw: _wsnap([_wrow("mac-1", "3.2.0" if drift_calls[0] == 1 else "3.1.0", 200.0)]), "drain_fn": lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError("recheck triggered drain"))})
            self.assertEqual((drift_w_rep["ok"], drift_calls[0] >= 2, "recheck triggered drain" in next(s for s in drift_w_rep["steps"] if s["step"] == "worker")["error"]), (False, True, True))
            # Implicit upgrade probes live on-disk CLI BEFORE draining or running pip: refuses downgrade when disk > target, revalidates PyPI before local worker check, and passes current_version=disk.
            w_called, seen_su, cli_ord = [], [], []
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="100.0.0"), mock.patch.object(upgrade_fleet, "_verify_path_cli_version", return_value="/usr/local/bin/code-mower"), mock.patch.object(self_update, "run_self_update", side_effect=AssertionError("must block implicit downgrade before run_self_update")):
                block_dg = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "version": None, "fetch_version": lambda: "99.0.0", "http_get": lambda *_a: (200, _readyz("99.0.0"), None), "drain_fn": lambda *_a, **_kw: w_called.append(True)}, status_fn=_mk_status("worker_update:mac-mini.local"))
            self.assertEqual((block_dg["ok"], w_called, "ahead of target 99.0.0" in next(s for s in block_dg["steps"] if s["step"] == "local_cli")["error"]), (False, [], True))
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(upgrade_fleet, "_verify_path_cli_version", return_value="/usr/local/bin/code-mower"), mock.patch.object(self_update, "run_self_update", side_effect=lambda **kw: (cli_ord.append("install"), seen_su.append((kw["version"], kw.get("current_version"), worker.WORKER_TOKEN_ENV_KEY in kw["env"], callable(kw.get("pre_install_check")))), {"ok": True, "status": "updated", "new_version": "99.0.0"})[2]):
                stale_rep = upgrade_fleet.run_fleet_upgrade(apply=True, fleet_config=cfg, worker_host="local", skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: (cli_ord.append("fetch"), "99.0.0")[1], wait_for_simple_index_fn=ok_simple, worker_status_fn=lambda **_kw: (cli_ord.append("worker_check"), {"ok": True, "loaded": False, "running": False, "issues": []})[1], run=no_local_worker, env=bound_env, home=home)
            self.assertEqual((stale_rep["ok"], seen_su, cli_ord), (True, [(None, "3.1.0", False, True)], ["fetch", "fetch", "worker_check", "install"]))
            # Real run_self_update invokes pre_install_check inside _venv_upgrade_lock before running installer, aborting if local worker started while waiting for lock.
            lock_ev, w_hits = [], [0]
            @contextlib.contextmanager
            def _track_lock(_vp: Path, **_kw: Any) -> Any:
                lock_ev.append("lock_enter")
                try:
                    yield
                finally:
                    lock_ev.append("lock_exit")
            pip_info = self_update.InstallInfo(method="pip", executable=sys.executable, reason="venv")
            with mock.patch.object(self_update, "detect_installation", return_value=pip_info), mock.patch.object(self_update, "_cli_venv_root", return_value=home / "venv"), mock.patch.object(fleet_exec, "_venv_upgrade_lock", side_effect=_track_lock), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(upgrade_fleet, "_verify_path_cli_version", return_value="/usr/local/bin/code-mower"):
                lk_rep = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, worker_host="local", skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", wait_for_simple_index_fn=ok_simple, worker_status_fn=lambda **_kw: (w_hits.__setitem__(0, w_hits[0] + 1), lock_ev.append(f"worker_check:{w_hits[0]}"), {"ok": True, "loaded": w_hits[0] >= 2, "running": w_hits[0] >= 2, "issues": []})[2], run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not invoke installer when worker active under lock")), env=bound_env, home=home)
            self.assertEqual((lk_rep["ok"], "loaded/running" in next(s for s in lk_rep["steps"] if s["step"] == "local_cli")["error"], lock_ev), (False, True, ["lock_enter", "lock_exit", "worker_check:1", "lock_enter", "worker_check:2", "lock_exit"]))
            # Revalidates live PyPI availability right before installing CLI and after worker drain (resuming worker cleanly if yanked mid-drain).
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(upgrade_fleet, "_verify_path_cli_version", return_value="/usr/local/bin/code-mower"), mock.patch.object(self_update, "fetch_pypi_version", side_effect=["3.2.0", self_update.SelfUpdateError("version 3.2.0 has no downloadable non-yanked files on PyPI")]), mock.patch.object(self_update, "run_self_update", side_effect=AssertionError("must not install yanked release")):
                yanked_rep = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, run=no_local_worker, env=bound_env, home=home)
            self.assertEqual((yanked_rep["ok"], "non-yanked" in next(s for s in yanked_rep["steps"] if s["step"] == "local_cli")["error"]), (False, True))
            order.clear()
            polls[0], now[0] = 0, 0.0
            with mock.patch.object(self_update, "fetch_pypi_version", side_effect=["3.2.0", "3.2.0", self_update.SelfUpdateError("version 3.2.0 has no downloadable non-yanked files on PyPI")]), mock.patch.object(self_update, "wait_for_pypi_simple_index", side_effect=lambda v, **_kw: (order.append(f"simple_index:{v}"), {"ok": True, "version": v, "attempts": 1, "files": [f"code_mower-{v}-py3-none-any.whl"], "format": "json"})[1]):
                w_yank = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "fetch_version": None, "wait_for_simple_index_fn": None, "skip_cloud_gate": True, "skip_local": True, "skip_doctor": True, "worker_update_fn": lambda **_kw: (_ for _ in ()).throw(AssertionError("must not update worker with yanked release"))}, status_fn=_mk_status("worker_update:mac-mini.local"))
            self.assertEqual((w_yank["ok"], order, "non-yanked" in next(s for s in w_yank["steps"] if s["step"] == "worker")["error"]), (False, ["simple_index:3.2.0", "drain", "resume"], True))

            # Active local worker under --skip-worker allows up_to_date no-op, but blocks actual mutation in BOTH dry-run and apply.
            active_ok = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, worker_host="local", skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", wait_for_simple_index_fn=ok_simple, worker_status_fn=lambda **_kw: {"loaded": True, "running": True}, self_update_fn=lambda **kw: {"ok": True, "status": "up_to_date", "new_version": "3.2.0"} if kw.get("dry_run") else (_ for _ in ()).throw(AssertionError("must not mutate")), env=bound_env, home=home)
            self.assertEqual((active_ok["ok"], active_ok["status"]), (True, "up_to_date"))
            for is_apply in (False, True):
                active_rep = upgrade_fleet.run_fleet_upgrade(apply=is_apply, version="3.2.0", fleet_config=cfg, worker_host="local", skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", wait_for_simple_index_fn=ok_simple, worker_status_fn=lambda **_kw: {"loaded": True, "running": True}, self_update_fn=lambda **kw: {"ok": True, "status": "dry_run"} if kw.get("dry_run") else (_ for _ in ()).throw(AssertionError("must not mutate")), env=bound_env, home=home)
                self.assertEqual((active_rep["ok"], "loaded/running" in next(s for s in active_rep["steps"] if s["step"] == "local_cli")["error"]), (False, True))
            fail_chk = doctor_fleet.DoctorCheck("fleet.worker_version", doctor_fleet.STATUS_FAIL, f"stale\x1b[31m\n{SECRET_TOKEN}", remediation="re-run")
            seen_doc: list[tuple[str | None, str | None, bool]] = []
            doc_rep = upgrade_fleet.run_fleet_upgrade(apply=True, fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, fetch_version=lambda: "99.0.0", wait_for_simple_index_fn=ok_simple, self_update_fn=lambda **_kw: {"ok": True, "status": "updated", "new_version": "99.0.0"}, doctor_fn=lambda **kw: (seen_doc.append((kw["cloud_gate_url"], kw["worker_host"], kw["skip_worker"])), doctor_fleet.FleetReport("99.0.0", None, (), (fail_chk,), 5))[1], run=no_local_worker, env=bound_env, home=home)
            self.assertEqual((doc_rep["ok"], seen_doc, SECRET_TOKEN in json.dumps(doc_rep), "\x1b" in next(s for s in doc_rep["steps"] if s["step"] == "doctor")["failed_checks"][0]["message"]), (False, [("", None, True)], False, False))
            # Failed or None local preview aborts apply without mutating; doctor target_version mismatch fails closed.
            for bad_prev, exp_err in (({"ok": False, "error": "editable install"}, "editable install"), (None, "returned no result")):
                prev_fail = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", self_update_fn=lambda _p=bad_prev, **kw: _p if kw.get("dry_run") else (_ for _ in ()).throw(AssertionError("must not apply after failed preview")), run=no_local_worker, env={"HOME": str(home)}, home=home)
                self.assertEqual((prev_fail["ok"], exp_err in next(s for s in prev_fail["steps"] if s["step"] == "local_cli")["error"]), (False, True))
            doc_mm = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_local=True, doctor_fn=lambda **_kw: doctor_fleet.FleetReport("3.1.0", None, (), (), 5), env={"HOME": str(home)}, home=home)
            self.assertEqual((doc_mm["ok"], "verified target 3.1.0" in next(s for s in doc_mm["steps"] if s["step"] == "doctor")["error"]), (False, True))
            doc_bad_st = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_local=True, doctor_fn=lambda **_kw: type("_R", (), {"as_dict": lambda _s: {"status": "error", "target_version": "3.2.0", "summary": {"passed": 1, "warnings": 0, "failures": 0}, "checks": []}})(), env={"HOME": str(home)}, home=home)
            self.assertEqual((doc_bad_st["ok"], "reported status error" in next(s for s in doc_bad_st["steps"] if s["step"] == "doctor")["error"]), (False, True))
            # All-skipped avoids PyPI lookup and reports 'skipped'; verification-only reports 'verified'; up-to-date mutations report 'up_to_date'.
            self.assertEqual(upgrade_fleet.run_fleet_upgrade(apply=True, fleet_config=cfg, skip_local=True, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: (_ for _ in ()).throw(AssertionError("must not query PyPI when all steps skipped")), env={"HOME": str(home)}, home=home)["status"], "skipped")
            self.assertEqual(upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_local=True, skip_worker=True, skip_doctor=True, http_get=lambda *_a: (200, _readyz("3.2.0"), None), env={"HOME": str(home)}, home=home)["status"], "verified")
            self.assertEqual(upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", self_update_fn=lambda **_kw: {"ok": True, "status": "up_to_date", "new_version": "3.2.0"}, run=no_local_worker, env={"HOME": str(home)}, home=home)["status"], "up_to_date")

    def test_upgrade_cli_fleet_flag_conflicts(self) -> None:
        with contextlib.redirect_stdout(buf := io.StringIO()):
            rc = upgrade.main(["--worker-host", "mac-mini.local", "--json"])
        self.assertEqual((rc, "require --fleet" in buf.getvalue()), (2, True))
        for removed in (["--fleet", "--repo", ".", "--json"], ["--fleet", "--pin-only", "--json"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                upgrade.main(removed)
            self.assertEqual(raised.exception.code, 2)
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"HOME": td}, clear=True), contextlib.redirect_stdout(buf := io.StringIO()):
            rc = upgrade.main(["--fleet", "--dry-run", "--version", "3.2.0", "--skip-local", "--skip-cloud-gate", "--skip-worker", "--skip-doctor", "--json"])
        self.assertEqual((rc, json.loads(buf.getvalue())["status"]), (0, "planned"))

    def test_fleet_upgrade_waits_for_pypi_simple_index_before_install_and_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "worker_host": "mac-mini.local"}), encoding="utf-8")
            bound_env = {"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: GATE_URL, worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}
            no_local_worker = lambda argv, **_kw: subprocess.CompletedProcess(argv, 113, "", "Could not find service")  # noqa: E731
            w_st = lambda **_kw: {"ok": True, "healthy": True, "running": True, "version": "3.1.0", "worker_id": "mac-1", "daemon_python": sys.executable, "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "worker_status": {"ok": True, "worker_online": True}}}  # noqa: E731

            # 1. Dry-run never calls wait_for_pypi_simple_index.
            with mock.patch.object(self_update, "fetch_pypi_version", return_value="3.2.0"), mock.patch.object(self_update, "wait_for_pypi_simple_index", side_effect=AssertionError("dry-run must not wait for simple index")):
                dr = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, self_update_fn=lambda **_kw: {"ok": True, "status": "dry_run"}, run=no_local_worker, env=bound_env, home=home)
            self.assertEqual((dr["ok"], dr["status"]), (True, "planned"))

            # 2. Apply with live PyPI path waits once before local CLI install and before worker drain/update (no double-wait inside run_self_update).
            events: list[str] = []
            seen_reason, polls, now = [""], [0], [0.0]

            def _status(*_a: Any, **_kw: Any) -> dict[str, Any]:
                polls[0] += 1
                d_mk = [{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
                if "drain" not in events:
                    return _wsnap([_wrow("mac-1", "3.1.0", 95.0)])
                if "worker_update" not in events:
                    return _wsnap([_wrow("mac-1", "3.1.0", 98.0 + polls[0] * 2.0, draining=True)], draining=d_mk, g=True)
                if "resume" not in events:
                    return _wsnap([_wrow("mac-1", "3.2.0", 120.0 + polls[0] * 2.0, draining=True)], draining=d_mk, g=True)
                return _wsnap([_wrow("mac-1", "3.2.0", 160.0 + polls[0] * 5.0)])

            pip_info = self_update.InstallInfo(method="pip", executable=sys.executable, reason="venv")
            seen_verify_simple: list[bool | None] = []
            with mock.patch.object(self_update, "fetch_pypi_version", return_value="3.2.0"), mock.patch.object(self_update, "wait_for_pypi_simple_index", side_effect=lambda v, **kw: (events.append(f"simple:{v}:{kw.get('refresh')}"), {"ok": True, "version": v, "attempts": 1, "files": [f"code_mower-{v}-py3-none-any.whl"], "format": "json"})[1]), mock.patch.object(self_update, "detect_installation", return_value=pip_info), mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(upgrade_fleet, "_verify_path_cli_version", return_value="/usr/local/bin/code-mower"), mock.patch.object(self_update, "run_self_update", side_effect=lambda **kw: (seen_verify_simple.append(kw.get("verify_simple_index")), events.append("local_install"), {"ok": True, "status": "updated", "new_version": "3.2.0"})[2]):
                rep = upgrade_fleet.run_fleet_upgrade(
                    apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_doctor=True,
                    worker_status_fn=w_st, status_fn=_status,
                    drain_fn=lambda *_a, **kw: (events.append("drain"), seen_reason.__setitem__(0, kw["reason"]), {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": kw["reason"], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID, "drain_token": DRAIN_TOKEN})[2],
                    worker_update_fn=lambda **kw: (events.append("worker_update"), {"ok": True, "status": "updated", "host": kw["host"], "before_version": "3.1.0", "after_version": "3.2.0", "restart": {"ok": True, "restarted": True}, "service": {"ok": True, "healthy": True, "running": True, "version": "3.2.0", "worker_id": "mac-1", "control_plane_url": GATE_URL, "control_plane_auth_ready": True}})[1],
                    resume_fn=lambda *_a, **_kw: (events.append("resume"), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
                    run=no_local_worker, env=bound_env, home=home, sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0],
                )
            self.assertEqual((rep["ok"], seen_verify_simple, events), (True, [False], ["simple:3.2.0:True", "local_install", "drain", "worker_update", "resume"]))

            # 3. Propagation timeout or ok=False callback aborts cleanly before installing local CLI or draining remote worker.
            for bad_wait, exp_msg in (
                (lambda *_a, **_kw: (_ for _ in ()).throw(self_update.SelfUpdateError("PyPI simple index did not propagate code-mower==3.2.0")), "did not propagate"),
                (lambda *_a, **_kw: {"ok": False, "error": "simple index lag"}, "simple index lag"),
            ):
                fail_rep = upgrade_fleet.run_fleet_upgrade(
                    apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_local=True, skip_doctor=True,
                    fetch_version=lambda: "3.2.0", worker_status_fn=w_st, status_fn=lambda *_a, **_kw: _wsnap([_wrow("mac-1", "3.1.0", 95.0)]),
                    wait_for_simple_index_fn=bad_wait,
                    drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not drain before simple-index propagation")),
                    run=no_local_worker, env=bound_env, home=home,
                )
                self.assertEqual((fail_rep["ok"], exp_msg in next(s for s in fail_rep["steps"] if s["step"] == "worker")["error"]), (False, True))
            loc_fail = upgrade_fleet.run_fleet_upgrade(
                apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True,
                fetch_version=lambda: "3.2.0", wait_for_simple_index_fn=lambda *_a, **_kw: {"ok": False, "error": "local simple lag"},
                self_update_fn=lambda **kw: {"ok": True, "status": "dry_run"} if kw.get("dry_run") else (_ for _ in ()).throw(AssertionError("must not install locally")),
                run=no_local_worker, env=bound_env, home=home,
            )
            self.assertEqual((loc_fail["ok"], "local simple lag" in next(s for s in loc_fail["steps"] if s["step"] == "local_cli")["error"]), (False, True))

    def test_fleet_upgrade_skip_cloud_gate_livez_and_worker_id_bonjour_shift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "worker_host": "mac-mini.local"}), encoding="utf-8")
            bound_env = {"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: GATE_URL, worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}
            no_local_worker = lambda argv, **_kw: subprocess.CompletedProcess(argv, 113, "", "Could not find service")  # noqa: E731
            seen_reason, polls, now, updated, last_old_seen = [""], [0], [0.0], [False], [95.0]
            lz_ok = json.dumps({"schema": "code_mower.githubAppHealth.v1", "status": "ok"}).encode()

            # 1. preflight_worker_host passes --skip-readyz ONLY when skip_readyz=True and fails closed if remote skipped /readyz unexpectedly.
            seen_skip_flags: list[bool] = []
            def fake_status_skip(**kw: Any) -> dict[str, Any]:
                seen_skip_flags.append(bool(kw.get("skip_readyz")))
                ws_bytes = json.dumps({"schema": "code_mower.workerStatus.v1", "workers": [{"worker_id": "MacStudio.local-48219", "host": "MacStudio.local", "version": "3.3.0", "lanes": ["codex", "claude"], "last_seen_at": last_old_seen[0], "active_jobs": 0, "stale": False, "status": "online"}], "queue": {}, "policy_count": 1}).encode()
                cp = worker_service.verify_control_plane_pairing(
                    GATE_URL, token=SECRET_TOKEN, check_auth=True, worker_id="Mac-48219", inferred_pid=48219, local_host="Mac",
                    local_hosts=["Mac", "MacStudio"], expected_lanes=["codex", "claude"],
                    skip_readyz=bool(kw.get("skip_readyz")),
                    http_get=lambda u, _h, _t: (503, b'{"status":"degraded"}', None) if u.endswith("/readyz") else ((200, lz_ok, None) if u.endswith("/livez") else (200, ws_bytes, None)),
                )
                reg_wid = cp["worker_status"].get("registered_worker_id") if isinstance(cp.get("worker_status"), dict) else None
                return {"ok": cp["ok"], "healthy": True, "running": True, "version": "3.3.0", "worker_id": reg_wid or "Mac-48219", **({"registered_worker_id": reg_wid} if reg_wid else {}), "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": cp["ok"], "control_plane": cp}

            with mock.patch.object(worker_service, "run_worker_service_status", side_effect=fake_status_skip):
                ok_wid, ok_err = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.4.0", skip_readyz=True, status_fn=lambda *_a, **_kw: _wsnap([_wrow("MacStudio.local-48219", "3.3.0", 95.0)]), env=bound_env, home=home)
                fail_wid, fail_err = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.4.0", skip_readyz=False, status_fn=lambda *_a, **_kw: _wsnap([_wrow("MacStudio.local-48219", "3.3.0", 95.0)]), env=bound_env, home=home)
            self.assertEqual((ok_wid, ok_err, fail_wid, fail_err is not None, seen_skip_flags), ("MacStudio.local-48219", None, None, True, [True, False]))
            _, unauth_skip_err = worker_upgrade.preflight_worker_host(
                ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.4.0", skip_readyz=False,
                worker_status_fn=lambda **_kw: {"ok": True, "healthy": True, "running": True, "version": "3.3.0", "worker_id": "MacStudio.local-48219", "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "readyz": {"ok": None, "status": "skipped"}, "livez": {"ok": True, "status": "ok"}, "worker_status": {"ok": True, "worker_online": True, "registered_worker_id": "MacStudio.local-48219"}}},
                status_fn=lambda *_a, **_kw: _wsnap([_wrow("MacStudio.local-48219", "3.3.0", 95.0)]), env=bound_env, home=home,
            )
            _, bad_rz_err = worker_upgrade.preflight_worker_host(
                ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.4.0", skip_readyz=False,
                worker_status_fn=lambda **_kw: {"ok": True, "healthy": True, "running": True, "version": "3.3.0", "worker_id": "MacStudio.local-48219", "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "readyz": {"ok": False, "status": "unhealthy"}, "worker_status": {"ok": True, "worker_online": True}}},
                status_fn=lambda *_a, **_kw: _wsnap([_wrow("MacStudio.local-48219", "3.3.0", 95.0)]), env=bound_env, home=home,
            )
            _, pin_ovr_err = worker_upgrade.preflight_worker_host(
                ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.4.0", skip_readyz=True,
                worker_status_fn=lambda **_kw: {"ok": True, "healthy": True, "running": True, "version": "3.3.0", "worker_id": "pinned-1", "worker_id_pinned": True, "registered_worker_id": "other-2", "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "readyz": {"ok": None, "status": "skipped"}, "livez": {"ok": True, "status": "ok"}, "worker_status": {"ok": True, "worker_online": True, "registered_worker_id": "other-2"}}},
                status_fn=lambda *_a, **_kw: _wsnap([_wrow("other-2", "3.3.0", 95.0)]), env=bound_env, home=home,
            )
            self.assertEqual(("skipped /readyz" in str(unauth_skip_err), "/readyz health check failed" in str(bad_rz_err), "disagrees with worker_id" in str(pin_ovr_err)), (True, True, True))
            # Legacy remote worker CLI rejecting --skip-readyz retries with strict skip_readyz=False: passes if healthy, reports /readyz error if /readyz failed, and preserves HTTP 401 auth errors without misdiagnosis.
            leg_calls: list[bool] = []
            def _leg_status_ok(**kw: Any) -> dict[str, Any]:
                leg_calls.append(bool(kw.get("skip_readyz")))
                if kw.get("skip_readyz"):
                    raise worker_service.WorkerServiceError("SSH command failed: code-mower worker service status: error: unrecognized arguments: --skip-readyz")
                return {"ok": True, "healthy": True, "running": True, "version": "3.3.0", "worker_id": "MacStudio.local-48219", "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "readyz": {"ok": True, "status": "ok"}, "worker_status": {"ok": True, "status": "ok", "worker_online": True}}}
            with mock.patch.object(worker_service, "run_worker_service_status", side_effect=_leg_status_ok):
                leg_ok_wid, leg_ok_err = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.4.0", skip_readyz=True, status_fn=lambda *_a, **_kw: _wsnap([_wrow("MacStudio.local-48219", "3.3.0", 95.0)]), env=bound_env, home=home)
            with mock.patch.object(worker_service, "run_worker_service_status", side_effect=lambda **kw: (_ for _ in ()).throw(worker_service.WorkerServiceError("SSH command failed: unrecognized arguments: --skip-readyz")) if kw.get("skip_readyz") else {"ok": False, "healthy": True, "running": True, "control_plane_checked": True, "control_plane_ok": False, "control_plane": {"ok": False, "readyz": {"ok": False, "detail": "/readyz unhealthy (HTTP 503)"}, "worker_status": {"ok": False, "status": "skipped"}}, "control_plane_error": "/readyz unhealthy (HTTP 503)"}):
                leg_wid, leg_err = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.4.0", skip_readyz=True, status_fn=lambda *_a, **_kw: self.fail("must not bypass remote credential verification"), env=bound_env, home=home)
            with mock.patch.object(worker_service, "run_worker_service_status", side_effect=lambda **kw: (_ for _ in ()).throw(worker_service.WorkerServiceError("SSH command failed: unrecognized arguments: --skip-readyz")) if kw.get("skip_readyz") else {"ok": False, "healthy": True, "running": True, "control_plane_checked": True, "control_plane_ok": False, "control_plane": {"ok": False, "readyz": {"ok": True, "status": "ok"}, "worker_status": {"ok": False, "status": "auth_mismatch"}}, "control_plane_error": "rejected worker token (HTTP 401)"}):
                leg_auth_wid, leg_auth_err = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.4.0", skip_readyz=True, status_fn=lambda *_a, **_kw: self.fail("must not bypass remote credential verification"), env=bound_env, home=home)
            self.assertEqual((leg_ok_wid, leg_ok_err, leg_calls, leg_wid, "does not support --skip-readyz" in str(leg_err), "drain and upgrade" in str(leg_err), leg_auth_wid, "HTTP 401" in str(leg_auth_err), "does not support --skip-readyz" in str(leg_auth_err)), ("MacStudio.local-48219", None, [True, False], None, True, True, None, True, False))
            # Post-restart reconciliation: ignores unrelated host with same PID (fail closed), and reconciles past stale exact ID.
            d_mk_t = [{"worker_id": "*", "reason": "up", "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
            d_resp_t = {"worker_id": "*", "reason": "up", "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}
            t_clk, t_p = [0.0], [0]
            _, _, unrel_err, _, _ = worker_upgrade._wait_draining_worker_ready(
                lambda *_a, **_kw: _wsnap([{**_wrow("host-a.local-48219", "3.3.0", 100.0, draining=True), "stale": True, "status": "stale"}, {**_wrow("host-b-51234", "3.4.0", 120.0 + t_clk[0], draining=True), "host": "host-b"}], draining=d_mk_t, g=True),
                GATE_URL, SECRET_TOKEN, wid="*", old_wid="host-a.local-48219", new_wid="host-a-51234", target_version="3.4.0", drain_resp=d_resp_t, pre_upgrade_seen={"host-a.local-48219": 100.0}, pre_upgrade_online={"host-a.local-48219"}, inferred_new_pid=51234, allow_insecure_localhost=False, deadline=5.0, sleep=lambda s: t_clk.__setitem__(0, t_clk[0] + s), monotonic=lambda: t_clk[0],
            )
            stale_resolved: list[str] = []
            t_clk[0] = 0.0
            stale_heartbeats = (121.0, 124.0, 128.0)
            s_seen, _, stale_rec_err, _, _ = worker_upgrade._wait_draining_worker_ready(
                lambda *_a, **_kw: (t_p.__setitem__(0, t_p[0] + 1), _wsnap([{**_wrow("Mac-48219", "3.3.0", 100.0, draining=True), "stale": True, "status": "stale"}, {**_wrow("Mac-51234", "3.2.0", 125.0, draining=True), "stale": True, "status": "stale"}, {**_wrow("MacStudio-51234", "3.4.0", stale_heartbeats[min(t_p[0] - 1, len(stale_heartbeats) - 1)], draining=True), "host": "MacStudio.local", "lanes": ["codex", "claude"]}], draining=d_mk_t, g=True))[1],
                GATE_URL, SECRET_TOKEN, wid="*", old_wid="Mac-48219", new_wid="Mac-51234", target_version="3.4.0", drain_resp=d_resp_t, pre_upgrade_seen={"Mac-48219": 100.0}, pre_upgrade_online={"Mac-48219"}, inferred_new_pid=51234, host_aliases=["Mac", "MacStudio"], expected_lanes=["codex", "claude"], on_resolved_wid=stale_resolved.append, allow_insecure_localhost=False, deadline=20.0, sleep=lambda s: t_clk.__setitem__(0, t_clk[0] + s), monotonic=lambda: t_clk[0],
            )
            t_clk[0] = 0.0
            _, _, lane_mm_err, _, _ = worker_upgrade._wait_draining_worker_ready(
                lambda *_a, **_kw: _wsnap([{**_wrow("Mac-48219", "3.3.0", 100.0, draining=True), "stale": True, "status": "stale"}, {**_wrow("MacStudio-51234", "3.4.0", 130.0 + t_clk[0], draining=True), "host": "MacStudio.local", "lanes": ["codex"]}], draining=d_mk_t, g=True),
                GATE_URL, SECRET_TOKEN, wid="*", old_wid="Mac-48219", new_wid="Mac-51234", target_version="3.4.0", drain_resp=d_resp_t, pre_upgrade_seen={"Mac-48219": 100.0}, pre_upgrade_online={"Mac-48219"}, inferred_new_pid=51234, host_aliases=["Mac", "MacStudio"], expected_lanes=["codex", "claude"], allow_insecure_localhost=False, deadline=5.0, sleep=lambda s: t_clk.__setitem__(0, t_clk[0] + s), monotonic=lambda: t_clk[0],
            )
            t_clk[0] = 0.0
            _, _, exact_dom_err, _, _ = worker_upgrade._wait_draining_worker_ready(
                lambda *_a, **_kw: _wsnap([{**_wrow("mac.home-48219", "3.3.0", 100.0, draining=True), "stale": True, "status": "stale"}, {**_wrow("mac-51234", "3.4.0", 130.0 + t_clk[0], draining=True), "host": "mac.corp", "lanes": ["codex", "claude"]}], draining=d_mk_t, g=True),
                GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac.home-48219", new_wid="mac-51234", target_version="3.4.0", drain_resp=d_resp_t, pre_upgrade_seen={"mac.home-48219": 100.0}, pre_upgrade_online={"mac.home-48219"}, inferred_new_pid=51234, host_aliases=["mac", "mac.home"], expected_lanes=["codex", "claude"], allow_insecure_localhost=False, deadline=5.0, sleep=lambda s: t_clk.__setitem__(0, t_clk[0] + s), monotonic=lambda: t_clk[0],
            )
            self.assertEqual((unrel_err is not None, t_p[0], s_seen, stale_rec_err, stale_resolved, lane_mm_err is not None, exact_dom_err is not None), (True, 3, 128.0, None, ["MacStudio-51234"], True, True))

            # 2. Full `upgrade --fleet --skip-cloud-gate`: /readyz=503 degraded, /livez=200 ok, pre-upgrade Bonjour shift ("Mac-48219" -> "MacStudio.local-48219"), and post-restart cross-version .local strip ("MacStudio.local-51234" -> "MacStudio-51234") converges cleanly.
            def _status(*_a: Any, **_kw: Any) -> dict[str, Any]:
                polls[0] += 1
                d_mk = [{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
                if not seen_reason[0]:
                    return _wsnap([_wrow("MacStudio.local-48219", "3.3.0", last_old_seen[0])])
                if not updated[0]:
                    last_old_seen[0] = 98.0 + polls[0] * 2.0
                    return _wsnap([_wrow("MacStudio.local-48219", "3.3.0", last_old_seen[0], draining=True)], draining=d_mk, g=True)
                old_stale = {**_wrow("MacStudio.local-48219", "3.3.0", last_old_seen[0], draining=(seen_reason[0] != "RESUMED")), "stale": True, "status": "stale"}
                new_row = {**_wrow("MacStudio-51234", "3.4.0", last_old_seen[0] + 20.0 + polls[0] * 3.0, draining=(seen_reason[0] != "RESUMED")), "host": "MacStudio.local", "lanes": ["codex", "claude"]}
                return _wsnap([old_stale, new_row], draining=([] if seen_reason[0] == "RESUMED" else d_mk), g=(seen_reason[0] != "RESUMED"))

            with mock.patch.object(worker_service, "run_worker_service_status", side_effect=fake_status_skip):
                rep = upgrade_fleet.run_fleet_upgrade(
                    apply=True, version="3.4.0", fleet_config=cfg, skip_cloud_gate=True, skip_local=True, skip_doctor=True,
                    fetch_version=lambda: "3.4.0", wait_for_simple_index_fn=lambda v, **_kw: {"ok": True, "version": v}, run=no_local_worker, env=bound_env, home=home, status_fn=_status,
                    drain_fn=lambda *_a, **kw: (seen_reason.__setitem__(0, kw["reason"]), {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": kw["reason"], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID, "drain_token": DRAIN_TOKEN})[1],
                    worker_update_fn=lambda **kw: (updated.__setitem__(0, True), {"ok": True, "status": "updated", "host": kw["host"], "before_version": "3.3.0", "after_version": "3.4.0", "restart": {"ok": True, "restarted": True}, "service": {"ok": True, "healthy": True, "running": True, "version": "3.4.0", "pid": 51234, "worker_id": "Mac-51234", "local_hosts": ["Mac", "MacStudio"], "lanes": ["codex", "claude"], "control_plane_url": GATE_URL, "control_plane_auth_ready": True}})[1],
                    resume_fn=lambda *_a, **_kw: (seen_reason.__setitem__(0, "RESUMED"), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
                    sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0],
                )
            w_step = next(s for s in rep["steps"] if s["step"] == "worker")
            self.assertEqual((rep["ok"], rep["status"], w_step["ok"], w_step["status"]), (True, "upgraded", True, "updated"))
            for bad_lanes in ("codex", [], [""], [123]):
                cand_bad, err_bad = worker_upgrade._extract_verified_update_wid({"ok": True, "restart": {"ok": True, "restarted": True}, "service": {"ok": True, "healthy": True, "running": True, "version": "3.4.0", "worker_id": "Mac-51234", "lanes": bad_lanes, "control_plane_url": GATE_URL, "control_plane_auth_ready": True}}, ssh_host="mac-mini.local", norm_cp_url=GATE_URL, valid_ver="3.4.0", allow_insecure_localhost=False, old_wid="Mac-48219", pre_online={"Mac-48219"}, clean_tok=SECRET_TOKEN, env_token=None, drain_token=DRAIN_TOKEN)
                self.assertEqual((cand_bad, "invalid post-restart lanes" in str(err_bad)), (None, True))

    def test_path_cli_version_verification_and_shadowing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "worker_host": "mac-mini.local"}), encoding="utf-8")
            bound_env = {"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: GATE_URL, worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}

            # 1. Direct _verify_path_cli_version verifies installed CLI target, strips PYTHON* + untrusted PATH + secrets, sets PYTHONSAFEPATH=1 + safe cwd.
            bin_dir = home / "venv" / "bin"
            shadow_dir = home / "homebrew-bin"
            other_repo_bin = home / "other-repo" / "bin"
            for d in (bin_dir, shadow_dir, other_repo_bin):
                d.mkdir(parents=True)

            def _mk_exe(directory: Path, name: str = "code-mower") -> Path:
                exe = directory / (f"{name}.exe" if os.name == "nt" else name)
                exe.write_text("@echo code-mower 3.2.0\r\n" if os.name == "nt" else "#!/bin/sh\necho code-mower 3.2.0\n", encoding="utf-8")
                if os.name != "nt":
                    os.chmod(exe, 0o755)
                return exe

            cli_exe = _mk_exe(bin_dir)
            shadow_exe = _mk_exe(shadow_dir)
            other_repo_exe = _mk_exe(other_repo_bin)
            cli_bin = str(cli_exe)
            shadow_bin = str(shadow_exe)
            venv_info = self_update.InstallInfo(method="pip", executable=str(bin_dir / "python"), reason="venv")
            seen_calls: list[tuple[list[str], bool, float, dict[str, str], str | None]] = []

            def _ok_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                seen_calls.append((list(argv), bool(kw["shell"]), float(kw["timeout"]), dict(kw["env"]), kw.get("cwd")))
                return subprocess.CompletedProcess(argv, 0, "code-mower 3.2.0\n", "")

            resolved = upgrade_fleet._verify_path_cli_version(
                expected_version="3.2.0",
                run=_ok_run,
                install_info=venv_info,
                env={
                    "PATH": f"{other_repo_bin}{os.pathsep}{bin_dir}",
                    "PYTHONPATH": str(home / "stale-src"),
                    "PYTHONHOME": str(home / "stale-py"),
                    "PYTHONEXECUTABLE": str(home / "stale-bin-py"),
                    "PYTHONUSERBASE": str(home / "stale-userbase"),
                    "__PYVENV_LAUNCHER__": str(home / "stale-launcher"),
                    worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN,
                },
                which=lambda name: cli_bin if name == "code-mower" else None,
            )
            resolved_target = cli_exe.resolve()
            self.assertEqual(
                (
                    resolved,
                    seen_calls[0][0],
                    seen_calls[0][1],
                    seen_calls[0][2],
                    seen_calls[0][3].get("PYTHONSAFEPATH"),
                    seen_calls[0][3].get("PATH"),
                    any(k in seen_calls[0][3] for k in ("PYTHONPATH", "PYTHONHOME", "PYTHONEXECUTABLE", "PYTHONUSERBASE", "__PYVENV_LAUNCHER__", worker.WORKER_TOKEN_ENV_KEY)),
                    seen_calls[0][4],
                ),
                (cli_bin, [str(resolved_target), "--version"], False, self_update.VERIFY_TIMEOUT, "1", str(resolved_target.parent), False, str(resolved_target.parent)),
            )

            # 2. Missing PATH binary, relative/cwd shadows, foreign binaries in any directory (including outside cwd), and
            #    trusted-bin symlinks pointing outside the installed CLI environment all fail closed without executing.
            with self.assertRaisesRegex(self_update.SelfUpdateError, "not found on PATH.*v3\\.2\\.0"):
                upgrade_fleet._verify_path_cli_version(expected_version="3.2.0", run=_ok_run, install_info=venv_info, env={"HOME": str(home)}, explicit_env=True)
            cwd_dir = home / "work"
            cwd_dir.mkdir()
            _mk_exe(cwd_dir)
            prev_cwd = os.getcwd()
            try:
                os.chdir(cwd_dir)
                # Relative PATH shadow before bin_dir fails closed without executing (never skips to bin_dir).
                with self.assertRaisesRegex(self_update.SelfUpdateError, "PATH shadowing detected.*relative/cwd"):
                    upgrade_fleet._verify_path_cli_version(
                        expected_version="3.2.0",
                        run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute relative/cwd shadow")),
                        install_info=venv_info,
                        env={"PATH": f".{os.pathsep}{bin_dir}"},
                        explicit_env=True,
                    )
                # Exact shell PATH order: bin_dir before "." resolves bin_dir (is_rel=False) when Windows curdir precedence is disabled.
                self.assertEqual(
                    upgrade_fleet._resolve_path_cli("code-mower", {"PATH": f"{bin_dir}{os.pathsep}.", "NoDefaultCurrentDirectoryInExePath": "1"}, explicit_env=True)[1],
                    False,
                )
                # Foreign binary in another directory (outside cwd and outside installed CLI) fails closed without executing.
                with self.assertRaisesRegex(self_update.SelfUpdateError, "PATH shadowing detected.*does not point to the installed CLI"):
                    upgrade_fleet._verify_path_cli_version(
                        expected_version="3.2.0",
                        run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute foreign binary")),
                        install_info=venv_info,
                        env={"PATH": f"{other_repo_bin}{os.pathsep}{bin_dir}", "NoDefaultCurrentDirectoryInExePath": "1"},
                        explicit_env=True,
                    )
                # Installed CLI binary on PATH succeeds even when running from a directory containing a sibling binary (when bin_dir precedes it).
                self.assertEqual(
                    upgrade_fleet._verify_path_cli_version(
                        expected_version="3.2.0",
                        run=_ok_run,
                        install_info=venv_info,
                        env={"PATH": str(bin_dir), "NoDefaultCurrentDirectoryInExePath": "1"},
                        explicit_env=True,
                    ),
                    cli_bin,
                )
                if os.name != "nt":
                    # Symlink inside trusted bin dir pointing outside the installed CLI environment is rejected without executing.
                    esc_link = bin_dir / "code-mower-esc"
                    esc_link.symlink_to(other_repo_exe)
                    with self.assertRaisesRegex(self_update.SelfUpdateError, "PATH shadowing detected.*does not point to the installed CLI"):
                        upgrade_fleet._verify_path_cli_version(
                            expected_version="3.2.0",
                            run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not follow escaping symlink")),
                            command_name="code-mower-esc",
                            install_info=venv_info,
                            env={"PATH": str(bin_dir)},
                            explicit_env=True,
                        )
            finally:
                os.chdir(prev_cwd)
            with self.assertRaisesRegex(self_update.SelfUpdateError, "PATH shadowing detected.*relative/cwd"):
                upgrade_fleet._verify_path_cli_version(
                    expected_version="3.2.0",
                    run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute relative path")),
                    install_info=venv_info,
                    env={"PATH": str(bin_dir)},
                    which=lambda _n: "./code-mower",
                )

            # 3. Version mismatch on the resolved CLI binary surfaces path + both versions; foreign shadow reports shadowed path.
            with self.assertRaises(self_update.SelfUpdateError) as vm_ctx:
                upgrade_fleet._verify_path_cli_version(
                    expected_version="3.2.0",
                    run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 3.1.0\n", ""),
                    install_info=venv_info,
                    env={"PATH": str(bin_dir)},
                    which=lambda _n: cli_bin,
                )
            self.assertEqual(("PATH shadowing detected" in str(vm_ctx.exception), cli_bin in str(vm_ctx.exception), "v3.1.0" in str(vm_ctx.exception), "v3.2.0" in str(vm_ctx.exception)), (True, True, True, True))
            with self.assertRaises(self_update.SelfUpdateError) as sh_ctx:
                upgrade_fleet._verify_path_cli_version(
                    expected_version="3.2.0",
                    run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute shadowed foreign binary")),
                    install_info=venv_info,
                    env={"PATH": str(shadow_dir)},
                    which=lambda _n: shadow_bin,
                )
            self.assertEqual(("PATH shadowing detected" in str(sh_ctx.exception), shadow_bin in str(sh_ctx.exception), "v3.2.0" in str(sh_ctx.exception)), (True, True, True))

            # 4. Non-zero exit (with secret/ANSI scrubbing), unparseable/ambiguous output, timeout, and OSError all fail closed cleanly.
            with self.assertRaises(self_update.SelfUpdateError) as nz_ctx:
                upgrade_fleet._verify_path_cli_version(
                    expected_version="3.2.0",
                    run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 2, "", f"boom\x1b[31m {SECRET_TOKEN}\n"),
                    install_info=venv_info,
                    env={"PATH": str(bin_dir)},
                    which=lambda _n: cli_bin,
                    secrets=(SECRET_TOKEN,),
                )
            self.assertEqual((cli_bin in str(nz_ctx.exception), "exited with code 2" in str(nz_ctx.exception), SECRET_TOKEN in str(nz_ctx.exception), "\x1b" in str(nz_ctx.exception)), (True, True, False, False))
            for bad_out in ("unknown tool 1.0\n", "code-mower 3.2.0\ncode-mower 3.1.0\n", "wrapper: code-mower 3.2.0\n", "code-mower\n3.2.0\n"):
                with self.assertRaisesRegex(self_update.SelfUpdateError, "did not report a valid `code-mower` version"):
                    upgrade_fleet._verify_path_cli_version(
                        expected_version="3.2.0",
                        run=lambda argv, _o=bad_out, **_kw: subprocess.CompletedProcess(argv, 0, _o, ""),
                        install_info=venv_info,
                        env={"PATH": str(bin_dir)},
                        which=lambda _n: cli_bin,
                    )
            with self.assertRaisesRegex(self_update.SelfUpdateError, "timed out"):
                upgrade_fleet._verify_path_cli_version(
                    expected_version="3.2.0",
                    run=lambda argv, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, self_update.VERIFY_TIMEOUT)),
                    install_info=venv_info,
                    env={"PATH": str(bin_dir)},
                    which=lambda _n: cli_bin,
                )
            with self.assertRaisesRegex(self_update.SelfUpdateError, "failed to execute PATH CLI"):
                upgrade_fleet._verify_path_cli_version(
                    expected_version="3.2.0",
                    run=lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("not executable")),
                    install_info=venv_info,
                    env={"PATH": str(bin_dir)},
                    which=lambda _n: cli_bin,
                )

            # 5. Orchestrator pre-check catches PATH shadowing when installed venv is already at target (both dry-run and apply).
            for is_apply in (False, True):
                with mock.patch.object(self_update, "detect_installation", return_value=venv_info), mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.2.0"), mock.patch.object(self_update, "run_self_update", side_effect=AssertionError("must not invoke run_self_update on PATH shadow")):
                    sh_rep = upgrade_fleet.run_fleet_upgrade(
                        apply=is_apply, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True,
                        fetch_version=lambda: "3.2.0",
                        which=lambda _n: shadow_bin,
                        run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute shadowed foreign binary")),
                        env=bound_env, home=home,
                    )
                loc_step = next(s for s in sh_rep["steps"] if s["step"] == "local_cli")
                self.assertEqual((sh_rep["ok"], loc_step["status"], "PATH shadowing detected" in loc_step["error"], shadow_bin in loc_step["error"], "v3.2.0" in loc_step["error"]), (False, "error", True, True, True))

            # 6. Orchestrator post-upgrade verification catches stale PATH binary version (3.1.0 -> venv 3.2.0, PATH still 3.1.0).
            path_ver = ["3.1.0"]

            def _ver_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                if len(argv) >= 2 and argv[1] == "--version":
                    return subprocess.CompletedProcess(argv, 0, f"code-mower {path_ver[0]}\n", "")
                return subprocess.CompletedProcess(argv, 113, "", "Could not find service")

            with mock.patch.object(self_update, "detect_installation", return_value=venv_info), mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(self_update, "run_self_update", return_value={"ok": True, "status": "updated", "new_version": "3.2.0"}):
                post_shadow = upgrade_fleet.run_fleet_upgrade(
                    apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True,
                    fetch_version=lambda: "3.2.0",
                    wait_for_simple_index_fn=lambda v, **_kw: {"ok": True, "version": v},
                    worker_status_fn=lambda **_kw: {"ok": True, "loaded": False, "running": False, "issues": []},
                    which=lambda _n: cli_bin,
                    run=_ver_run, env=bound_env, home=home,
                )
            post_step = next(s for s in post_shadow["steps"] if s["step"] == "local_cli")
            self.assertEqual((post_shadow["ok"], post_step["status"], "PATH shadowing detected" in post_step["error"], cli_bin in post_step["error"], "v3.1.0" in post_step["error"]), (False, "error", True, True, True))

            # 7. When PATH binary updates along with venv (3.1.0 -> 3.2.0), apply succeeds cleanly.
            def _updating_self_update(**_kw: Any) -> dict[str, Any]:
                path_ver[0] = "3.2.0"
                return {"ok": True, "status": "updated", "new_version": "3.2.0"}

            with mock.patch.object(self_update, "detect_installation", return_value=venv_info), mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(self_update, "run_self_update", side_effect=_updating_self_update):
                ok_up = upgrade_fleet.run_fleet_upgrade(
                    apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True,
                    fetch_version=lambda: "3.2.0",
                    wait_for_simple_index_fn=lambda v, **_kw: {"ok": True, "version": v},
                    worker_status_fn=lambda **_kw: {"ok": True, "loaded": False, "running": False, "issues": []},
                    which=lambda _n: cli_bin,
                    run=_ver_run, env=bound_env, home=home,
                )
            self.assertEqual((ok_up["ok"], ok_up["status"], next(s for s in ok_up["steps"] if s["step"] == "local_cli")["status"]), (True, "upgraded", "updated"))

            # 8. Suffixed pipx installations resolve `code-mower<suffix>` on PATH, sibling binaries in exe_dir do not satisfy ownership,
            #    Windows Scripts/ pip installs and custom PYTHONUSERBASE pip --user installs are supported cleanly.
            pipx_venv = home / "pipx-alt"
            (pipx_venv / "bin").mkdir(parents=True)
            alt_exe = _mk_exe(pipx_venv / "bin", "code-mower-alt")
            (pipx_venv / "pipx_metadata.json").write_text(json.dumps({"main_package": {"package": "code-mower", "suffix": "-alt"}}), encoding="utf-8")
            pipx_info = self_update.InstallInfo(method="pipx", executable=str(pipx_venv / "bin/python"), reason="pipx")
            seen_which_names: list[str] = []
            with mock.patch.object(self_update, "detect_installation", return_value=pipx_info), mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.2.0"):
                pipx_rep = upgrade_fleet.run_fleet_upgrade(
                    apply=False, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True,
                    fetch_version=lambda: "3.2.0",
                    which=lambda name: (seen_which_names.append(name), str(alt_exe) if name == "code-mower-alt" else None)[1],
                    run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 3.2.0\n", ""),
                    env=bound_env, home=home,
                )
            self.assertEqual((pipx_rep["ok"], seen_which_names, next(s for s in pipx_rep["steps"] if s["step"] == "local_cli")["status"]), (True, ["code-mower-alt"], "up_to_date"))
            sibling_exe = _mk_exe(bin_dir, "other-tool")
            with self.assertRaisesRegex(self_update.SelfUpdateError, "PATH shadowing detected"):
                upgrade_fleet._verify_path_cli_version(expected_version="3.2.0", run=_ok_run, install_info=venv_info, env={"PATH": str(bin_dir)}, which=lambda _n: str(sibling_exe))
            win_py_dir = home / "win-py"
            (win_py_dir / "Scripts").mkdir(parents=True)
            win_cli = win_py_dir / "Scripts" / "code-mower.exe"
            win_cli.write_text("stub\n", encoding="utf-8")
            win_com = win_py_dir / "Scripts" / "code-mower.com"
            win_com.write_text("rogue\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(win_cli, 0o755)
                os.chmod(win_com, 0o755)
            win_info = self_update.InstallInfo(method="pip", executable=str(win_py_dir / "python.exe"), reason="pip")
            with mock.patch.object(upgrade_fleet.sys, "platform", "win32"), mock.patch.dict(os.environ, {"PATHEXT": ".com;.exe"}):
                self.assertEqual(upgrade_fleet._installed_cli_target(str(win_cli), win_info, command_name="code-mower"), win_cli.resolve())
                self.assertIsNone(upgrade_fleet._installed_cli_target(str(win_com), win_info, command_name="code-mower"))
            ub_dir = home / "custom-userbase"
            ub_scripts = ub_dir / "bin"
            ub_scripts.mkdir(parents=True)
            ub_cli = _mk_exe(ub_scripts)
            ub_env_seen: list[dict[str, str]] = []
            cur_pip = self_update.InstallInfo(method="pip", executable=sys.executable, reason="pip")
            with mock.patch.object(upgrade_fleet.site, "getuserbase", return_value=str(ub_dir)), mock.patch.object(upgrade_fleet.site, "getusersitepackages", return_value=str(Path(self_update.__file__).resolve().parent)), mock.patch.object(upgrade_fleet.sysconfig, "get_path", return_value=str(ub_scripts)):
                upgrade_fleet._verify_path_cli_version(
                    expected_version="3.2.0",
                    run=lambda argv, env=None, **_kw: (ub_env_seen.append(dict(env or {})), subprocess.CompletedProcess(argv, 0, "code-mower 3.2.0\n", ""))[1],
                    install_info=cur_pip,
                    env={"PATH": str(ub_scripts), "PYTHONUSERBASE": str(ub_dir)},
                    which=lambda _n: str(ub_cli),
                )
            self.assertEqual(ub_env_seen[0].get("PYTHONUSERBASE"), str(ub_dir))

            # 9. Issue #1665: pip --user installs reject unrelated system launchers in exe_dir (and fail closed if scripts_dir is unavailable).
            sys_bin = home / "sys-python" / "bin"
            sys_bin.mkdir(parents=True)
            sys_cli = _mk_exe(sys_bin)
            sys_pip_info = self_update.InstallInfo(method="pip", executable=str(sys_bin / "python"), reason="pip")
            no_exec = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute untrusted binary"))  # noqa: E731
            with mock.patch.object(upgrade_fleet.sys, "executable", str(sys_bin / "python")), mock.patch.object(upgrade_fleet.site, "getusersitepackages", return_value=str(Path(self_update.__file__).resolve().parent)), mock.patch.object(upgrade_fleet.sysconfig, "get_path", return_value=str(ub_scripts)):
                self.assertEqual(upgrade_fleet._installed_cli_target(str(ub_cli), sys_pip_info, command_name="code-mower"), ub_cli.resolve())
                self.assertIsNone(upgrade_fleet._installed_cli_target(str(sys_cli), sys_pip_info, command_name="code-mower"))
                with self.assertRaisesRegex(self_update.SelfUpdateError, "PATH shadowing detected"):
                    upgrade_fleet._verify_path_cli_version(expected_version="3.2.0", run=no_exec, install_info=sys_pip_info, env={"PATH": str(sys_bin)}, which=lambda _n: str(sys_cli))
            with mock.patch.object(upgrade_fleet.sys, "executable", str(sys_bin / "python")), mock.patch.object(upgrade_fleet.site, "getusersitepackages", return_value=str(Path(self_update.__file__).resolve().parent)), mock.patch.object(upgrade_fleet.sysconfig, "get_path", return_value=None):
                self.assertIsNone(upgrade_fleet._installed_cli_target(str(sys_cli), sys_pip_info, command_name="code-mower"))

            # 10. Issue #1665: stale uv receipt never authorizes a foreign executable; only verified venv symlink or identical copy is accepted.
            uv_root = home / "uv" / "tools" / "code-mower"
            uv_venv_bin = uv_root / "bin"
            uv_public_bin = home / "uv-bin"
            uv_venv_bin.mkdir(parents=True)
            uv_public_bin.mkdir(parents=True)
            uv_venv_exe = _mk_exe(uv_venv_bin)
            uv_receipt_exe = uv_public_bin / uv_venv_exe.name
            uv_receipt_exe.write_text("@echo code-mower 3.1.0\r\n" if os.name == "nt" else "#!/bin/sh\necho code-mower 3.1.0\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(uv_receipt_exe, 0o755)
            (uv_root / "uv-receipt.toml").write_text(
                f'[tool]\nrequirements = [{{ name = "code-mower" }}]\nentrypoints = [{{ name = "code-mower", install-path = "{uv_receipt_exe.as_posix()}" }}]\n',
                encoding="utf-8",
            )
            uv_info = self_update.InstallInfo(method="uv", executable=str(uv_venv_bin / "python"), reason="uv")
            self.assertIsNone(upgrade_fleet._installed_cli_target(str(uv_receipt_exe), uv_info, command_name="code-mower"))
            with self.assertRaisesRegex(self_update.SelfUpdateError, "PATH shadowing detected"):
                upgrade_fleet._verify_path_cli_version(expected_version="3.2.0", run=no_exec, install_info=uv_info, env={"PATH": str(uv_public_bin)}, which=lambda _n: str(uv_receipt_exe))
            # Byte-for-byte identical copy of the active uv venv entrypoint (Windows uv tool copy layout) is accepted.
            uv_receipt_exe.write_bytes(uv_venv_exe.read_bytes())
            self.assertEqual(upgrade_fleet._installed_cli_target(str(uv_receipt_exe), uv_info, command_name="code-mower"), uv_receipt_exe.resolve())
            # Stale receipt with missing venv entrypoint fails closed even for a regular file at install-path.
            uv_venv_exe.unlink()
            self.assertIsNone(upgrade_fleet._installed_cli_target(str(uv_receipt_exe), uv_info, command_name="code-mower"))

            # 11. Issue #1665: escaping symlink inside installer exe_dir fails closed in _probe_live_cli before executing `--version`.
            if os.name != "nt":
                uv_venv_exe.symlink_to(other_repo_exe)
                self.assertIsNone(upgrade_fleet._installed_cli_target(str(uv_receipt_exe), uv_info, command_name="code-mower"))
                with mock.patch.object(self_update, "detect_installation", return_value=uv_info), mock.patch.object(self_update, "_cli_venv_root", return_value=None):
                    esc_rep = upgrade_fleet.run_fleet_upgrade(
                        apply=False, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True,
                        fetch_version=lambda: "3.2.0",
                        which=lambda _n: str(uv_venv_exe),
                        run=no_exec,
                        env=bound_env, home=home,
                    )
                esc_step = next(s for s in esc_rep["steps"] if s["step"] == "local_cli")
                self.assertEqual((esc_rep["ok"], esc_step["status"], "unable to verify installed CLI version" in esc_step["error"]), (False, "error", True))
                # Cyclic symlink fails closed cleanly in both _installed_cli_target and _probe_live_cli (no uncaught RuntimeError on Python 3.12).
                uv_venv_exe.unlink()
                uv_venv_exe.symlink_to(uv_venv_exe)
                self.assertIsNone(upgrade_fleet._installed_cli_target(str(uv_venv_exe), uv_info, command_name="code-mower"))

    def test_fleet_thin_upgrade_and_doctor_fleet_run_parity(self) -> None:
        for sym in ("DEFAULT_TIMEOUT", "MAX_TIMEOUT", "MAX_WORKFLOW_FILES", "UPSTREAM_REPO", "_SHA40_RE", "_safe_ref", "_verify_regular_git_path", "main_fleet"):
            self.assertIs(getattr(doctor_fleet, sym), getattr(fleet_thin_upgrade, sym), sym)
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(buf := io.StringIO()):
            cfg_path = Path(td) / "fleet.json"
            self.assertEqual(fleet_thin_upgrade.main_fleet(["init-config", "--repos", "owner/r", "--fleet-config", str(cfg_path), "--json"]), 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], doctor_fleet.STATUS_PASS)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            fleet_thin_upgrade.main_fleet(["upgrade", "--target-ref", "v4.0.0"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
