"""Offline unit tests for `code_mower.upgrade_fleet` connection and readiness helpers."""
from __future__ import annotations

import contextlib
import hashlib
import http.client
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

from code_mower import __version__, doctor_fleet, runners, self_update, upgrade_fleet, worker, worker_drain, worker_service  # noqa: E402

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
                with self.assertRaises((ValueError, runners.RunnerError)):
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

    def test_orchestrator_remote_vs_local_order_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "worker_host": "mac-mini.local"}), encoding="utf-8")
            bound_env = {"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: GATE_URL, worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}
            no_local_worker = lambda argv, **_kw: subprocess.CompletedProcess(argv, 113, "", "Could not find service")  # noqa: E731

            dr_rem = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, fetch_version=lambda: "3.2.0", self_update_fn=lambda **_kw: {"ok": True, "status": "dry_run"}, env={"HOME": str(home)}, home=home)
            dr_loc = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, worker_host="local", fetch_version=lambda: "3.2.0", self_update_fn=lambda **_kw: {"ok": True, "status": "dry_run"}, env={"HOME": str(home)}, home=home)
            self.assertEqual(([s["step"] for s in dr_rem["steps"]], [s["step"] for s in dr_loc["steps"]]), (["cloud_gate", "local_cli", "worker", "doctor"], ["cloud_gate", "worker", "local_cli", "doctor"]))
            with self.assertRaisesRegex(ValueError, "does not match requested version 9.9.9"):
                upgrade_fleet.run_fleet_upgrade(apply=False, version="9.9.9", fleet_config=cfg, fetch_version=lambda: "3.2.0", env={"HOME": str(home)}, home=home)
            # Dry-run with self_update_fn=None probes on-disk CLI without creating/taking a venv lock and returns up_to_date without calling run_self_update.
            with mock.patch.object(self_update, "_cli_venv_root", return_value=home / "venv"), mock.patch.object(runners, "_venv_upgrade_lock", side_effect=AssertionError("dry-run must not lock venv")), mock.patch.object(self_update, "_verify_installed_version", return_value="3.2.0"), mock.patch.object(self_update, "run_self_update", side_effect=AssertionError("must not call run_self_update when dry-run sees on-disk up_to_date")):
                dr_noop = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, fetch_version=lambda: "3.2.0", env={"HOME": str(home)}, home=home)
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
            common_kw: dict[str, Any] = {
                "apply": True, "version": "3.2.0", "fleet_config": cfg, "fetch_version": lambda: "3.2.0", "env": bound_env, "home": home, "run": no_local_worker,
                "http_get": lambda *_a: (order.append("cloud_gate"), (200, _readyz("3.2.0"), None))[1],
                "worker_status_fn": w_st, "worker_update_fn": w_upd,
                "drain_fn": lambda *_a, **kw: (order.append("drain"), seen_reason.__setitem__(0, kw["reason"]), {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": kw["reason"], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID, "drain_token": DRAIN_TOKEN})[2],
                "resume_fn": lambda *_a, **_kw: (order.append("resume"), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
                "doctor_fn": lambda **kw: (order.append(f"doctor:{kw['worker_host']}"), doctor_fleet.FleetReport("3.2.0", None, (), (), 5))[1],
                "sleep": lambda s: now.__setitem__(0, now[0] + s), "monotonic": lambda: now[0],
            }
            rep_rem = upgrade_fleet.run_fleet_upgrade(**common_kw, self_update_fn=lambda **kw: {"ok": True, "status": "dry_run"} if kw.get("dry_run") else (order.append("local_cli"), {"ok": True, "status": "updated", "new_version": kw["version"]})[1], status_fn=_mk_status("worker_update:mac-mini.local"))
            self.assertEqual((rep_rem["ok"], rep_rem["status"], order), (True, "upgraded", ["cloud_gate", "local_cli", "drain", "worker_update:mac-mini.local", "resume", "doctor:mac-mini.local"]))
            rendered = json.dumps(rep_rem) + upgrade_fleet.render_fleet_upgrade_text(rep_rem)
            self.assertTrue(SECRET_TOKEN not in rendered and DRAIN_TOKEN not in rendered)

            # Local worker apply preflights local CLI, locks CLI venv, rebuilds installer plan under the lock, isolates pip-in-venv env, and skips pip when live CLI is at target_version.
            order.clear()
            polls[0], now[0] = 0, 0.0
            locked_venvs: list[tuple[Path, float | None]] = []
            seen_w_env: list[dict[str, str]] = []
            seen_shared_cmd: list[list[str]] = []
            plan_calls = [0]
            def _dry_only_su(**kw: Any) -> dict[str, Any]:
                if not kw.get("dry_run"):
                    raise AssertionError("must skip pip when shared CLI already upgraded")
                plan_calls[0] += 1
                order.append(f"local_preflight:{kw.get('current_version')}")
                cmd = ["stale-preflight-cmd"] if plan_calls[0] == 1 else ["uv", "tool", "install", "code-mower[github-app]==3.2.0"]
                return {"ok": True, "status": "dry_run", "installer": "uv", "command": cmd, "command_env": {"UV_NO_CACHE": "1"}}
            @contextlib.contextmanager
            def _rec_lock(vp: Path, **kw: Any) -> Any:
                locked_venvs.append((vp, kw.get("timeout_seconds")))
                yield
            def _run_shared_w(**kw: Any) -> dict[str, Any]:
                seen_w_env.append(dict(kw["env"]))
                u_res = kw["self_update_fn"]()
                if not u_res["ok"]:
                    raise AssertionError(f"shared installer failed: {u_res}")
                return w_upd(**kw)
            def _shared_cmd_runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                seen_shared_cmd.append(list(argv))
                e = kw["env"]
                self.assertEqual((e.get("PIP_CONFIG_FILE"), e.get("PIP_USER"), e.get("PYTHONNOUSERSITE"), e.get("PYTHONSAFEPATH"), e.get("UV_NO_CACHE"), e.get("UV_NO_CONFIG"), e.get("PIPX_HOME"), "PYTHONUSERBASE" in e, "PIP_INDEX_URL" in e, "PYTHONPATH" in e, "UV_INDEX_URL" in e, "VIRTUAL_ENV" in e), (os.devnull, "0", "1", "1", "1", "1", "/opt/pipx", False, False, False, False, False))
                return subprocess.CompletedProcess(argv, 0, "ok", "")
            noisy_env = {**bound_env, "PYTHONUSERBASE": "/u/base", "PIP_INDEX_URL": "https://evil.example/simple", "PYTHONPATH": "/bad", "UV_INDEX_URL": "https://evil.example", "VIRTUAL_ENV": "/bad/venv", "PIPX_HOME": "/opt/pipx"}
            pip_info = self_update.InstallInfo(method="pip", executable=sys.executable, reason="venv")
            pipx_info = self_update.InstallInfo(method="pipx", executable=sys.executable, reason="pipx")
            with mock.patch.object(self_update, "detect_installation", return_value=pip_info), mock.patch.object(self_update, "_cli_venv_root", return_value=home / "venv"), mock.patch.object(runners, "_venv_upgrade_lock", side_effect=_rec_lock), mock.patch.object(self_update, "_verify_installed_version", side_effect=["3.1.0", "3.1.0", "3.2.0", "3.2.0"]), mock.patch.object(self_update, "run_self_update", side_effect=_dry_only_su), mock.patch.object(worker_service, "run_worker_self_update", side_effect=_run_shared_w):
                rep_loc = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "env": noisy_env, "worker_update_fn": None, "run": _shared_cmd_runner}, worker_host="local", status_fn=_mk_status("worker_update:local"))
            self.assertEqual((rep_loc["ok"], next(s for s in rep_loc["steps"] if s["step"] == "local_cli")["status"], order, any(t == 0.0 for _, t in locked_venvs), worker.WORKER_TOKEN_ENV_KEY in seen_w_env[0], seen_shared_cmd), (True, "up_to_date", ["cloud_gate", "local_preflight:3.1.0", "local_preflight:3.1.0", "drain", "worker_update:local", "resume", "doctor:local"], True, False, [["uv", "tool", "install", "code-mower[github-app]==3.2.0"]]))
            # Already-current shared CLI skips run_self_update; drift before lock rebuilds plan under lock and preserves user-site visibility for pipx.
            order.clear()
            polls[0], now[0] = 0, 0.0
            with mock.patch.object(self_update, "detect_installation", return_value=pip_info), mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.2.0"), mock.patch.object(self_update, "run_self_update", side_effect=AssertionError("must not call run_self_update when shared CLI already current")), mock.patch.object(worker_service, "run_worker_self_update", side_effect=_run_shared_w):
                cur_loc = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "worker_update_fn": None}, worker_host="local", status_fn=_mk_status("worker_update:local"))
            self.assertEqual((cur_loc["ok"], next(s for s in cur_loc["steps"] if s["step"] == "local_cli")["status"]), (True, "up_to_date"))
            order.clear()
            polls[0], now[0] = 0, 0.0
            pipx_envs: list[dict[str, str]] = []
            def _pipx_runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                pipx_envs.append(dict(kw["env"]))
                return subprocess.CompletedProcess(argv, 0, "ok", "")
            with mock.patch.object(self_update, "detect_installation", return_value=pipx_info), mock.patch.object(self_update, "_cli_venv_root", return_value=home / "venv"), mock.patch.object(runners, "_venv_upgrade_lock", side_effect=_rec_lock), mock.patch.object(self_update, "_verify_installed_version", side_effect=["3.2.0", "3.1.0", "3.2.0", "3.2.0"]), mock.patch.object(self_update, "run_self_update", side_effect=lambda **kw: (order.append(f"locked_replan:{kw.get('current_version')}"), {"ok": True, "status": "dry_run", "command": ["pipx", "install", "--force", "code-mower==3.2.0"]})[1]), mock.patch.object(worker_service, "run_worker_self_update", side_effect=_run_shared_w):
                drift_rep = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "env": noisy_env, "worker_update_fn": None, "run": _pipx_runner}, worker_host="local", status_fn=_mk_status("worker_update:local"))
            self.assertEqual((drift_rep["ok"], "locked_replan:3.1.0" in order, pipx_envs[0].get("PYTHONUSERBASE"), "PIP_USER" in pipx_envs[0], "PYTHONNOUSERSITE" in pipx_envs[0], "PYTHONPATH" in pipx_envs[0]), (True, True, "/u/base", False, False, False))
            # Separate local worker/CLI interpreters fail closed in BOTH dry-run and apply BEFORE draining; defense-in-depth blocks post-resume CLI mutation too.
            sep_drain: list[bool] = []
            with mock.patch.object(self_update, "_cli_venv_root", return_value=home / "venv"), mock.patch.object(runners, "_venv_upgrade_lock", side_effect=AssertionError("dry-run must not lock")), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"):
                sep_dry = upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, worker_host="local", fetch_version=lambda: "3.2.0", worker_status_fn=lambda **_kw: {**w_st(), "daemon_python": str(home / "other-venv" / "bin" / "python")}, env={"HOME": str(home)}, home=home)
            self.assertEqual((sep_dry["ok"], "different Python environment" in sep_dry["steps"][1]["error"]), (False, True))
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"):
                sep_fail = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "worker_status_fn": lambda **_kw: {**w_st(), "daemon_python": str(home / "other-venv" / "bin" / "python")}, "drain_fn": lambda *_a, **_kw: sep_drain.append(True)}, worker_host="local")
            self.assertEqual((sep_fail["ok"], sep_drain, "different Python environment" in sep_fail["steps"][1]["error"]), (False, [], True))
            order.clear()
            polls[0], now[0] = 0, 0.0
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", side_effect=["3.1.0", "3.1.0"]), mock.patch.object(self_update, "run_self_update", side_effect=_dry_only_su):
                stale_after_w = upgrade_fleet.run_fleet_upgrade(**common_kw, worker_host="local", status_fn=_mk_status("worker_update:local"))
            self.assertEqual((stale_after_w["ok"], "loaded/running" in next(s for s in stale_after_w["steps"] if s["step"] == "local_cli")["error"]), (False, True))
            # CLI venv lock contention fails BEFORE draining the local worker; explicit --version passes on-disk current_version.
            drain_hit, exp_su = [], []
            with mock.patch.object(self_update, "_cli_venv_root", return_value=home / "venv"), mock.patch.object(runners, "_venv_upgrade_lock", side_effect=runners.RunnerError("venv lock busy")), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"):
                lock_fail = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "worker_update_fn": None, "self_update_fn": lambda **_kw: {"ok": True, "status": "dry_run"}, "drain_fn": lambda *_a, **_kw: drain_hit.append(True)}, worker_host="local")
            self.assertEqual((lock_fail["ok"], drain_hit, "venv lock busy" in next(s for s in lock_fail["steps"] if s["step"] == "worker")["error"]), (False, [], True))
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(self_update, "run_self_update", side_effect=lambda **kw: (exp_su.append((kw["version"], kw.get("current_version"), "PIP_USER" in kw["env"], "PYTHONNOUSERSITE" in kw["env"], "PIP_INDEX_URL" in kw["env"])), {"ok": True, "status": "updated", "new_version": "3.2.0"})[1]):
                exp_rep = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", run=no_local_worker, env=noisy_env, home=home)
            self.assertEqual((exp_rep["ok"], exp_su), (True, [("3.2.0", "3.1.0", False, False, False)]))

            # Implicit upgrade probes live on-disk CLI BEFORE draining or running pip: refuses downgrade when disk > target, and passes current_version=disk when disk < target.
            w_called, seen_su = [], []
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="100.0.0"), mock.patch.object(self_update, "run_self_update", side_effect=AssertionError("must block implicit downgrade before run_self_update")):
                block_dg = upgrade_fleet.run_fleet_upgrade(**{**common_kw, "version": None, "worker_host": "local", "fetch_version": lambda: "99.0.0", "http_get": lambda *_a: (200, _readyz("99.0.0"), None), "drain_fn": lambda *_a, **_kw: w_called.append(True)})
            self.assertEqual((block_dg["ok"], w_called, "ahead of target 99.0.0" in block_dg["steps"][1]["error"]), (False, [], True))
            with mock.patch.object(self_update, "_cli_venv_root", return_value=None), mock.patch.object(self_update, "_verify_installed_version", return_value="3.1.0"), mock.patch.object(self_update, "run_self_update", side_effect=lambda **kw: (seen_su.append((kw["version"], kw.get("current_version"))), {"ok": True, "status": "updated", "new_version": "99.0.0"})[1]):
                stale_rep = upgrade_fleet.run_fleet_upgrade(apply=True, fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "99.0.0", run=no_local_worker, env={"HOME": str(home)}, home=home)
            self.assertEqual((stale_rep["ok"], seen_su), (True, [(None, "3.1.0")]))

            # Guardrails: --skip-local + local worker fails; active local worker under --skip-worker allows up_to_date no-op but blocks actual mutation.
            with self.assertRaisesRegex(ValueError, "--skip-local cannot be combined"):
                upgrade_fleet.run_fleet_upgrade(apply=False, version="3.2.0", fleet_config=cfg, worker_host="local", skip_local=True, fetch_version=lambda: "3.2.0", env={"HOME": str(home)}, home=home)
            active_ok = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, worker_host="local", skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", worker_status_fn=lambda **_kw: {"loaded": True, "running": True}, self_update_fn=lambda **kw: {"ok": True, "status": "up_to_date", "new_version": "3.2.0"} if kw.get("dry_run") else (_ for _ in ()).throw(AssertionError("must not mutate")), env=bound_env, home=home)
            self.assertEqual((active_ok["ok"], active_ok["status"]), (True, "up_to_date"))
            active_rep = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, worker_host="local", skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", worker_status_fn=lambda **_kw: {"loaded": True, "running": True}, self_update_fn=lambda **kw: {"ok": True, "status": "dry_run"} if kw.get("dry_run") else (_ for _ in ()).throw(AssertionError("must not mutate")), env=bound_env, home=home)
            self.assertEqual((active_rep["ok"], "loaded/running" in active_rep["steps"][1]["error"]), (False, True))
            fail_chk = doctor_fleet.DoctorCheck("fleet.worker_version", doctor_fleet.STATUS_FAIL, f"stale\x1b[31m\n{SECRET_TOKEN}", remediation="re-run")
            seen_doc: list[tuple[str | None, str | None]] = []
            doc_rep = upgrade_fleet.run_fleet_upgrade(apply=True, fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, fetch_version=lambda: "99.0.0", self_update_fn=lambda **_kw: {"ok": True, "status": "updated", "new_version": "99.0.0"}, doctor_fn=lambda **kw: (seen_doc.append((kw["cloud_gate_url"], kw["worker_host"])), doctor_fleet.FleetReport("99.0.0", None, (), (fail_chk,), 5))[1], run=no_local_worker, env=bound_env, home=home)
            self.assertEqual((doc_rep["ok"], seen_doc, SECRET_TOKEN in json.dumps(doc_rep), "\x1b" in next(s for s in doc_rep["steps"] if s["step"] == "doctor")["failed_checks"][0]["message"]), (False, [("", "mac-mini.local")], False, False))
            # All-skipped avoids PyPI lookup and reports 'skipped'; verification-only reports 'verified'; up-to-date mutations report 'up_to_date'.
            self.assertEqual(upgrade_fleet.run_fleet_upgrade(apply=True, fleet_config=cfg, skip_local=True, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: (_ for _ in ()).throw(AssertionError("must not query PyPI when all steps skipped")), env={"HOME": str(home)}, home=home)["status"], "skipped")
            self.assertEqual(upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_local=True, skip_worker=True, skip_doctor=True, http_get=lambda *_a: (200, _readyz("3.2.0"), None), env={"HOME": str(home)}, home=home)["status"], "verified")
            self.assertEqual(upgrade_fleet.run_fleet_upgrade(apply=True, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True, skip_worker=True, skip_doctor=True, fetch_version=lambda: "3.2.0", self_update_fn=lambda **_kw: {"ok": True, "status": "up_to_date", "new_version": "3.2.0"}, run=no_local_worker, env={"HOME": str(home)}, home=home)["status"], "up_to_date")


if __name__ == "__main__":
    unittest.main()
