"""Tests for execution-capable read-only audit sandbox helpers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from code_mower.execution_sandbox import (
    SANDBOX_HEALTH_SCHEMA,
    ExecutionSandboxError,
    build_sandbox_env,
    render_sandbox_dockerfile_snippet,
    verify_readonly_sandbox,
)
from code_mower.package_manifest import PACKAGE_FILES

ROOT = Path(__file__).resolve().parents[1]


def _make_fake_venv(venv_dir: Path) -> Path:
    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(parents=True)
    os.symlink(sys.executable, bin_dir / "python")
    return venv_dir


class ExecutionSandboxTests(unittest.TestCase):
    def test_strict_env_allowlist_strips_credentials_and_sets_offline_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            worktree, extra_bin, tmp_root = base / "worktree", base / "extra-bin", base / "tmp-root"
            for d in (worktree, extra_bin, tmp_root):
                d.mkdir()
            venv = _make_fake_venv(base / "audit-venv")
            secret_env = {
                "GITHUB_TOKEN": "tok-gh", "GH_TOKEN": "tok-cli", "ANTHROPIC_API_KEY": "tok-ant",
                "OPENAI_API_KEY": "tok-oai", "SSH_AUTH_SOCK": "/tmp/agent.sock",
                "AWS_SECRET_ACCESS_KEY": "tok-aws", "AWS_ACCESS_KEY_ID": "key-aws",
                "PATH": "/untrusted/bin:/usr/bin", "LANG": "en_US.UTF-8",
                "LC_ALL": "C.UTF-8", "TZ": "UTC", "TERM": "xterm-256color",
            }
            with mock.patch.dict(os.environ, secret_env, clear=True):
                plan = build_sandbox_env(worktree, readonly_venv=venv, tmp_root=tmp_root, extra_bin_dirs=[extra_bin])
            try:
                for forbidden in (
                    "GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                    "SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID",
                ):
                    self.assertNotIn(forbidden, plan.env)
                for key, value in {
                    "LANG": "en_US.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC", "TERM": "xterm-256color",
                    "VIRTUAL_ENV": str(venv), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
                    "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "UV_OFFLINE": "1",
                    "npm_config_offline": "true", "TMPDIR": str(plan.tmp_dir), "TEMP": str(plan.tmp_dir),
                    "TMP": str(plan.tmp_dir), "HOME": str(plan.home_dir),
                }.items():
                    self.assertEqual(plan.env[key], value)
                path_entries = plan.env["PATH"].split(os.pathsep)
                self.assertEqual(path_entries[:2], [str(venv / "bin"), str(extra_bin)])
                self.assertNotIn("/untrusted/bin", path_entries)
                self.assertEqual(list(plan.home_dir.iterdir()), [])
                for isolated in (
                    plan.run_root, plan.tmp_dir, plan.home_dir, Path(plan.env["PYTEST_DEBUG_TEMPROOT"]),
                    Path(plan.env["RUFF_CACHE_DIR"]), Path(plan.env["MYPY_CACHE_DIR"]),
                ):
                    self.assertEqual(stat.S_IMODE(os.lstat(isolated).st_mode), 0o700)
                    self.assertFalse(isolated.is_relative_to(worktree))
            finally:
                plan.cleanup()
            self.assertFalse(plan.run_root.exists())

    def test_allow_network_omits_offline_package_manager_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            worktree = base / "wt"
            worktree.mkdir()
            plan = build_sandbox_env(worktree, tmp_root=base, allow_network=True, source_env={})
            try:
                self.assertEqual(plan.env["PYTHONDONTWRITEBYTECODE"], "1")
                for key in ("PIP_NO_INDEX", "UV_OFFLINE", "npm_config_offline", "VIRTUAL_ENV"):
                    self.assertNotIn(key, plan.env)
            finally:
                plan.cleanup()

    def test_rejects_symlinks_traversal_and_worktree_containment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            worktree, tmp_dir, inside_tmp = base / "wt", base / "tmp", base / "wt" / "tmp-inside"
            for d in (worktree, tmp_dir, inside_tmp):
                d.mkdir(parents=True)
            venv, inside_venv = _make_fake_venv(base / "venv"), _make_fake_venv(worktree / "venv-inside")
            links = {"wt": worktree, "venv": venv, "tmp": tmp_dir, "parent": base}
            for name, target in links.items():
                (base / f"{name}-link").symlink_to(target)
            bad_venv_bin = base / "bad-venv"
            bad_venv_bin.mkdir()
            (bad_venv_bin / "bin").symlink_to(venv / "bin")
            for fn in (
                lambda: build_sandbox_env(base / "wt-link", tmp_root=tmp_dir),
                lambda: build_sandbox_env(worktree, readonly_venv=base / "venv-link", tmp_root=tmp_dir),
                lambda: build_sandbox_env(worktree, readonly_venv=bad_venv_bin, tmp_root=tmp_dir),
                lambda: build_sandbox_env(worktree, readonly_venv=venv, tmp_root=base / "tmp-link"),
                lambda: build_sandbox_env(base / "parent-link" / "wt", tmp_root=tmp_dir),
                lambda: build_sandbox_env(Path("relative/wt"), tmp_root=tmp_dir),
                lambda: build_sandbox_env(worktree / ".." / "wt", tmp_root=tmp_dir),
                lambda: build_sandbox_env(worktree, tmp_root=inside_tmp),
                lambda: build_sandbox_env(worktree, readonly_venv=inside_venv, tmp_root=tmp_dir),
            ):
                with self.assertRaises(ExecutionSandboxError):
                    fn()

    def test_verify_readonly_sandbox_reports_healthy_missing_world_writable_and_old_python(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            venv = _make_fake_venv(base / "healthy-venv")

            healthy = verify_readonly_sandbox(venv)
            self.assertEqual(healthy.schema, SANDBOX_HEALTH_SCHEMA)
            self.assertTrue(healthy.healthy, healthy.issues)
            self.assertTrue(healthy.python_version_ok and healthy.readonly_permissions_ok and healthy.unittest_available)
            self.assertEqual(healthy.to_dict()["schema"], SANDBOX_HEALTH_SCHEMA)

            missing = verify_readonly_sandbox(base / "does-not-exist")
            self.assertFalse(missing.healthy)
            self.assertTrue(missing.issues)

            sub = venv / "lib"
            sub.mkdir()
            os.chmod(sub, 0o777)
            try:
                with mock.patch("code_mower.execution_sandbox.subprocess.run") as run_mock:
                    writable = verify_readonly_sandbox(venv)
                run_mock.assert_not_called()
                self.assertFalse(writable.healthy)
                self.assertFalse(writable.readonly_permissions_ok)
                self.assertTrue(any("world-writable" in item for item in writable.issues))
            finally:
                os.chmod(sub, 0o755)

            old_probe = subprocess.CompletedProcess(
                ["python"], 0, stdout=json.dumps({"version": [3, 11, 9], "pytest": True, "unittest": True}), stderr=""
            )
            with mock.patch("code_mower.execution_sandbox.subprocess.run", return_value=old_probe):
                old_report = verify_readonly_sandbox(venv)
            self.assertFalse(old_report.healthy)
            self.assertFalse(old_report.python_version_ok)
            self.assertEqual(old_report.python_version, "3.11.9")

    def test_render_sandbox_dockerfile_snippet_validation_and_injection_rejection(self) -> None:
        py_only = render_sandbox_dockerfile_snippet(python_version="3.12")
        self.assertIn("FROM python:3.12-slim-bookworm AS audit-sandbox", py_only)
        self.assertIn("chmod -R a-w /opt/audit-venv", py_only)
        self.assertIn("USER ${CODE_MOWER_UID}:${CODE_MOWER_GID}", py_only)
        self.assertNotIn("node-toolchain", py_only)

        with_node = render_sandbox_dockerfile_snippet(python_version="3.14", node_major=22)
        self.assertIn("FROM node:22-bookworm-slim AS node-toolchain", with_node)
        self.assertIn("FROM python:3.14-slim-bookworm AS audit-sandbox", with_node)
        self.assertIn("npm_config_offline=true", with_node)

        for bad_py in ("3.11", "3.12\nRUN bad", "3.12; rm -rf /", "", 312):
            with self.assertRaises(ExecutionSandboxError):
                render_sandbox_dockerfile_snippet(python_version=bad_py)  # type: ignore[arg-type]
        for bad_node in (18, 24, "20", True):
            with self.assertRaises(ExecutionSandboxError):
                render_sandbox_dockerfile_snippet(node_major=bad_node)  # type: ignore[arg-type]

    def test_execution_sandbox_registered_in_package_manifest(self) -> None:
        targets = {target for _, target, _ in PACKAGE_FILES}
        committed = json.loads((ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8"))
        written = {entry["target"] for entry in committed["files_written"]}
        for path in ("src/code_mower/execution_sandbox.py", "docs/execution-sandbox.md"):
            self.assertIn(path, targets)
            self.assertIn(path, written)


if __name__ == "__main__":
    unittest.main()
