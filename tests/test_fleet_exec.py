"""Unit tests for `code_mower.fleet_exec` shared helpers and legacy `runners.py` removal."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import fleet_exec  # noqa: E402

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "code_mower"

_ACTIVE_FLEET_MODULES = (
    "app_create",
    "doctor_fleet",
    "fleet_exec",
    "fleet_gh_api",
    "fleet_health_checks",
    "fleet_heartbeat",
    "fleet_thin_upgrade",
    "self_update",
    "upgrade_fleet",
    "worker_service",
    "worker_upgrade",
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
    def test_legacy_runners_module_removed_and_never_imported(self) -> None:
        self.assertFalse((SRC_ROOT / "runners.py").exists(), "src/code_mower/runners.py must be deleted")
        for py_path in sorted(SRC_ROOT.rglob("*.py")):
            rel = py_path.relative_to(SRC_ROOT).as_posix()
            tree = ast.parse(py_path.read_text(encoding="utf-8"), rel)
            all_stmts = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
            self.assertFalse(_imports_runners(all_stmts), f"{rel} must not import code_mower.runners")
        code = f"import importlib, sys; [importlib.import_module('code_mower.' + m) for m in {_ACTIVE_FLEET_MODULES!r}]; assert 'code_mower.runners' not in sys.modules"
        proc = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(SRC_ROOT.parent)}, capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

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

    def test_run_provider_smoke_local_and_remote_worker_ssh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)

            def fake_local(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if argv[0] == "claude":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "ok", "is_error": False}), "")
                if argv[0] == "codex":
                    return subprocess.CompletedProcess(argv, 0, "codex 0.25.0\n" if argv[1] == "--version" else "ok\n", "")
                raise AssertionError(f"unexpected smoke argv: {argv}")

            local_rep = fleet_exec.run_provider_smoke(providers="claude,codex", timeout=15.0, home=home, env={"PATH": "/usr/bin:/bin", "HOME": str(home)}, run=fake_local)
            self.assertEqual((local_rep["ok"], local_rep["status"], local_rep["summary"], [c["provider"] for c in local_rep["checks"]]), (True, "ok", {"total": 2, "passed": 2, "failed": 0}, ["claude", "codex"]))
            ssh_calls: list[list[str]] = []

            def fake_ssh(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                ssh_calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"action": "smoke", "ok": True, "status": "ok", "checks": [{"provider": "codex", "ok": True, "status": "ok"}], "summary": {"total": 1, "passed": 1, "failed": 0}}), "")

            rem_rep = fleet_exec.run_provider_smoke(host="worker.example.internal", providers="codex", timeout=20.0, run=fake_ssh)
            self.assertTrue(rem_rep["ok"] and rem_rep["host"] == "worker.example.internal" and ssh_calls and "worker smoke" in ssh_calls[0][-1])


if __name__ == "__main__":
    unittest.main()
