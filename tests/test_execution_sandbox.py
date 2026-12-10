"""Tests for execution-capable read-only audit sandbox helpers."""
from __future__ import annotations

from contextlib import nullcontext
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


def _make_fake_venv(venv_dir: Path, *, base_home: Path | None = None, python_target: Path | None = None, py_version: str = "3.12.10") -> Path:
    (venv_dir / "bin").mkdir(parents=True)
    target = python_target or (base_home / "python3" if base_home is not None and (base_home / "python3").exists() else Path(sys.executable))
    os.symlink(target, venv_dir / "bin" / "python")
    (pkg_dir := venv_dir / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
    (pkg_dir / "pkg.py").write_text("x = 1\n", encoding="utf-8")
    if base_home is not None:
        (venv_dir / "pyvenv.cfg").write_text(f"home = {base_home}\nversion = {py_version}\n", encoding="utf-8")
    return venv_dir


def _mock_stat_result(
    venv_root: Path, *, uid: int = 0, target_mode: int = 0o755, target_uid: int = 0,
    overrides: dict[str, tuple[int, int]] | None = None, dev_overrides: dict[str, int] | None = None,
    parent_overrides: dict[Path, tuple[int, int]] | None = None, external_root: Path | None = None,
):
    real_stat, ov, dev_ov, par_ov = execution_sandbox._stat_result, overrides or {}, dev_overrides or {}, parent_overrides or {}
    resolved = venv_root.resolve()
    ancestors = set(resolved.parents) | set(Path(sys.executable).resolve().parents)
    ext_root = external_root.resolve() if external_root is not None else None
    if ext_root is not None:
        ancestors |= set(ext_root.parents)

    def _fake(path: Path, *, follow: bool = False) -> os.stat_result | None:
        if (st := real_stat(path, follow=follow)) is None:
            return None
        try:
            rel = str(path.relative_to(resolved) if path.is_symlink() else path.resolve().relative_to(resolved))
        except ValueError:
            rel = None
        dev = dev_ov.get(rel, st.st_dev) if rel is not None else st.st_dev
        if not follow and stat.S_ISLNK(st.st_mode):
            mode, owner = stat.S_IFLNK | 0o777, uid
        elif follow and path.is_symlink():
            mode, owner = (stat.S_IFDIR | 0o755, target_uid) if stat.S_ISDIR(st.st_mode) else (stat.S_IFREG | target_mode, target_uid)
        elif rel is not None:
            perm, owner = ov.get(rel, (0o555 if stat.S_ISDIR(st.st_mode) else 0o444, uid))
            mode = stat.S_IFMT(st.st_mode) | perm
        elif ext_root is not None and (path == ext_root or path.is_relative_to(ext_root)):
            perm, owner = par_ov.get(path, (0o755 if stat.S_ISDIR(st.st_mode) else 0o644, 0))
            mode = stat.S_IFMT(st.st_mode) | perm
        elif path in ancestors:
            perm, owner = par_ov.get(path, (0o755, 0))
            mode = stat.S_IFMT(st.st_mode) | perm
        else:
            return st
        return os.stat_result((mode, st.st_ino, dev, st.st_nlink, owner, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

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
                "GITHUB_TOKEN": "tok-gh", "GH_TOKEN": "tok-cli", "ANTHROPIC_API_KEY": "tok-ant", "OPENAI_API_KEY": "tok-oai",
                "SSH_AUTH_SOCK": "/tmp/agent.sock", "AWS_SECRET_ACCESS_KEY": "tok-aws", "AWS_ACCESS_KEY_ID": "key-aws",
                "PATH": "/untrusted/bin:/usr/bin", "LANG": "en_US.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC", "TERM": "xterm-256color",
            }
            with mock.patch.dict(os.environ, secret_env, clear=True):
                plan = build_sandbox_env(worktree, readonly_venv=venv, tmp_root=tmp_root, extra_bin_dirs=[extra_bin])
            try:
                for forbidden in ("GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID"):
                    self.assertNotIn(forbidden, plan.env)
                for key, value in {
                    "LANG": "en_US.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC", "TERM": "xterm-256color",
                    "VIRTUAL_ENV": str(venv), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PIP_NO_INDEX": "1",
                    "PIP_DISABLE_PIP_VERSION_CHECK": "1", "UV_OFFLINE": "1", "npm_config_offline": "true",
                    "PYTEST_ADDOPTS": "-p no:cacheprovider",
                    "TMPDIR": str(plan.tmp_dir), "TEMP": str(plan.tmp_dir), "TMP": str(plan.tmp_dir), "HOME": str(plan.home_dir),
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
            (colon_bin := base / f"bin{os.pathsep}injected").mkdir()
            colon_venv = _make_fake_venv(base / f"venv{os.pathsep}injected")
            for args in (
                (base / "wt-link", None, tmp_dir, ()), (worktree, base / "venv-link", tmp_dir, ()),
                (worktree, bad_venv_bin, tmp_dir, ()), (worktree, venv, base / "tmp-link", ()),
                (base / "parent-link" / "wt", None, tmp_dir, ()), (Path("relative/wt"), None, tmp_dir, ()),
                (worktree / ".." / "wt", None, tmp_dir, ()), (worktree, None, inside_tmp, ()),
                (worktree, inside_venv, tmp_dir, ()), (worktree, colon_venv, tmp_dir, ()),
                (worktree, None, tmp_dir, (colon_bin,)),
            ):
                with self.assertRaises(ExecutionSandboxError):
                    build_sandbox_env(args[0], readonly_venv=args[1], tmp_root=args[2], extra_bin_dirs=args[3])

    def test_verify_readonly_sandbox_permissions_ownership_and_probe_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            host_mm = f"{sys.version_info[0]}.{sys.version_info[1]}"
            host_ver = f"{host_mm}.{sys.version_info[2]}"
            (default_base := base / "sys-py" / "bin").mkdir(parents=True)
            (default_base / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
            (real_bin := base / "sys-py" / "real-bin").mkdir(parents=True)
            (real_py := real_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
            (sys_stdlib := base / "sys-py" / "lib" / f"python{host_mm}").mkdir(parents=True)
            (sys_stdlib / "site.py").write_text("# stdlib\n", encoding="utf-8")
            (sys_stdlib / "os.py").write_text("# stdlib\n", encoding="utf-8")
            venv = _make_fake_venv(base / "audit-venv", base_home=default_base, python_target=real_py, py_version=host_ver)
            real_run, seen_argv = subprocess.run, []

            def _ro_access(writable_paths: set[Path] = frozenset()):
                return lambda p, mode, **_kw: True if mode == os.X_OK else (Path(p) in writable_paths if mode == os.W_OK else False)

            def _run_verify(fake_stat, *, euid: int = 1000, run_patch=None, walk_patch=None, ro_mount=False, writable_paths: set[Path] = frozenset()):
                ro_patch = mock.patch.object(execution_sandbox, "_is_readonly_mount", side_effect=ro_mount) if callable(ro_mount) else mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=ro_mount)
                with mock.patch.object(execution_sandbox, "_stat_result", fake_stat), ro_patch, mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=euid, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access(writable_paths)), mock.patch("code_mower.execution_sandbox.os.walk", side_effect=walk_patch) if walk_patch else nullcontext(), mock.patch("code_mower.execution_sandbox.subprocess.run", **(run_patch or {})) as run_mock:
                    return verify_readonly_sandbox(venv), run_mock

            with mock.patch("code_mower.execution_sandbox.subprocess.run") as unmocked_run:
                raw_report = verify_readonly_sandbox(venv)
            unmocked_run.assert_not_called()
            self.assertFalse(raw_report.healthy or raw_report.readonly_permissions_ok)

            def _capture_run(cmd, *args, **kwargs):
                seen_argv.append(list(cmd))
                return real_run([sys.executable, *cmd[1:]], *args, **kwargs)

            healthy, _ = _run_verify(_mock_stat_result(venv, uid=0, target_mode=0o755, target_uid=0, external_root=base / "sys-py"), run_patch={"side_effect": _capture_run})
            self.assertEqual(healthy.schema, SANDBOX_HEALTH_SCHEMA)
            self.assertTrue(healthy.healthy and healthy.python_version_ok and healthy.readonly_permissions_ok and healthy.unittest_available, healthy.issues)
            self.assertEqual(healthy.to_dict()["schema"], SANDBOX_HEALTH_SCHEMA)
            self.assertEqual(seen_argv[0][1:3], ["-I", "-B"])
            self.assertFalse(verify_readonly_sandbox(base / "does-not-exist").healthy)

            # Missing pyvenv.cfg, symlinked/dir pyvenv.cfg, and empty base dir without stdlib all fail closed
            (empty_home := base / "empty-base" / "bin").mkdir(parents=True)
            (empty_py := empty_home / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
            no_cfg_venv = _make_fake_venv(base / "no-cfg-venv", python_target=empty_py)
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(no_cfg_venv, uid=0, external_root=base / "empty-base")), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as nocfg_mock:
                nocfg_report = verify_readonly_sandbox(no_cfg_venv)
            nocfg_mock.assert_not_called()
            self.assertFalse(nocfg_report.healthy or nocfg_report.readonly_permissions_ok)
            self.assertTrue(any("missing pyvenv.cfg" in issue for issue in nocfg_report.issues), nocfg_report.issues)

            (no_cfg_venv / "pyvenv.cfg").mkdir()
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(no_cfg_venv, uid=0, external_root=base / "empty-base")), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as dircfg_mock:
                dircfg_report = verify_readonly_sandbox(no_cfg_venv)
            dircfg_mock.assert_not_called()
            self.assertFalse(dircfg_report.healthy or dircfg_report.readonly_permissions_ok)
            self.assertTrue(any("regular non-symlink file" in issue for issue in dircfg_report.issues), dircfg_report.issues)
            (no_cfg_venv / "pyvenv.cfg").rmdir()
            (no_cfg_venv / "pyvenv.cfg").symlink_to(sys_stdlib / "site.py")
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(no_cfg_venv, uid=0, external_root=base / "empty-base")), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as symcfg_mock:
                symcfg_report = verify_readonly_sandbox(no_cfg_venv)
            symcfg_mock.assert_not_called()
            self.assertFalse(symcfg_report.healthy or symcfg_report.readonly_permissions_ok)
            self.assertTrue(any("regular non-symlink file" in issue for issue in symcfg_report.issues), symcfg_report.issues)
            (no_cfg_venv / "pyvenv.cfg").unlink()

            (no_cfg_venv / "pyvenv.cfg").write_text(f"home = {empty_home}\nversion = 3.12.1\n", encoding="utf-8")
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(no_cfg_venv, uid=0, external_root=base / "empty-base")), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as emp_mock:
                emp_report = verify_readonly_sandbox(no_cfg_venv)
            emp_mock.assert_not_called()
            self.assertFalse(emp_report.healthy or emp_report.readonly_permissions_ok)
            self.assertTrue(any("unable to locate and verify base Python 3.12 standard library" in issue for issue in emp_report.issues), emp_report.issues)

            # Wrong-version stdlib (lib/python3.11) must NOT satisfy version = 3.12.1, and missing version fails closed
            (wrong_stdlib := base / "empty-base" / "lib" / "python3.11").mkdir(parents=True)
            (wrong_stdlib / "os.py").write_text("# 3.11 stdlib\n", encoding="utf-8")
            (wrong_stdlib / "site.py").write_text("# 3.11 stdlib\n", encoding="utf-8")
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(no_cfg_venv, uid=0, external_root=base / "empty-base")), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as wrong_ver_mock:
                wrong_ver_report = verify_readonly_sandbox(no_cfg_venv)
            wrong_ver_mock.assert_not_called()
            self.assertFalse(wrong_ver_report.healthy or wrong_ver_report.readonly_permissions_ok)
            self.assertTrue(any("unable to locate and verify base Python 3.12 standard library" in issue for issue in wrong_ver_report.issues), wrong_ver_report.issues)

            (no_cfg_venv / "pyvenv.cfg").write_text(f"home = {empty_home}\n", encoding="utf-8")
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(no_cfg_venv, uid=0, external_root=base / "empty-base")), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as nover_mock:
                nover_report = verify_readonly_sandbox(no_cfg_venv)
            nover_mock.assert_not_called()
            self.assertFalse(nover_report.healthy or nover_report.readonly_permissions_ok)
            self.assertTrue(any("missing Python version" in issue for issue in nover_report.issues), nover_report.issues)

            pkg_rel = "lib/python3.12/site-packages/pkg.py"
            for label, fake_stat, fake_euid, expected_msg in (
                ("owner-writable site-packages file", _mock_stat_result(venv, uid=0, overrides={pkg_rel: (0o644, 0)}, external_root=base / "sys-py"), 1000, "writable file"),
                ("group-writable dir", _mock_stat_result(venv, uid=0, overrides={"lib": (0o575, 0)}, external_root=base / "sys-py"), 1000, "writable directory"),
                ("world-writable file", _mock_stat_result(venv, uid=0, overrides={pkg_rel: (0o446, 0)}, external_root=base / "sys-py"), 1000, "writable file"),
                ("same-uid ownership", _mock_stat_result(venv, uid=1000, external_root=base / "sys-py"), 1000, "owned by current user"),
                ("root euid on writable mount", _mock_stat_result(venv, uid=0, external_root=base / "sys-py"), 0, "owned by current user"),
                ("nested mount inside venv", _mock_stat_result(venv, uid=0, dev_overrides={"lib": os.lstat(venv).st_dev + 1}, external_root=base / "sys-py"), 1000, "nested mount inside venv"),
                ("user-writable parent dir on rw mount", _mock_stat_result(venv, uid=0, parent_overrides={venv.parent: (0o777, 0)}, external_root=base / "sys-py"), 1000, "writable parent directory"),
                ("user-owned parent dir on rw mount", _mock_stat_result(venv, uid=0, parent_overrides={venv.parent: (0o755, 1000)}, external_root=base / "sys-py"), 1000, "parent directory owned by current user"),
                ("external symlink target user-owned parent", _mock_stat_result(venv, uid=0, parent_overrides={real_bin: (0o755, 1000)}, external_root=base / "sys-py"), 1000, "parent directory owned by current user"),
                ("writable symlink target", _mock_stat_result(venv, uid=0, target_mode=0o777, target_uid=0, external_root=base / "sys-py"), 1000, "writable symlink target"),
            ):
                with self.subTest(case=label):
                    report, run_mock = _run_verify(fake_stat, euid=fake_euid)
                    run_mock.assert_not_called()
                    self.assertFalse(report.healthy or report.readonly_permissions_ok)
                    self.assertTrue(any(expected_msg in issue for issue in report.issues), report.issues)

            # ACL / effective write permission check fails closed on 0o444 root-owned file and 0o755 root-owned ancestor
            for acl_label, acl_path in (("file ACL write", venv / pkg_rel), ("ancestor ACL write", venv.parent)):
                with self.subTest(case=acl_label):
                    acl_report, acl_mock = _run_verify(_mock_stat_result(venv, uid=0, external_root=base / "sys-py"), writable_paths={acl_path})
                    acl_mock.assert_not_called()
                    self.assertFalse(acl_report.healthy or acl_report.readonly_permissions_ok)
                    self.assertTrue(any("effective write access permitted (mode/ACL)" in issue for issue in acl_report.issues), acl_report.issues)

            # Same-dev writable bind mount under a read-only venv root fails closed
            bind_report, bind_mock = _run_verify(_mock_stat_result(venv, uid=1000, external_root=base / "sys-py"), euid=1000, ro_mount=lambda p: p != (venv / "lib"))
            bind_mock.assert_not_called()
            self.assertFalse(bind_report.healthy or bind_report.readonly_permissions_ok)
            self.assertTrue(any("owned by current user" in issue for issue in bind_report.issues), bind_report.issues)

            # User-owned parent passes when venv is mounted read-only (ST_RDONLY)
            ro_parent_report, _ = _run_verify(_mock_stat_result(venv, uid=0, parent_overrides={venv.parent: (0o755, 1000)}, external_root=base / "sys-py"), ro_mount=True, run_patch={"side_effect": _capture_run})
            self.assertTrue(ro_parent_report.healthy, ro_parent_report.issues)

            def _walk_err(_root, *, followlinks=False, onerror=None):
                if onerror:
                    onerror(PermissionError(13, "denied", str(venv / "lib")))
                return iter([(str(venv), [], [])])

            walk_report, walk_mock = _run_verify(_mock_stat_result(venv, uid=0, external_root=base / "sys-py"), walk_patch=_walk_err)
            walk_mock.assert_not_called()
            self.assertFalse(walk_report.healthy or walk_report.readonly_permissions_ok)
            self.assertTrue(any("unreadable directory" in issue for issue in walk_report.issues), walk_report.issues)

            loop_a, loop_b = venv / "lib" / "loop-a", venv / "lib" / "loop-b"
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
            try:
                loop_report, loop_mock = _run_verify(_mock_stat_result(venv, uid=0, external_root=base / "sys-py"))
                loop_mock.assert_not_called()
                self.assertFalse(loop_report.healthy or loop_report.readonly_permissions_ok)
                self.assertTrue(any("broken symlink" in issue for issue in loop_report.issues), loop_report.issues)
            finally:
                for p in (loop_a, loop_b):
                    p.unlink(missing_ok=True)

            old_probe = subprocess.CompletedProcess(["python"], 0, stdout=json.dumps({"version": [3, 11, 9], "pytest": True, "unittest": True}), stderr="")
            old_report, _ = _run_verify(_mock_stat_result(venv, uid=0, external_root=base / "sys-py"), run_patch={"return_value": old_probe})
            self.assertFalse(old_report.healthy or old_report.python_version_ok)
            self.assertEqual(old_report.python_version, "3.11.9")

            with mock.patch.object(execution_sandbox.os, "name", "nt"), mock.patch("code_mower.execution_sandbox.subprocess.run") as nt_mock:
                nt_report = verify_readonly_sandbox(venv)
            nt_mock.assert_not_called()
            self.assertFalse(nt_report.healthy or nt_report.readonly_permissions_ok)
            self.assertTrue(any("unsupported on this platform" in issue for issue in nt_report.issues), nt_report.issues)

            # Copied (non-symlink) bin/python + pyvenv.cfg base Python dir & stdlib verification
            copied_venv = base / "copied-venv"
            (copied_venv / "bin").mkdir(parents=True)
            (copied_py := copied_venv / "bin" / "python").write_text(f"#!{sys.executable}\n", encoding="utf-8")
            os.chmod(copied_py, 0o555)
            base_py_root = base / "base-py"
            (base_py_home := base_py_root / "bin").mkdir(parents=True)
            (base_py_home / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
            (base_py_stdlib := base_py_root / "lib" / "python3.12").mkdir(parents=True)
            (base_site_py := base_py_stdlib / "site.py").write_text("# stdlib\n", encoding="utf-8")
            (base_py_stdlib / "os.py").write_text("# stdlib\n", encoding="utf-8")
            (linked_target := base / "linked-stdlib-pkg").mkdir()
            (linked_mod := linked_target / "mod.py").write_text("x = 1\n", encoding="utf-8")
            (base_py_stdlib / "linked-pkg").symlink_to(linked_target)
            (linked_target / "cycle-back").symlink_to(base_py_stdlib)
            (copied_venv / "pyvenv.cfg").write_text(f"home = {base_py_home}\nbase-prefix = {base_py_root}\nversion = 3.12.10\n", encoding="utf-8")
            orig_fake = _mock_stat_result(copied_venv, uid=0)

            def _stat_with_base(home_uid: int = 0, site_mode: int = 0o644, site_uid: int = 0, linked_mode: int = 0o644):
                def _fn(path: Path, *, follow: bool = False):
                    if (st := orig_fake(path, follow=follow)) is None:
                        return None
                    if path == base_site_py:
                        return os.stat_result((stat.S_IFREG | site_mode, st.st_ino, st.st_dev, st.st_nlink, site_uid, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
                    if path == linked_mod:
                        return os.stat_result((stat.S_IFREG | linked_mode, st.st_ino, st.st_dev, st.st_nlink, 0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
                    if path == linked_target or path == base_py_home or path.is_relative_to(base_py_root):
                        if not follow and stat.S_ISLNK(st.st_mode):
                            return os.stat_result((stat.S_IFLNK | 0o777, st.st_ino, st.st_dev, st.st_nlink, 0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
                        uid_val = home_uid if path == base_py_home else 0
                        mode_val = (stat.S_IFDIR | 0o755) if stat.S_ISDIR(st.st_mode) else (stat.S_IFREG | 0o644)
                        return os.stat_result((mode_val, st.st_ino, st.st_dev, st.st_nlink, uid_val, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
                    return st
                return _fn

            for sub_label, stat_fn, expected_issue in (
                ("user-owned pyvenv home", _stat_with_base(home_uid=1000), "base python home owned by current user"),
                ("group-writable stdlib file", _stat_with_base(site_mode=0o664), "writable base python stdlib"),
                ("user-owned stdlib file", _stat_with_base(site_mode=0o644, site_uid=1000), "base python stdlib owned by current user"),
                ("symlinked stdlib dir with writable file", _stat_with_base(linked_mode=0o664), "writable base python stdlib"),
            ):
                with self.subTest(case=sub_label):
                    with mock.patch.object(execution_sandbox, "_stat_result", stat_fn), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as copied_mock:
                        copied_report = verify_readonly_sandbox(copied_venv)
                    copied_mock.assert_not_called()
                    self.assertFalse(copied_report.healthy or copied_report.readonly_permissions_ok)
                    self.assertTrue(any(expected_issue in issue for issue in copied_report.issues), copied_report.issues)

            ok_probe = subprocess.CompletedProcess(["python"], 0, stdout=json.dumps({"version": [3, 12, 10], "pytest": True, "unittest": True}), stderr="")
            with mock.patch.object(execution_sandbox, "_stat_result", _stat_with_base()), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run", return_value=ok_probe):
                copied_ok = verify_readonly_sandbox(copied_venv)
            self.assertTrue(copied_ok.healthy and copied_ok.readonly_permissions_ok, copied_ok.issues)

            mismatch_probe = subprocess.CompletedProcess(["python"], 0, stdout=json.dumps({"version": [3, 13, 1], "pytest": True, "unittest": True}), stderr="")
            with mock.patch.object(execution_sandbox, "_stat_result", _stat_with_base()), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run", return_value=mismatch_probe):
                mismatch_report = verify_readonly_sandbox(copied_venv)
            self.assertFalse(mismatch_report.healthy or mismatch_report.python_version_ok)
            self.assertTrue(any("does not match pyvenv.cfg version" in issue for issue in mismatch_report.issues), mismatch_report.issues)

            (copied_venv / "pyvenv.cfg").write_text("home = /opt/\x00bad\n", encoding="utf-8")
            with mock.patch.object(execution_sandbox, "_stat_result", _stat_with_base()), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as nul_mock:
                nul_report = verify_readonly_sandbox(copied_venv)
            nul_mock.assert_not_called()
            self.assertFalse(nul_report.healthy or nul_report.readonly_permissions_ok)
            self.assertTrue(any("invalid pyvenv.cfg home" in issue for issue in nul_report.issues), nul_report.issues)

            # Homebrew / macOS Framework layout: prefix/lib/python3.12 is site-packages-only stub, real stdlib in Frameworks
            fw_root = base / "fw-py"
            (fw_bin := fw_root / "bin").mkdir(parents=True)
            (fw_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
            (fw_root / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
            (fw_root / "lib" / "python3.12" / "site-packages" / "stub.py").write_text("x = 1\n", encoding="utf-8")
            (copied_venv / "pyvenv.cfg").write_text(f"home = {fw_bin}\nversion = 3.12.10\n", encoding="utf-8")
            fw_stat_stub = _mock_stat_result(copied_venv, uid=0, external_root=fw_root)
            with mock.patch.object(execution_sandbox, "_stat_result", fw_stat_stub), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as stub_mock:
                stub_report = verify_readonly_sandbox(copied_venv)
            stub_mock.assert_not_called()
            self.assertFalse(stub_report.healthy or stub_report.readonly_permissions_ok)
            self.assertTrue(any("unable to locate and verify base Python 3.12 standard library" in issue for issue in stub_report.issues), stub_report.issues)

            (fw_stdlib := fw_root / "Frameworks" / "Python.framework" / "Versions" / "3.12" / "lib" / "python3.12").mkdir(parents=True)
            (fw_os_py := fw_stdlib / "os.py").write_text("# stdlib\n", encoding="utf-8")
            (fw_stdlib / "site.py").write_text("# stdlib\n", encoding="utf-8")
            fw_bad = _mock_stat_result(copied_venv, uid=0, external_root=fw_root, parent_overrides={fw_os_py: (0o664, 0)})
            with mock.patch.object(execution_sandbox, "_stat_result", fw_bad), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as fw_bad_mock:
                fw_bad_report = verify_readonly_sandbox(copied_venv)
            fw_bad_mock.assert_not_called()
            self.assertFalse(fw_bad_report.healthy or fw_bad_report.readonly_permissions_ok)
            self.assertTrue(any("writable base python stdlib" in issue for issue in fw_bad_report.issues), fw_bad_report.issues)

            fw_ok_stat = _mock_stat_result(copied_venv, uid=0, external_root=fw_root)
            with mock.patch.object(execution_sandbox, "_stat_result", fw_ok_stat), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run", return_value=ok_probe):
                fw_ok_report = verify_readonly_sandbox(copied_venv)
            self.assertTrue(fw_ok_report.healthy and fw_ok_report.readonly_permissions_ok, fw_ok_report.issues)

            # Framework executable path (Resources/Python.app/Contents/MacOS/Python) derives Versions/<ver> stdlib
            (fw_app_bin := fw_root / "Frameworks" / "Python.framework" / "Versions" / "3.12" / "Resources" / "Python.app" / "Contents" / "MacOS").mkdir(parents=True)
            (fw_app_exe := fw_app_bin / "Python").write_text("#!/bin/sh\n", encoding="utf-8")
            (copied_venv / "pyvenv.cfg").write_text(f"home = {empty_home}\nexecutable = {fw_app_exe}\nversion_info = 3.12.10.final.0\n", encoding="utf-8")
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(copied_venv, uid=0, external_root=base, parent_overrides={fw_os_py: (0o664, 0)})), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run") as app_bad_mock:
                app_bad_report = verify_readonly_sandbox(copied_venv)
            app_bad_mock.assert_not_called()
            self.assertFalse(app_bad_report.healthy or app_bad_report.readonly_permissions_ok)
            self.assertTrue(any("writable base python stdlib" in issue for issue in app_bad_report.issues), app_bad_report.issues)
            with mock.patch.object(execution_sandbox, "_stat_result", _mock_stat_result(copied_venv, uid=0, external_root=base)), mock.patch.object(execution_sandbox, "_is_readonly_mount", return_value=False), mock.patch("code_mower.execution_sandbox.os.geteuid", return_value=1000, create=True), mock.patch("code_mower.execution_sandbox.os.access", side_effect=_ro_access()), mock.patch("code_mower.execution_sandbox.subprocess.run", return_value=ok_probe):
                app_ok_report = verify_readonly_sandbox(copied_venv)
            self.assertTrue(app_ok_report.healthy and app_ok_report.readonly_permissions_ok, app_ok_report.issues)

    def test_render_sandbox_dockerfile_snippet_validation_and_injection_rejection(self) -> None:
        py_only = render_sandbox_dockerfile_snippet(python_version="3.12", requirements_file="deps/audit.txt")
        for expected in ("FROM python:3.12-slim-bookworm AS audit-sandbox", 'COPY ["deps/audit.txt", "/tmp/requirements-audit.txt"]', "uv pip compile pyproject.toml --extra test -o deps/audit.txt", "chmod -R a-w /opt/audit-venv", "USER ${CODE_MOWER_UID}:${CODE_MOWER_GID}"):
            self.assertIn(expected, py_only)
        self.assertNotIn("node-toolchain", py_only)
        with_node = render_sandbox_dockerfile_snippet(python_version="3.14", node_major=22)
        for expected in ("FROM node:22-bookworm-slim AS node-toolchain", "FROM python:3.14-slim-bookworm AS audit-sandbox", "npm_config_offline=true"):
            self.assertIn(expected, with_node)
        for kwargs in (
            *({"python_version": v} for v in ("3.11", "3.12\nRUN bad", "3.12; rm -rf /", "", 312)),
            *({"node_major": v} for v in (18, 24, "20", True)),
            *({"requirements_file": v} for v in ("--from=evil", "-x", "req.txt\nRUN bad", "../escape.txt", "/etc/passwd", ".", "req file.txt", "")),
        ):
            with self.assertRaises(ExecutionSandboxError):
                render_sandbox_dockerfile_snippet(**kwargs)  # type: ignore[arg-type]

    def test_execution_sandbox_registered_in_package_manifest(self) -> None:
        targets = {target for _, target, _ in PACKAGE_FILES}
        written = {entry["target"] for entry in json.loads((ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8"))["files_written"]}
        for path in ("src/code_mower/execution_sandbox.py", "docs/execution-sandbox.md"):
            self.assertIn(path, targets)
            self.assertIn(path, written)


if __name__ == "__main__":
    unittest.main()
