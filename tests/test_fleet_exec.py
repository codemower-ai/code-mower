"""Unit tests for `code_mower.fleet_exec` shared helpers and runner decoupling."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import fleet_exec, runners, self_update  # noqa: E402

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "code_mower"

_REEXPORTED_SYMBOLS = (
    "DEFAULT_SMOKE_TIMEOUT",
    "MAX_ENV_FILE_BYTES",
    "MAX_LOCAL_UPGRADE_SECONDS",
    "MAX_SMOKE_TIMEOUT",
    "REMOTE_UPGRADE_SSH_TIMEOUT",
    "RunFn",
    "RunnerError",
    "SMOKE_PROVIDERS",
    "SSH_TIMEOUT",
    "VERIFY_TIMEOUT",
    "_AUTH_ERROR_RE",
    "_CLAUDE_SMOKE_ARGV",
    "_CLAUDE_SMOKE_PROBE_CFG",
    "_CLI_VERSION_RE",
    "_CODEX_SMOKE_ARGV",
    "_HOST_RE",
    "_NAME_RE",
    "_REAL_SUBPROCESS_RUN",
    "_REMOTE_SSH_EXEC_SH",
    "_REPO_RE",
    "_SMOKE_BASE_ENV_KEYS",
    "_SMOKE_PROVIDER_ENV_KEYS",
    "_STRICT_ENV_KEY_RE",
    "_UNICODE_LINE_SEPS",
    "_atomic_write_secret_env",
    "_build_remote_ssh_command",
    "_codex_stdout_is_ok",
    "_decode_env_text",
    "_env_stat_sig",
    "_exec_smoke_cmd",
    "_expand_path",
    "_is_auth_error_text",
    "_load_plist",
    "_load_plist_checked",
    "_lstat",
    "_open_safe_dir",
    "_parse_strict_shared_env",
    "_probe_python_version",
    "_probe_python_version_checked",
    "_read_regular_env_bytes",
    "_resolve_home",
    "_run_isolated_subprocess",
    "_run_proc",
    "_run_ssh_json",
    "_run_with_smoke_tmp",
    "_runner_env_lock",
    "_smoke_allowlisted_env",
    "_smoke_check_claude",
    "_smoke_check_codex",
    "_smoke_result",
    "_venv_has_dist_info",
    "_venv_lock_path",
    "_venv_upgrade_lock",
    "validate_host",
    "validate_repo",
    "validate_smoke_providers",
    "validate_smoke_timeout",
)

_NO_RUNNERS_IMPORT_MODULES = (
    "app_create.py",
    "fleet_exec.py",
    "fleet_gh_api.py",
    "fleet_health_checks.py",
    "fleet_thin_upgrade.py",
    "upgrade_fleet.py",
    "worker_service.py",
    "worker_upgrade.py",
)

_NO_TOP_LEVEL_RUNNERS_IMPORT_MODULES = (
    "doctor_fleet.py",
    "fleet_heartbeat.py",
    "self_update.py",
)


def _imports_runners(nodes: list[ast.stmt]) -> bool:
    for node in nodes:
        if isinstance(node, ast.Import):
            if any(a.name == "runners" or a.name.endswith(".runners") for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "runners" or mod.endswith(".runners") or any(a.name == "runners" for a in node.names):
                return True
    return False


class FleetExecTests(unittest.TestCase):
    def test_runners_reexports_exact_fleet_exec_symbols(self) -> None:
        for name in _REEXPORTED_SYMBOLS:
            self.assertIs(getattr(runners, name), getattr(fleet_exec, name), f"identity mismatch for {name}")

    def test_validators_path_expansion_and_venv_lock(self) -> None:
        self.assertEqual(fleet_exec.validate_host("user@worker-1.example.com"), "user@worker-1.example.com")
        self.assertEqual(fleet_exec.validate_repo("owner/demo-repo"), "owner/demo-repo")
        self.assertEqual(fleet_exec.validate_smoke_providers("codex,claude"), ["codex", "claude"])
        self.assertEqual(fleet_exec.validate_smoke_timeout(30), 30.0)
        for bad_host in ("", "-bad", "a..b", "bad host", "a@b@c"):
            with self.assertRaises(fleet_exec.RunnerError):
                fleet_exec.validate_host(bad_host)
        for bad_repo in ("", "owner", "owner/..", "owner/a/b"):
            with self.assertRaises(fleet_exec.RunnerError):
                fleet_exec.validate_repo(bad_repo)
        with self.assertRaises(fleet_exec.RunnerError):
            fleet_exec.validate_smoke_providers("unknown")
        for bad_timeout in (True, 0, -1, float("inf"), fleet_exec.MAX_SMOKE_TIMEOUT + 1):
            with self.assertRaises(fleet_exec.RunnerError):
                fleet_exec.validate_smoke_timeout(bad_timeout)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(fleet_exec._expand_path("~/sub", home=home), home / "sub")
            venv = home / "venv"
            venv.mkdir()
            with fleet_exec._venv_upgrade_lock(venv, timeout_seconds=5.0):
                self.assertTrue(fleet_exec._venv_lock_path(venv).is_file())

    def test_active_fleet_modules_decoupled_from_runners(self) -> None:
        """Guard direct and transitive decoupling of active fleet/worker modules from runners.py."""
        for rel in _NO_RUNNERS_IMPORT_MODULES:
            tree = ast.parse((SRC_ROOT / rel).read_text(encoding="utf-8"), rel)
            all_stmts = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
            self.assertFalse(_imports_runners(all_stmts), f"{rel} must not import code_mower.runners")
        for rel in _NO_TOP_LEVEL_RUNNERS_IMPORT_MODULES:
            tree = ast.parse((SRC_ROOT / rel).read_text(encoding="utf-8"), rel)
            self.assertFalse(_imports_runners(tree.body), f"{rel} must not import code_mower.runners at module top level")
        mods = [Path(m).stem for m in (*_NO_RUNNERS_IMPORT_MODULES, *_NO_TOP_LEVEL_RUNNERS_IMPORT_MODULES)]
        code = f"import importlib, sys; [importlib.import_module('code_mower.' + m) for m in {mods!r}]; assert 'code_mower.runners' not in sys.modules, 'transitively loaded code_mower.runners'"
        proc = subprocess.run([sys.executable, "-c", code], env={**__import__("os").environ, "PYTHONPATH": str(SRC_ROOT.parent)}, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_self_update_preloads_runners_before_install_for_legacy_stages(self) -> None:
        import code_mower

        orig_mod, orig_attr = sys.modules.get("code_mower.runners"), getattr(code_mower, "runners", None)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            pip_info = self_update.InstallInfo("pip", sys.executable, "pip")
            payload = json.dumps({"info": {"version": "4.0.0"}, "releases": {"4.0.0": [{"yanked": False, "packagetype": "bdist_wheel", "filename": "code_mower-4.0.0-py3-none-any.whl", "url": "https://files.pythonhosted.org/code_mower-4.0.0-py3-none-any.whl"}]}}).encode()
            pypi_resp = mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: False, read=lambda *_a: payload)
            seen_loaded: list[bool] = []

            def _fake_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if "install" in argv:
                    seen_loaded.append("code_mower.runners" in sys.modules)
                return subprocess.CompletedProcess(argv, 0, "code-mower 4.0.0\n", "")

            sys.modules.pop("code_mower.runners", None)
            if hasattr(code_mower, "runners"):
                delattr(code_mower, "runners")
            try:
                with mock.patch.object(self_update, "_cli_venv_root", return_value=None):
                    rep = self_update.run_self_update(
                        version="4.0.0", current_version="3.9.0", skip_runner_venv=False,
                        install_info=pip_info, opener=lambda *_a, **_kw: pypi_resp, verify_simple_index=False,
                        run=_fake_run, env={"HOME": str(home)}, home=home,
                    )
            finally:
                if orig_mod is not None:
                    sys.modules["code_mower.runners"] = orig_mod
                if orig_attr is not None:
                    code_mower.runners = orig_attr
            self.assertTrue(rep["ok"] and seen_loaded == [True])


if __name__ == "__main__":
    unittest.main()
