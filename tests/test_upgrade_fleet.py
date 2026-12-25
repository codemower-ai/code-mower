"""Offline unit tests for `code_mower.upgrade_fleet` helpers."""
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

SECRET_TOKEN = "cmw-fleet-tok-99"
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

            # Single atomic read: mutating worker.env during/after load_worker_env cannot swap the token.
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

            # Explicit --fleet-config without URL never falls back to ambient env or default worker.env.
            for req_tok in (False, True):
                with self.assertRaisesRegex(ValueError, "cloud_gate_url is required"):
                    _conn(fleet_config=home / "fleet.json", require_worker_token=req_tok, env={"HOME": str(home), "CODE_MOWER_CLOUD_GATE_URL": "https://ambient.example.com"})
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

            # Explicit --env-file takes precedence over ambient CODE_MOWER_CLOUD_GATE_URL.
            custom_env = home / "custom.env"
            custom_env.write_text(f"CODE_MOWER_CLOUD_GATE_URL={GATE_URL}\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(custom_env, 0o600)
            conn_c = _conn(env_file=custom_env, env={"HOME": str(home), "CODE_MOWER_CLOUD_GATE_URL": "https://ambient.example.com"})
            self.assertEqual((conn_c.gate_url, conn_c.worker_token), (GATE_URL, SECRET_TOKEN))
            # Explicit token-only --env-file must NOT inherit an ambient gate URL.
            tok_only = home / "tok-only.env"
            tok_only.write_text(f"{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(tok_only, 0o600)
            with self.assertRaisesRegex(ValueError, "cloud_gate_url is required"):
                _conn(env_file=tok_only, env={"HOME": str(home), "CODE_MOWER_CLOUD_GATE_URL": "https://ambient.example.com"})
            # Explicit --env-file missing a token must NOT silently inherit ambient CODE_MOWER_WORKER_TOKEN.
            no_tok_env = home / "no-tok.env"
            no_tok_env.write_text(f"CODE_MOWER_CONTROL_PLANE_URL={GATE_URL}\n", encoding="utf-8")
            os.chmod(no_tok_env, 0o600)
            with self.assertRaises(worker.WorkerError):
                _conn(env_file=no_tok_env, env={"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN})
            # Ambient CODE_MOWER_WORKER_TOKEN unbound or bound to another URL fails closed against a selected gate.
            for amb_env in (
                {"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN},
                {"HOME": str(home), worker.CONTROL_PLANE_URL_ENV_KEY: "https://other.example.com", worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN},
            ):
                with self.assertRaisesRegex(ValueError, "ambient CODE_MOWER_WORKER_TOKEN must be bound"):
                    _conn(cloud_gate_url=GATE_URL, env=amb_env)
            # When both remote steps are skipped, connection resolution skips URL/file validation completely.
            self.assertEqual(_conn(cloud_gate_url="http://not-a-valid-gate", env_file=home / "missing.env", ssh_host="mac-mini.local", skip_cloud_gate=True, skip_worker=True), upgrade_fleet.FleetConnection(None, None, None))
            # Explicit absolute --env-file resolves without requiring HOME, and file-loaded tokens are scrubbed on URL errors.
            with mock.patch.object(worker_service, "_home", side_effect=AssertionError("no home")):
                conn_no_home = _conn(env_file=custom_env, env={}, home=None)
            self.assertEqual((conn_no_home.gate_url, conn_no_home.worker_token), (GATE_URL, SECRET_TOKEN))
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
            (home / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            shared_py.write_text("", encoding="utf-8")
            other_py = home / "other-venv" / "bin" / "python"
            other_py.parent.mkdir(parents=True)
            (home / "other-venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            other_py.symlink_to(shared_py)
            plist.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(shared_py), "-P", "-m", "code_mower.worker"]}))
            os.chmod(plist, 0o600)

            self.assertIn("share the same Python environment", upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=shared_py, run=not_loaded) or "")
            # Worker venv with include-system-site-packages=true shares its base system Python with a non-venv CLI.
            sys_py = home / "sys" / "bin" / "python"
            sys_py.parent.mkdir(parents=True)
            sys_py.write_text("", encoding="utf-8")
            (home / "venv" / "pyvenv.cfg").write_text(f"home = {sys_py.parent}\ninclude-system-site-packages = true\n", encoding="utf-8")
            self.assertIn("share the same Python environment", upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=sys_py, run=not_loaded) or "")
            (home / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            # Sibling unrelated plist matching prefix does not trigger false failure.
            sibling = plist.parent / f"{worker_service.LAUNCHAGENT_LABEL}.helper.plist"
            sibling.write_bytes(plistlib.dumps({"Label": f"{worker_service.LAUNCHAGENT_LABEL}.helper", "ProgramArguments": ["/bin/true"]}))
            os.chmod(sibling, 0o600)
            self.assertIsNone(upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=other_py, run=not_loaded))
            sibling.unlink()
            # Custom on-disk plist pointing to other_py still fails closed if loaded launchctl program uses shared_py or an unrecognized shell wrapper.
            custom_plist = home / "outside-worker.plist"
            custom_plist.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(other_py), "-P", "-m", "code_mower.worker"]}))
            os.chmod(custom_plist, 0o600)
            plist.unlink()
            loaded_run = lambda *_a, **_kw: subprocess.CompletedProcess([], 0, f"\tpath = {custom_plist}\n\tprogram = {shared_py}\n", "")  # noqa: E731
            shell_run = lambda *_a, **_kw: subprocess.CompletedProcess([], 0, f"\tpath = {custom_plist}\n\tprogram = /bin/sh\n", "")  # noqa: E731
            no_prog_run = lambda *_a, **_kw: subprocess.CompletedProcess([], 0, f"\tpath = {custom_plist}\n", "")  # noqa: E731
            err_run = lambda *_a, **_kw: subprocess.CompletedProcess([], 1, "", "permission denied")  # noqa: E731
            with mock.patch.object(sys, "platform", "darwin"):
                self.assertIn("share the same Python environment", upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=shared_py, run=loaded_run) or "")
                self.assertIn("unrecognized or unresolvable interpreter", upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=shared_py, run=shell_run) or "")
                self.assertIn("unable to verify loaded LaunchAgent", upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=shared_py, run=no_prog_run) or "")
                self.assertIn("launchctl exit 1", upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=other_py, run=err_run) or "")
            # Corrupt optional plist skipped in directory scan still fails closed if reported as loaded by launchctl.
            bad_opt = plist.parent / "custom-corrupt.plist"
            bad_opt.write_text("corrupt", encoding="utf-8")
            bad_opt_run = lambda *_a, **_kw: subprocess.CompletedProcess([], 0, f"\tpath = {bad_opt}\n\tprogram = {other_py}\n", "")  # noqa: E731
            with mock.patch.object(sys, "platform", "darwin"):
                self.assertIn("unable to inspect local worker LaunchAgent plist", upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=shared_py, run=bad_opt_run) or "")
            bad_opt.unlink()
            plist.write_text("corrupt", encoding="utf-8")
            self.assertIn("unable to inspect local worker LaunchAgent plist", upgrade_fleet.shared_local_worker_venv_error(home=home, env={"HOME": str(home)}, cli_python=other_py, run=not_loaded) or "")

    def test_verify_control_plane_readyz_convergence_and_timeout(self) -> None:
        now = [0.0]
        resps: list[object] = [(503, b"", None), http.client.BadStatusLine("bad"), (200, _readyz("3.1.0"), None), (200, _readyz("3.2.0"), None)]
        it = iter(resps)

        def _seq_get(*_a: object) -> tuple[int | None, bytes, str | None]:
            item = next(it)
            if isinstance(item, BaseException):
                raise item
            return item  # type: ignore[return-value]

        ok = upgrade_fleet.verify_control_plane_readyz(
            f"{GATE_URL}/", target_version="3.2.0", timeout_seconds=10.0, poll_interval=1.0,
            http_get=_seq_get, sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0],
        )
        self.assertEqual((ok["ok"], ok["version"], ok["polls"]), (True, "3.2.0", 4))

        # Slow response arriving past deadline fails closed rather than succeeding past timeout.
        t_late = [0.0]

        def _slow_get(*_a: object) -> tuple[int, bytes, None]:
            t_late[0] += 5.0
            return (200, _readyz("3.2.0"), None)

        late = upgrade_fleet.verify_control_plane_readyz(
            GATE_URL, target_version="3.2.0", timeout_seconds=3.0, poll_interval=1.0,
            http_get=_slow_get, sleep=lambda s: t_late.__setitem__(0, t_late[0] + s), monotonic=lambda: t_late[0],
        )
        self.assertEqual((late["ok"], "timed out" in late["error"], "docker/gate.Dockerfile" in late["remediation"]), (False, True, True))
        # Excessively nested, duplicate-key, or NaN JSON returns an invalid payload error instead of succeeding/crashing.
        dup_json = f'{{"schema":"{doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA}","status":"ok","version":"3.1.0","version":"3.2.0"}}'.encode()
        nan_json = f'{{"schema":"{doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA}","status":"ok","version":"3.2.0","x":NaN}}'.encode()
        for raw_bad in ((b"[" * 2000) + (b"]" * 2000), dup_json, nan_json):
            t_bad = [0.0]
            bad_json = upgrade_fleet.verify_control_plane_readyz(GATE_URL, target_version="3.2.0", timeout_seconds=1.0, poll_interval=1.0, http_get=lambda *_a, _b=raw_bad: (200, _b, None), sleep=lambda s, _t=t_bad: _t.__setitem__(0, _t[0] + s), monotonic=lambda _t=t_bad: _t[0])
            self.assertEqual((bad_json["ok"], "invalid Cloud Gate health payload" in bad_json["error"]), (False, True))


if __name__ == "__main__":
    unittest.main()
