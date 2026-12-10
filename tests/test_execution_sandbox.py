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

from code_mower import execution_sandbox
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
    (venv_dir / "bin").mkdir(parents=True)
    os.symlink(sys.executable, venv_dir / "bin" / "python")
    pkg_dir = venv_dir / "lib" / "python3.12" / "site-packages"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "pkg.py").write_text("x = 1\n", encoding="utf-8")
    return venv_dir


def _mock_stat_result(
    venv_root: Path, *, uid: int = 0, target_mode: int = 0o755, target_uid: int = 0,
    overrides: dict[str, tuple[int, int]] | None = None,
):
    real_stat, ov, resolved = execution_sandbox._stat_result, overrides or {}, venv_root.resolve()

    def _fake(path: Path, *, follow: bool = False) -> os.stat_result | None:
        if (st := real_stat(path, follow=follow)) is None:
            return None
        try:
            rel = str(path.relative_to(resolved) if path.is_symlink() else path.resolve().relative_to(resolved))
        except ValueError:
            rel = None
        if not follow and stat.S_ISLNK(st.st_mode):
            mode, owner = stat.S_IFLNK | 0o777, uid
        elif follow and path.is_symlink():
            mode, owner = stat.S_IFREG | target_mode, target_uid
        elif rel is not None:
            perm, owner = ov.get(rel, (0o555 if stat.S_ISDIR(st.st_mode) else 0o444, uid))
            mode = stat.S_IFMT(st.st_mode) | perm
        else:
            return st
        return os.stat_result((mode, st.st_ino, st.st_dev, st.st_nlink, owner, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

    return _fake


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
                for forbidden in ("GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID"):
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
                for isolated in (plan.run_root, plan.tmp_dir, plan.home_dir, Path(plan.env["PYTEST_DEBUG_TEMPROOT"]), Path(plan.env["RUFF_CACHE_DIR"]), Path(plan.env["MYPY_CACHE_DIR"])):
                    self.assertEqual(stat.S_IMODE(os.lstat(isolated).st_mode), 0o700)
                    self.assertFalse(isolated.is_relative_to(worktree))
            finally:
                plan.cleanup()
            self.assertFalse(plan.run_root.exists())

    def test_allow_network_omits_offline_package_manager_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (worktree := base / "wt").mkdir()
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
            for name, target in {"wt": worktree, "venv": venv, "tmp": tmp_dir, "parent": base}.items():
                (base / f"{name}-link").symlink_to(target)
            (bad_venv_bin := base / "bad-venv").mkdir()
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

    def test_verify_readonly_sandbox_permissions_ownership_and_probe_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            venv = _make_fake_venv(base / "audit-venv")
            euid = os.geteuid() if hasattr(os, "geteuid") else 10001
            real_run, seen_argv = subprocess.run, []

            # Unmocked writable/same-UID temp venv fails closed without running probe
            with mock.patch("code_mower.execution_sandbox.subprocess.run") as unmocked_run:
                raw_report = verify_readonly_sandbox(venv)
            unmocked_run.assert_not_called()
            self.assertFalse(raw_report.healthy or raw_report.readonly_permissions_ok)

            # Healthy root-owned a-w venv with symlink bin/python (Linux 0o777 symlink lstat)
            def _capture_run(cmd, *args, **kwargs):
                seen_argv.append(list(cmd))
                return real_run(cmd, *args, **kwargs)

            with (
                mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(venv, uid=0, target_mode=0o755, target_uid=0)),
                mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False),
                mock.patch("code_mower.execution_sandbox.subprocess.run", side_effect=_capture_run),
            ):
                healthy = verify_readonly_sandbox(venv)
            self.assertEqual(healthy.schema, SANDBOX_HEALTH_SCHEMA)
            self.assertTrue(healthy.healthy and healthy.python_version_ok and healthy.readonly_permissions_ok and healthy.unittest_available, healthy.issues)
            self.assertEqual(healthy.to_dict()["schema"], SANDBOX_HEALTH_SCHEMA)
            self.assertEqual(seen_argv[0][1:3], ["-I", "-B"])
            self.assertFalse(verify_readonly_sandbox(base / "does-not-exist").healthy)

            pkg_rel = "lib/python3.12/site-packages/pkg.py"
            for label, fake_stat, expected_msg in (
                ("owner-writable site-packages file", _mock_stat_result(venv, uid=0, overrides={pkg_rel: (0o644, 0)}), "writable file"),
                ("group-writable dir", _mock_stat_result(venv, uid=0, overrides={"lib": (0o575, 0)}), "writable directory"),
                ("world-writable file", _mock_stat_result(venv, uid=0, overrides={pkg_rel: (0o446, 0)}), "writable file"),
                ("same-uid ownership", _mock_stat_result(venv, uid=euid), "owned by current user"),
                ("writable symlink target", _mock_stat_result(venv, uid=0, target_mode=0o777, target_uid=0), "writable symlink target"),
            ):
                with self.subTest(case=label):
                    with mock.patch.object(execution_sandbox, "_stat_result", fake_stat), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.subprocess.run") as run_mock:
                        report = verify_readonly_sandbox(venv)
                    run_mock.assert_not_called()
                    self.assertFalse(report.healthy or report.readonly_permissions_ok)
                    self.assertTrue(any(expected_msg in issue for issue in report.issues), report.issues)

            old_probe = subprocess.CompletedProcess(["python"], 0, stdout=json.dumps({"version": [3, 11, 9], "pytest": True, "unittest": True}), stderr="")
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(venv, uid=0)), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.subprocess.run", return_value=old_probe):
                old_report = verify_readonly_sandbox(venv)
            self.assertFalse(old_report.healthy or old_report.python_version_ok)
            self.assertEqual(old_report.python_version, "3.11.9")

    def test_render_sandbox_dockerfile_snippet_validation_and_injection_rejection(self) -> None:
        py_only = render_sandbox_dockerfile_snippet(python_version="3.12", requirements_file="deps/audit.txt")
        self.assertIn("FROM python:3.12-slim-bookworm AS audit-sandbox", py_only)
        self.assertIn("COPY deps/audit.txt /tmp/requirements-audit.txt", py_only)
        self.assertIn("uv pip compile pyproject.toml --extra test -o deps/audit.txt", py_only)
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
        for bad_req in ("req.txt\nRUN bad", "../escape.txt", "/etc/passwd", ".", "req file.txt", ""):
            with self.assertRaises(ExecutionSandboxError):
                render_sandbox_dockerfile_snippet(requirements_file=bad_req)

    def test_execution_sandbox_registered_in_package_manifest(self) -> None:
        targets = {target for _, target, _ in PACKAGE_FILES}
        written = {entry["target"] for entry in json.loads((ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8"))["files_written"]}
        for path in ("src/code_mower/execution_sandbox.py", "docs/execution-sandbox.md"):
            self.assertIn(path, targets)
            self.assertIn(path, written)


if __name__ == "__main__":
    unittest.main()
