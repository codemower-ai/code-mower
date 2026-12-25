"""Offline unit tests for `code_mower.upgrade_fleet` connection and readiness helpers."""
from __future__ import annotations

import http.client
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import doctor_fleet, upgrade_fleet, worker, worker_service  # noqa: E402

SECRET_TOKEN = "worker-cred-val"
GATE_URL = "https://gate.example.com"


def _readyz(ver: str = "3.2.0", status: str = "ok", **extra: object) -> bytes:
    return json.dumps({"schema": doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": status, "version": ver, **extra}).encode("utf-8")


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

    def test_shared_local_worker_venv_error(self) -> None:
        not_loaded = lambda *_a, **_kw: subprocess.CompletedProcess([], 113, "", "Could not find service")  # noqa: E731
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.assertIsNone(upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, run=not_loaded))
            plist = home / worker_service.DEFAULT_PLIST_REL
            plist.parent.mkdir(parents=True)
            shared_py = home / "venv" / "bin" / "python"
            shared_py.parent.mkdir(parents=True)
            (home / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n", encoding="utf-8")
            shared_py.write_text("", encoding="utf-8")
            other_py = home / "other-venv" / "bin" / "python"
            other_py.parent.mkdir(parents=True)
            (home / "other-venv" / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n", encoding="utf-8")
            other_py.symlink_to(shared_py)
            # PEP 405 root-level pyvenv.cfg beside the Python executable is also recognized as a distinct venv.
            root_py = home / "root-venv" / "python"
            root_py.parent.mkdir(parents=True)
            (home / "root-venv" / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n", encoding="utf-8")
            root_py.symlink_to(shared_py)
            plist.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(shared_py), "-P", "-m", "code_mower.worker"]}))
            os.chmod(plist, 0o600)

            def _chk(py: Path, run_fn: object = not_loaded) -> str | None:
                return upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=py, run=run_fn)  # type: ignore[arg-type]

            self.assertIn("share the same Python environment", _chk(shared_py) or "")
            self.assertIsNone(_chk(root_py))
            # Symlink outside a venv pointing to shared_py does not inherit venv isolation (PEP 405 uses unresolved path).
            ext_link = home / "ext" / "python3.12"
            ext_link.parent.mkdir(parents=True)
            ext_link.symlink_to(shared_py)
            self.assertIsNone(_chk(ext_link))
            # Worker venv defaults include-system-site-packages to enabled when omitted, distinguishes major.minor, and matches symlinked CLI.
            sys_py, sys_py313 = home / "sys" / "bin" / "python3.12", home / "sys" / "bin" / "python3.13"
            sys_py.parent.mkdir(parents=True)
            sys_py.write_text("", encoding="utf-8")
            sys_py313.write_text("", encoding="utf-8")
            brew_py = home / "brew" / "bin" / "python3"
            brew_py.parent.mkdir(parents=True)
            brew_py.symlink_to(sys_py)
            (home / "venv" / "pyvenv.cfg").write_text(f"home = {sys_py.parent}\nversion = 3.12.5\n", encoding="utf-8")
            for cand_cli in (sys_py, brew_py):
                self.assertIn("share the same Python environment", _chk(cand_cli) or "")
            self.assertIsNone(_chk(sys_py313))
            (home / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = false\n", encoding="utf-8")
            # Sibling unrelated plist matching prefix does not trigger false failure.
            sibling = plist.parent / f"{worker_service.LAUNCHAGENT_LABEL}.helper.plist"
            sibling.write_bytes(plistlib.dumps({"Label": f"{worker_service.LAUNCHAGENT_LABEL}.helper", "ProgramArguments": ["/bin/true"]}))
            os.chmod(sibling, 0o600)
            self.assertIsNone(_chk(other_py))
            sibling.unlink()
            # Custom on-disk plist pointing to other_py still fails closed on loaded shared/shell/missing/corrupt/error launchctl responses.
            custom_plist = home / "outside-worker.plist"
            custom_plist.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(other_py), "-P", "-m", "code_mower.worker"]}))
            os.chmod(custom_plist, 0o600)
            plist.unlink()
            bad_opt = plist.parent / "custom-corrupt.plist"
            bad_opt.write_text("corrupt", encoding="utf-8")
            with mock.patch.object(sys, "platform", "darwin"):
                # Empty PYTHONPATH followed by another env var on the next line must NOT false-match across newlines.
                empty_env_out = f"\tpath = {custom_plist}\n\tprogram = {other_py}\n\tenvironment = {{\n\t\tPYTHONPATH =>\n\t\tFOO => bar\n\t}}\n"
                self.assertIsNone(_chk(shared_py, lambda *_a, **_kw: subprocess.CompletedProcess([], 0, empty_env_out, "")))
                for py_c, rc, out, err_s, exp in (
                    (shared_py, 0, f"\tpath = {custom_plist}\n\tprogram = {shared_py}\n", "", "share the same Python environment"),
                    (shared_py, 0, f"\tpath = {custom_plist}\n\tprogram = /bin/sh\n", "", "unrecognized or unresolvable interpreter"),
                    (shared_py, 0, f"\tpath = {custom_plist}\n\tprogram = {other_py}\n\tenvironment = {{\n\t\tPATH => /usr/bin\n\t}}\n\tinherited environment = {{\n\t\tPYTHONPATH => /tmp/x\n\t}}\n", "", "sets PYTHONPATH"),
                    (shared_py, 0, f"\tpath = {custom_plist}\n", "", "unable to verify loaded LaunchAgent"),
                    (other_py, 1, "", "permission denied", "launchctl exit 1"),
                    (shared_py, 0, f"\tpath = {bad_opt}\n\tprogram = {other_py}\n", "", "unable to inspect local worker LaunchAgent plist"),
                ):
                    self.assertIn(exp, _chk(py_c, lambda *_a, _rc=rc, _o=out, _e=err_s, **_kw: subprocess.CompletedProcess([], _rc, _o, _e)) or "")
                self.assertIn("launchctl exit 1", _chk(other_py, lambda *_a, **_kw: subprocess.CompletedProcess([], 1, "", "permission denied")) or "")
                self.assertIn("unable to verify loaded LaunchAgent", _chk(other_py, lambda *_a, **_kw: (_ for _ in ()).throw(OSError("launchctl missing"))) or "")
                # Secondary gui/<uid> domain probe failure also returns fail-closed error string instead of raising.
                self.assertIn("unable to verify loaded LaunchAgent", _chk(other_py, lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 5, "", "input/output error") if len(cmd) == 3 and "/" in cmd[2] and cmd[2].count("/") == 2 else (_ for _ in ()).throw(OSError("gui probe failed"))) or "")
            bad_opt.unlink()
            for bad_key in ("PYTHONPATH", "PYTHONHOME", "__PYVENV_LAUNCHER__"):
                plist.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(shared_py), "-P", "-m", "code_mower.worker"], "EnvironmentVariables": {bad_key: "/tmp/custom"}}))
                os.chmod(plist, 0o600)
                self.assertIn(f"sets {bad_key}", _chk(other_py) or "")
            plist.write_text("corrupt", encoding="utf-8")
            with mock.patch.object(worker_service, "_load_owned_plist", side_effect=worker_service.WorkerServiceError(f"boom {SECRET_TOKEN}")):
                scrub_err = upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}, cli_python=other_py, run=not_loaded) or ""
            self.assertEqual(("boom" in scrub_err, SECRET_TOKEN in scrub_err), (True, False))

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


if __name__ == "__main__":
    unittest.main()
