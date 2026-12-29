"""Focused unit tests for `code-mower self-update` (#1220)."""

from __future__ import annotations

import http.client
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from importlib import metadata
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from code_mower import agent_sync_rules, cli, runners, self_update

_FILE = [{"url": "https://files.pythonhosted.org/packages/code_mower.whl", "yanked": False}]


class _FakeDist:
    def __init__(self, files: dict[str, str], requires: list[str] | None = None) -> None:
        self.read_text, self.requires = files.get, requires


def _fake_resp(payload: dict, *, content_type: str = "application/json", url: str | None = None) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.__enter__.return_value, resp.read.return_value = resp, json.dumps(payload).encode("utf-8")
    resp.headers = {"Content-Type": content_type}
    resp.geturl.return_value = url or self_update.PYPI_JSON_URL
    return resp


def _fake_raw_resp(body: bytes, *, content_type: str = "", url: str = self_update.PYPI_SIMPLE_URL) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.__enter__.return_value, resp.read.return_value = resp, body
    resp.headers = {"Content-Type": content_type}
    resp.geturl.return_value = url
    return resp


def _simple_resp(files: list[dict], *, name: str = "code-mower", ct: str = self_update.PYPI_SIMPLE_JSON_ACCEPT, url: str = self_update.PYPI_SIMPLE_URL) -> mock.MagicMock:
    return _fake_resp({"name": name, "files": files}, content_type=ct, url=url)


def _pypi_opener(ver: str) -> object:
    def _open(req=None, *_a, **_kw):
        if req is not None and getattr(req, "full_url", "") == self_update.PYPI_SIMPLE_URL:
            return _simple_resp([{"filename": f"code_mower-{ver}-py3-none-any.whl", "url": f"https://files.pythonhosted.org/packages/code_mower-{ver}-py3-none-any.whl", "yanked": False}])
        return _fake_resp({"info": {"version": ver}, "releases": {ver: _FILE}})
    return _open


class SelfUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_home = TemporaryDirectory()
        self.addCleanup(self._tmp_home.cleanup)
        p = mock.patch.dict(os.environ, {"HOME": self._tmp_home.name}, clear=False)
        p.start()
        self.addCleanup(p.stop)
        for k in ("CODE_MOWER_RUNNER_VENV", "CODEX_AUDIT_VENV_PATH", "CODE_MOWER_PYTHON", "CODE_MOWER_CONFIG_DIR", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "CODE_MOWER_LOCAL_AUDIT_LANE"):
            os.environ.pop(k, None)
        for mod in (runners, agent_sync_rules):
            sp = mock.patch.object(mod, "SYSTEM_SYSTEMD_DIR", Path(self._tmp_home.name) / "etc-systemd")
            sp.start()
            self.addCleanup(sp.stop)

    def test_detect_installation_methods_and_markers(self) -> None:
        det = self_update.detect_installation
        self.assertEqual((det(executable="/opt/tools/uv/tools/code-mower/bin/python", dist=_FakeDist({"INSTALLER": "uv\n"}), env={}).method, det(executable="/opt/local/pipx/venvs/code-mower/bin/python", dist=_FakeDist({"INSTALLER": "pip\n"}), env={}).method, det(executable="/opt/work/.venv/bin/python", dist=_FakeDist({"INSTALLER": "pip\n"}), env={}).method), ("uv", "pipx", "pip"))
        editable = _FakeDist({"INSTALLER": "pip\n", "direct_url.json": json.dumps({"url": "file:///opt/src/code-mower", "dir_info": {"editable": True}})})
        self.assertEqual((det(executable="/opt/tools/uv/tools/code-mower/bin/python", dist=editable, env={}).method, det(executable="/opt/work/.venv/bin/python", dist=_FakeDist({"INSTALLER": "uv\n"}), env={}).method, det(executable="/opt/work/.venv/bin/python", dist=_FakeDist({"INSTALLER": "conda\n"}), env={}).method), ("editable", "unmanaged", "unmanaged"))
        with mock.patch.object(metadata, "distribution", side_effect=metadata.PackageNotFoundError("code-mower")):
            self.assertEqual(det(executable="/opt/work/.venv/bin/python", env={}).method, "unmanaged")
        with TemporaryDirectory() as tmp:
            uv_root, pipx_root, foreign = Path(tmp) / "c-uv/code-mower", Path(tmp) / "c-pipx/code-mower", Path(tmp) / "foreign/other"
            for p in (uv_root / "bin", pipx_root / "bin", foreign / "bin"):
                p.mkdir(parents=True)
            (uv_root / "uv-receipt.toml").write_text('[tool]\nrequirements = [{ name = "code-mower" }]\n', encoding="utf-8")
            (pipx_root / "pipx_metadata.json").write_text('{"main_package": {"package": "code-mower"}}', encoding="utf-8")
            (foreign / "uv-receipt.toml").write_text('[tool]\nrequirements = [{ name = "other-tool" }, { name = "code-mower" }]\n', encoding="utf-8")
            self.assertEqual((det(executable=uv_root / "bin/python", dist=_FakeDist({"INSTALLER": "uv"}), env={}).method, det(executable=pipx_root / "bin/python", dist=_FakeDist({"INSTALLER": "pip"}), env={}).method, det(executable=foreign / "bin/python", dist=_FakeDist({"INSTALLER": "uv"}), env={}).method), ("uv", "pipx", "unmanaged"))
            (foreign / "uv-receipt.toml").unlink()
            (foreign / "pipx_metadata.json").write_text('{"main_package": {"package": "other-tool"}, "injected_packages": {"code-mower": {}}}', encoding="utf-8")
            self.assertEqual((det(executable=foreign / "bin/python", dist=_FakeDist({"INSTALLER": "pip"}), env={}).method, det(executable=f"{tmp}/env-uv/code-mower/bin/python", dist=_FakeDist({"INSTALLER": "uv"}), env={"UV_TOOL_DIR": f"{tmp}/env-uv"}).method), ("unmanaged", "uv"))

    def test_stdlib_pep440_validation_ordering_and_missing_releases(self) -> None:
        self.assertNotIn("packaging", Path(self_update.__file__).read_text(encoding="utf-8"))
        for ok in ("1.8.0", "1.9.0rc1", "2.0.1.post1", "1.9.0.dev0"):
            self.assertEqual(self_update.validate_version(ok), ok)
        self.assertEqual(self_update._parse_version("1.8"), self_update._parse_version("1.8.0"))
        ordered = ["1.8.0", "1.9.0.dev0", "1.9.0a1", "1.9.0b1", "1.9.0rc1", "1.9.0", "1.9.0.post1", "2.0.0", "1!0.1"]
        keys = [self_update._parse_version(v) for v in ordered]
        self.assertEqual((keys, len(set(keys))), (sorted(keys), len(ordered)))
        for bad in ("--index-url=https://evil.example", "-U", "1.8.0; rm -rf /", "1.8.0\n", "", "abc", "1.8.0--bad"):
            self.assertRaises(ValueError, self_update.validate_version, bad)
        for bad_target, bad_payload in ((None, {"info": {"version": "--index-url=https://evil.example"}, "releases": {"1.9.0": _FILE}}), ("1.9.0", {"info": {"version": "1.9.0"}}), ("1.9.0", {"info": {"version": "1.9.0"}, "releases": {}}), ("1.9.0", {"info": {"version": "1.9.0"}, "releases": []})):
            self.assertRaises(self_update.SelfUpdateError, self_update.fetch_pypi_version, bad_target, opener=lambda *_a, _p=bad_payload, **_kw: _fake_resp(_p))

    def test_check_modes_yanked_rejection_and_offline_error(self) -> None:
        captured: dict[str, object] = {}

        def fake_opener(req, *, timeout, context):
            captured.update({"url": req.full_url, "timeout": timeout, "context": context})
            return _fake_resp({"info": {"version": "1.9.0"}, "releases": {"bad-key": _FILE, "1.8.0": _FILE, "1.9.0": _FILE, "1.9.1": [], "1.9.2": [{"url": "https://files.pythonhosted.org/y.whl", "yanked": True}]}})

        uv_info = self_update.InstallInfo("uv", "/opt/tools/uv/tools/code-mower/bin/python", "detected uv tool environment")
        with TemporaryDirectory() as tmp:
            (Path(tmp) / ".code-mower").mkdir()
            (Path(tmp) / ".code-mower/AGENT_RULES.md").write_text("# rules\n", encoding="utf-8")
            rep = self_update.run_self_update(check=True, current_version="1.8.0", install_info=uv_info, opener=fake_opener, cwd=Path(tmp), monotonic=lambda: 0.0)
        self.assertEqual((captured["url"], captured["timeout"], isinstance(captured["context"], ssl.SSLContext)), (self_update.PYPI_JSON_URL, self_update.DEFAULT_HTTP_TIMEOUT, True))
        self.assertEqual((rep["ok"], rep["status"], rep["update_available"], rep["agent_rules_present"]), (True, "update_available", True, True))
        text = self_update.render_update_summary(rep)
        for expected in ("AGENT_UPDATE_SUMMARY", "1.8.0 -> 1.9.0", "installer: uv", "code-mower upgrade", ".code-mower/AGENT_RULES.md"):
            self.assertIn(expected, text)
        ahead = self_update.run_self_update(check=True, current_version="2.0.0", install_info=uv_info, opener=fake_opener)
        self.assertEqual((ahead["status"], ahead["target_version"], ahead["new_version"]), ("up_to_date", "1.9.0", "2.0.0"))
        norm = self_update.run_self_update(check=True, version="1.8", current_version="1.8.0", install_info=uv_info, opener=fake_opener)
        self.assertEqual((norm["status"], norm["target_version"], norm["new_version"]), ("up_to_date", "1.8.0", "1.8.0"))
        self.assertEqual(self_update.run_self_update(check=True, current_version="1.8.0", install_info=self_update.InstallInfo("editable", "/opt/src/.venv/bin/python", "editable", editable=True), opener=fake_opener)["status"], "unmanaged")
        for missing_or_bad in ("9.9.9", "1.9.1", "1.9.2"):
            self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, check=True, version=missing_or_bad, current_version="1.8.0", install_info=uv_info, opener=fake_opener, sleep=lambda _s: None)
        for err_exc in (urllib.error.URLError("offline"), http.client.IncompleteRead(b"{")):
            out = io.StringIO()
            with mock.patch.object(self_update, "_default_pypi_opener", side_effect=err_exc), mock.patch.object(self_update.time, "sleep"), redirect_stdout(out):
                self.assertEqual(cli.main(["self-update", "--check", "--json"]), 1)
            self.assertEqual((json.loads(out.getvalue())["ok"], json.loads(out.getvalue())["status"]), (False, "error"))

    def test_updates_extras_pipx_global_suffix_and_pyvenv_cfg(self) -> None:
        latest_opener = _pypi_opener("1.9.0")

        py_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            uv_dir, uv_bin, pipx_home, pipx_g, pip_venv = root / "uv/tools", root / "uv/bin", root / "local/pipx", root / "global/pipx", root / "venv"
            env_roots = [uv_dir / "code-mower", pipx_home / "venvs/code-mower", pipx_g / "venvs/code-mower", pip_venv]
            uv_bin.mkdir(parents=True)
            for er in env_roots[:3]:
                (er / "bin").mkdir(parents=True)
                (er / "bin/code-mower").write_text("", encoding="utf-8")
            (env_roots[0] / "uv-receipt.toml").write_text(f'[tool]\nrequirements = [{{ name = "code-mower" }}]\nentrypoints = [{{ name = "code-mower", install-path = "{uv_bin / "code-mower"}" }}]\n', encoding="utf-8")
            (env_roots[3] / "bin").mkdir(parents=True)  # pip --user layout: no bin/code-mower
            cases = [
                ("uv", str(env_roots[0] / "bin/python"), None, {}, ["uv", "tool", "install", "--python", py_mm, "--reinstall", "--refresh-package", "code-mower", "code-mower==1.9.0"], (str(uv_dir), str(uv_bin.resolve()))),
                ("pipx", str(env_roots[1] / "bin/python"), None, {"PIPX_HOME": str(pipx_home)}, ["pipx", "install", "--force", "--python", f"/usr/bin/python{py_mm}", "--pip-args=--no-cache-dir", "code-mower==1.9.0"], None),
                ("pipx", str(env_roots[2] / "bin/python"), "1.9.0", {"PIPX_HOME": str(pipx_home), "PIPX_GLOBAL_HOME": str(pipx_g)}, ["pipx", "install", "--global", "--force", "--python", f"/usr/bin/python{py_mm}", "--pip-args=--no-cache-dir", "code-mower==1.9.0"], None),
                ("pip", str(env_roots[3] / "bin/python"), "1.9.0", {"PYTHONPATH": "/tmp/shadow"}, [str(env_roots[3] / "bin/python"), "-m", "pip", "install", "--no-cache-dir", "--upgrade", "code-mower==1.9.0"], None),
            ]
            for method, exe, ver, env_map, expected_argv, expected_uv_env in cases:
                calls: list[tuple[list[str], bool, dict[str, str] | None]] = []
                rep = self_update.run_self_update(version=ver, current_version="1.8.0", install_info=self_update.InstallInfo(method, exe, f"detected {method}"), opener=latest_opener, which=lambda name: f"/usr/bin/{name}", env=env_map, run=lambda argv, shell=True, env=None, _c=calls, **_kw: (_c.append((list(argv), shell, env)), subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if "--version" in argv else "ok\n", ""))[1])
                self.assertEqual((calls[0][:2], rep["ok"], rep["status"], rep["new_version"], rep["verified"]), ((expected_argv, False), True, "updated", "1.9.0", True))
                if method == "pip":
                    self.assertEqual(calls[1][0], [exe, "-P", "-m", "code_mower.cli", "--version"])
                    self.assertNotIn("PYTHONPATH", calls[1][2] or {})
                    self.assertNotIn("command_env", rep)
                if method in {"uv", "pipx"}:
                    self.assertEqual(((calls[0][2] or {}).get("UV_NO_CACHE"), (rep.get("command_env") or {}).get("UV_NO_CACHE")), ("1", "1"))
                if expected_uv_env:
                    self.assertEqual(((calls[0][2] or {}).get("UV_TOOL_DIR"), (calls[0][2] or {}).get("UV_TOOL_BIN_DIR")), expected_uv_env)

            base_py, pipx_alt = root / f"base/bin/python{py_mm}", pipx_home / "venvs/code-mower-alt"
            for p in (base_py.parent, pipx_alt / "bin"):
                p.mkdir(parents=True)
            base_py.write_text("", encoding="utf-8")
            (base_py.parent / "python").write_text("", encoding="utf-8")
            (pipx_alt / "bin/python").write_text("", encoding="utf-8")
            (pipx_alt / "pyvenv.cfg").write_text(f"home = {base_py.parent}\nexecutable = {base_py}\n", encoding="utf-8")
            (env_roots[0] / "uv-receipt.toml").write_text('[tool]\nrequirements = [{ name = "code-mower", specifier = "==1.8.0", extras = ["coworker"] }]\n', encoding="utf-8")
            (pipx_alt / "pipx_metadata.json").write_text(json.dumps({"main_package": {"package": "code-mower", "package_or_url": "code-mower[coworker]==1.8.0", "suffix": "-alt"}, "injected_packages": {}}), encoding="utf-8")
            self.assertEqual((self_update.build_update_command(self_update.InstallInfo("uv", str(env_roots[0] / "bin/python"), "uv"), "1.9.0", which=lambda n: f"/usr/bin/{n}"), self_update.build_update_command(self_update.InstallInfo("pipx", str(pipx_alt / "bin/python"), "pipx"), "1.9.0", which=lambda n: f"/usr/bin/{n}", env={"PIPX_HOME": str(pipx_home)}), self_update._detect_installed_extras(self_update.InstallInfo("pipx", str(pipx_alt / "bin/python"), "pipx"))), (["uv", "tool", "install", "--python", py_mm, "--reinstall", "--refresh-package", "code-mower", "code-mower[coworker]==1.9.0"], ["pipx", "install", "--force", "--python", str(base_py), "--suffix=-alt", "--pip-args=--no-cache-dir", "code-mower[coworker]==1.9.0"], ("coworker",)))
            (pipx_alt / "pyvenv.cfg").write_text(f"home = {base_py.parent}\n", encoding="utf-8")
            self.assertEqual(self_update._tool_python(self_update.InstallInfo("pipx", str(pipx_alt / "bin/python"), "pipx"), which=lambda n: f"/usr/bin/{n}"), str(base_py))
            self.assertRaises(self_update.SelfUpdateError, self_update.build_update_command, self_update.InstallInfo("pipx", str(pipx_alt / "bin/python"), "pipx"), "1.9.0", which=lambda n: f"/usr/bin/{n}", run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, "", ""), env={})
            no_run_custom = mock.Mock(side_effect=AssertionError("must not invoke installer for customized uv/pipx"))
            for bad_receipt in ('[tool]\nrequirements = [{ name = "code-mower" }, { name = "rich" }]\n', '[tool]\nrequirements = [{ name = "code-mower", source = { git = "https://github.com/codemower-ai/code-mower" } }]\n', '[tool]\nrequirements = [{ name = "code-mower" }]\nconstraints = ["pyyaml<7"]\n', '[tool]\nrequirements = [{ name = "code-mower" }]\n[tool.options]\nindex-url = "https://example.invalid/simple"\n', '[tool]\nrequirements = [{ name = "code-mower" }]\nentrypoints = []\n'):
                (env_roots[0] / "uv-receipt.toml").write_text(bad_receipt, encoding="utf-8")
                self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, version="1.9.0", install_info=self_update.InstallInfo("uv", str(env_roots[0] / "bin/python"), "uv"), opener=latest_opener, run=no_run_custom, which=lambda n: f"/usr/bin/{n}")
            self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, version="1.9.0", install_info=self_update.InstallInfo("pip", str(env_roots[3] / "bin/python"), "pip", direct_url="https://example.invalid/code_mower.whl"), opener=latest_opener, run=no_run_custom)
            for bad_pipx in ({"main_package": {"package": "code-mower"}, "injected_packages": {"rich": {}}}, {"main_package": {"package": "code-mower", "pip_args": ["--no-deps"]}}, {"main_package": {"package": "code-mower", "pip_args": ["--no-cache-dir", "--no-deps"]}}, {"main_package": {"package": "code-mower", "pip_args": ["--index-url=https://example.invalid/simple"]}}, {"main_package": {"package": "code-mower", "include_dependencies": True}}, {"main_package": {"package": "code-mower", "package_or_url": "/opt/wheels/code_mower-1.8.0-py3-none-any.whl"}}, {"main_package": {"package": "code-mower", "package_or_url": "git+https://example.invalid/code-mower.git"}}):
                (pipx_alt / "pipx_metadata.json").write_text(json.dumps(bad_pipx), encoding="utf-8")
                self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, version="1.9.0", install_info=self_update.InstallInfo("pipx", str(pipx_alt / "bin/python"), "pipx"), opener=latest_opener, run=no_run_custom, which=lambda n: f"/usr/bin/{n}", env={"PIPX_HOME": str(pipx_home)})
            no_run_custom.assert_not_called()
            self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, version="1.9.0", install_info=self_update.InstallInfo("uv", str(root / "missing/code-mower/bin/python"), "uv"), opener=latest_opener, which=lambda n: f"/usr/bin/{n}")
        with mock.patch.object(self_update.site, "getusersitepackages", return_value=str(Path(self_update.__file__).parent)):
            self.assertEqual(self_update.build_update_command(self_update.InstallInfo("pip", sys.executable, "pip"), "1.9.0", extras=()), [sys.executable, "-m", "pip", "install", "--user", "--no-cache-dir", "--upgrade", "code-mower==1.9.0"])
        pip_dist = _FakeDist({}, requires=['mcp>=2.2; extra == "coworker"', 'cryptography>=43; extra == "github-app"'])
        with mock.patch.object(self_update, "_dist_installed", side_effect=lambda name: name == "mcp"):
            self.assertEqual(self_update._detect_installed_extras(self_update.InstallInfo("pip", "/opt/venv/bin/python", "pip"), dist=pip_dist), ("coworker",))
        no_run = mock.Mock(side_effect=AssertionError("must not invoke installer when already up to date"))
        short = self_update.run_self_update(current_version="1.9.0", install_info=self_update.InstallInfo("uv", "/opt/uv/tools/code-mower/bin/python", "uv"), opener=latest_opener, run=no_run)
        self.assertEqual((short["ok"], short["status"], short["command"]), (True, "up_to_date", None))
        no_run.assert_not_called()

    def test_refusals_and_verification_failures(self) -> None:
        def ok_pypi(req=None, *_a, **_kw):
            if req is not None and getattr(req, "full_url", "") == self_update.PYPI_SIMPLE_URL:
                return _fake_resp({"name": "code-mower", "files": [{"filename": "code_mower-1.9.0-py3-none-any.whl", "url": "https://files.pythonhosted.org/packages/code_mower-1.9.0-py3-none-any.whl", "yanked": False}]}, content_type=self_update.PYPI_SIMPLE_JSON_ACCEPT, url=self_update.PYPI_SIMPLE_URL)
            return _fake_resp({"info": {"version": "1.9.0"}, "releases": {"1.9.0": _FILE, "1.9.2": [{"url": "https://files.pythonhosted.org/y.whl", "yanked": True}]}})

        with TemporaryDirectory() as tmp:
            venv_bin = Path(tmp) / "venv/bin"
            venv_bin.mkdir(parents=True)
            pip_info = self_update.InstallInfo("pip", str(venv_bin / "python"), "pip")
            for method in ("editable", "unmanaged"):
                self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, install_info=self_update.InstallInfo(method, "/opt/src/.venv/bin/python", method), run=mock.Mock(side_effect=AssertionError("must not run")))
            no_run = mock.Mock(side_effect=AssertionError("must not invoke installer for yanked version"))
            self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, version="1.9.2", install_info=pip_info, opener=ok_pypi, run=no_run)
            no_run.assert_not_called()
            self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, version="1.9.0", install_info=pip_info, opener=ok_pypi, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 2, "", "network error\n"))
            self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, install_info=pip_info, opener=mock.Mock(side_effect=urllib.error.URLError("offline")), sleep=lambda _s: None)
            uv_dir, uv_bin = Path(tmp) / "uv/tools", Path(tmp) / "uv/bin"
            (uv_dir / "code-mower/bin").mkdir(parents=True)
            uv_bin.mkdir(parents=True)
            (uv_dir / "code-mower/uv-receipt.toml").write_text(f'[tool]\nrequirements = [{{ name = "code-mower" }}]\nentrypoints = [{{ name = "code-mower", install-path = "{uv_bin / "code-mower"}" }}]\n', encoding="utf-8")
            uv_missing = self_update.InstallInfo("uv", str(uv_dir / "code-mower/bin/python"), "uv")
            with mock.patch.object(self_update.shutil, "which", return_value="/usr/local/bin/code-mower"):
                missing_rep = self_update.run_self_update(version="1.9.0", install_info=uv_missing, opener=ok_pypi, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "ok\n", ""))
            self.assertEqual((missing_rep["ok"], missing_rep["status"], missing_rep["new_version"]), (False, "verification_failed", None))
            for probe_stdout, expected_new in (("", None), ("code-mower 1.8.0\n", "1.8.0")):
                with mock.patch.object(self_update, "detect_installation", return_value=pip_info), mock.patch.object(self_update, "_default_pypi_opener", side_effect=ok_pypi), mock.patch.object(self_update.subprocess, "run", side_effect=lambda argv, _o=probe_stdout, **_kw: subprocess.CompletedProcess(argv, 0, _o if "--version" in argv else "ok\n", "")):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        self.assertEqual((cli.main(["self-update", "--version", "1.9.0", "--json"]), cli.main(["self-update", "--version", "1.9.0"])), (1, 1))
                    payload = json.loads(out.getvalue())
                    self.assertEqual((payload["ok"], payload["status"], payload["new_version"], payload["verified"]), (False, "verification_failed", expected_new, False))
                    self.assertIn("status: verification_failed", err.getvalue())

    def test_cli_flag_injection_rejected_and_check_exits_zero(self) -> None:
        err, out = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli.main(["self-update", "--version=--index-url=https://evil.example"]), 1)
        self.assertIn("invalid version", err.getvalue())
        with mock.patch.object(self_update, "detect_installation", return_value=self_update.InstallInfo("pip", "/opt/venv/bin/python", "pip")), mock.patch.object(self_update, "_default_pypi_opener", return_value=_fake_resp({"info": {"version": "9.9.0"}, "releases": {"9.9.0": _FILE}})), redirect_stdout(out):
            self.assertEqual(cli.main(["self-update", "--check", "--version", "9.9.0", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "update_available")

    def test_self_update_auto_upgrades_runner_venv_and_honors_skip_flag(self) -> None:
        pypi_190 = _pypi_opener("1.9.0")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli_venv, rv, alt_rv = root / "cli-venv", root / ".local/share/code-mower/audit-runner-venv", root / "custom-audit-venv"
            for d in (cli_venv / "bin", rv / "bin", alt_rv / "bin"):
                d.mkdir(parents=True)
            for d in (rv, alt_rv):
                (d / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
                for b in ("python", "pip"):
                    p = d / "bin" / b
                    p.write_text("", encoding="utf-8")
                    os.chmod(p, 0o755)
            pip_info, state, calls = self_update.InstallInfo("pip", str(cli_venv / "bin/python"), "pip"), {"rv": False, "alt": False}, []

            def fake_run(argv, **_kw):
                calls.append(list(argv))
                for key, path, old in (("rv", str(rv), "1.8.0"), ("alt", str(alt_rv), "1.7.0")):
                    if path in argv[0]:
                        if "--version" in argv:
                            return subprocess.CompletedProcess(argv, 0, f"code-mower {'1.9.0' if state[key] else old}\n", "")
                        state[key] = True
                        return subprocess.CompletedProcess(argv, 0, "ok\n", "")
                return subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if "--version" in argv else "ok\n", "")

            rep = self_update.run_self_update(version="1.9.0", current_version="1.8.0", install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root)
            self.assertEqual((rep["ok"], rep["status"], rep["runner_venv"]["status"], rep["runner_venv"]["after_version"]), (True, "updated", "updated", "1.9.0"))
            self.assertIn("runner_venv: 1.8.0 -> 1.9.0 (updated)", self_update.render_update_summary(rep))
            self.assertTrue(any(c[:4] == [str(rv / "bin/python"), "-P", "-m", "pip"] and "code-mower==1.9.0" in c for c in calls))
            skip_calls: list[list[str]] = []
            skipped = self_update.run_self_update(version="1.9.0", current_version="1.8.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: (skip_calls.append(list(argv)), subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if "--version" in argv else "ok\n", ""))[1], env={"HOME": str(root)}, home=root)
            self.assertEqual((skipped["ok"], skipped["runner_venv"]["status"], any(str(rv) in c[0] for c in skip_calls)), (True, "skipped", False))
            self.assertIn("runner_venv: skipped", self_update.render_update_summary(skipped))
            env_ov = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root), "CODE_MOWER_RUNNER_VENV": str(alt_rv)})
            self.assertEqual((env_ov["ok"], env_ov["status"], env_ov["runner_venv"]["venv_path"], env_ov["runner_venv"]["status"]), (True, "updated", str(alt_rv), "updated"))
            rv_fail = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0 if "--version" in argv else 1, "code-mower 1.8.0\n" if "--version" in argv else "", "pip boom\n"), env={"HOME": str(root)}, home=root)
            self.assertEqual((rv_fail["ok"], rv_fail["status"]), (False, "runner_venv_failed"))
            # Ahead-of-PyPI CLI + runner venv must NOT downgrade when no explicit --version is given
            no_down_calls: list[list[str]] = []
            no_down = self_update.run_self_update(current_version="2.0.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: (no_down_calls.append(list(argv)), subprocess.CompletedProcess(argv, 0, "code-mower 2.0.0\n", ""))[1], env={"HOME": str(root)}, home=root)
            self.assertEqual((no_down["ok"], no_down["status"], no_down["runner_venv"]["status"], no_down["runner_venv"]["after_version"], any("install" in c for c in no_down_calls)), (True, "up_to_date", "up_to_date", "2.0.0", False))
            chk_ahead = self_update.run_self_update(check=True, current_version="2.0.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 2.0.0\n", ""), env={"HOME": str(root)}, home=root)
            self.assertEqual((chk_ahead["status"], chk_ahead["update_available"], chk_ahead["runner_venv"]["status"], chk_ahead["runner_venv"]["update_available"]), ("up_to_date", False, "up_to_date", False))
            # Ahead-of-PyPI CLI (2.0.0) with older runner venv (1.8.0) while PyPI latest is 1.9.0 reports explicit version_mismatch without installing 1.9.0
            mm_calls: list[list[str]] = []
            mm_up = self_update.run_self_update(current_version="2.0.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: (mm_calls.append(list(argv)), subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))[1], env={"HOME": str(root)}, home=root)
            mm_chk = self_update.run_self_update(check=True, current_version="2.0.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""), env={"HOME": str(root)}, home=root)
            self.assertEqual((mm_up["ok"], mm_up["status"], mm_up["runner_venv"]["status"], any("install" in c for c in mm_calls), mm_chk["ok"], mm_chk["status"], mm_chk["runner_venv"]["status"]), (False, "runner_venv_failed", "version_mismatch", False, False, "runner_venv_failed", "version_mismatch"))
            self.assertIn("ahead of PyPI latest", mm_up["error"])
            # Runner venv ahead of CLI/PyPI (CLI 1.9.0, PyPI 1.9.0, runner venv 2.0.0) refuses implicit downgrade and reports ahead_of_target version_drift in both update and --check modes
            rv_ahead_calls: list[list[str]] = []
            rv_ahead_up = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: (rv_ahead_calls.append(list(argv)), subprocess.CompletedProcess(argv, 0, "code-mower 2.0.0\n", ""))[1], env={"HOME": str(root)}, home=root)
            rv_ahead_chk = self_update.run_self_update(check=True, current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 2.0.0\n", ""), env={"HOME": str(root)}, home=root)
            self.assertEqual((rv_ahead_up["ok"], rv_ahead_up["status"], rv_ahead_up["runner_venv"]["status"], rv_ahead_up["runner_venv"]["version_drift"], any("install" in c for c in rv_ahead_calls), rv_ahead_chk["ok"], rv_ahead_chk["status"], rv_ahead_chk["runner_venv"]["status"], rv_ahead_chk["runner_venv"]["version_drift"]), (False, "runner_venv_failed", "ahead_of_target", True, False, False, "runner_venv_failed", "ahead_of_target", True))
            # Runner-only update must surface update_available at top level in --check mode
            chk_rv_only = self_update.run_self_update(check=True, current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""), env={"HOME": str(root)}, home=root)
            self.assertEqual((chk_rv_only["ok"], chk_rv_only["status"], chk_rv_only["update_available"], chk_rv_only["runner_venv"]["status"]), (True, "update_available", True, "update_available"))
            self.assertIn("runner_venv: 1.8.0 -> 1.9.0 (update_available)", self_update.render_update_summary(chk_rv_only))
            # Discover custom runner venv configured via CODE_MOWER_PYTHON in runner .env (leaving CODEX_AUDIT_VENV_PATH untouched), and fail closed on conflicting venvs
            r1, r2 = root / "code-mower-audit-runners/r1", root / "code-mower-audit-runners/r2"
            r1.mkdir(parents=True)
            (r1 / ".runner").write_text(json.dumps({"agentName": "r1", "gitHubUrl": "https://[invalid-ipv6"}), encoding="utf-8")
            (r1 / ".env").write_text(f"CODE_MOWER_PYTHON={alt_rv / 'bin/python'}\nCODEX_AUDIT_VENV_PATH={rv}\n", encoding="utf-8")
            state["alt"] = False
            disc = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root)
            self.assertEqual((disc["ok"], disc["status"], disc["runner_venv"]["venv_path"], disc["runner_venv"]["status"]), (True, "updated", os.path.abspath(str(alt_rv)), "updated"))
            # `self-update --check` checks the runner's exact configured CODE_MOWER_PYTHON interpreter (e.g. bin/python3.12 at 1.8.0 even when bin/python is already 1.9.0)
            alt_py312 = alt_rv / "bin/python3.12"
            alt_py312.write_text("", encoding="utf-8")
            os.chmod(alt_py312, 0o755)
            (r1 / ".env").write_text(f"CODE_MOWER_PYTHON={alt_py312}\n", encoding="utf-8")
            chk_py312 = self_update.run_self_update(check=True, current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n" if argv[0].endswith("python3.12") else "code-mower 1.9.0\n", ""), env={"HOME": str(root)}, home=root)
            self.assertEqual((chk_py312["ok"], chk_py312["status"], chk_py312["update_available"], chk_py312["runner_venv"]["status"], chk_py312["runner_venv"]["current_version"]), (True, "update_available", True, "update_available", "1.8.0"))
            (r1 / ".env").write_text(f"CODE_MOWER_PYTHON={alt_rv / 'bin/python'}\nCODEX_AUDIT_VENV_PATH={rv}\n", encoding="utf-8")
            r2.mkdir(parents=True)
            (r2 / ".env").write_text(f"CODE_MOWER_PYTHON={rv / 'bin/python'}\n", encoding="utf-8")
            conflict = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root)
            self.assertEqual((conflict["ok"], conflict["status"], "conflicting runner venv" in conflict["error"]), (False, "runner_venv_failed", True))
            chk_conflict = self_update.run_self_update(check=True, current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root)
            self.assertEqual((chk_conflict["ok"], chk_conflict["status"]), (False, "runner_venv_failed"))
            # Invalid CODE_MOWER_PYTHON in runner .env fails closed in self-update instead of silently falling back to default venv
            (r2 / ".env").write_text(f"CODE_MOWER_PYTHON={root / 'deleted-venv/bin/python'}\n", encoding="utf-8")
            bad_py = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root)
            self.assertEqual((bad_py["ok"], bad_py["status"], "invalid CODE_MOWER_PYTHON" in bad_py["error"]), (False, "runner_venv_failed", True))
            # Ambient shell CODE_MOWER_PYTHON=/usr/bin/python3 on a host with NO runners does NOT break self-update or --check
            clean_home = root / "no-runners-home"
            clean_home.mkdir()
            sys_py_env = {"HOME": str(clean_home), "CODE_MOWER_PYTHON": "/usr/bin/python3"}
            sys_chk = self_update.run_self_update(check=True, current_version="1.9.0", install_info=pip_info, opener=pypi_190, env=sys_py_env, home=clean_home)
            sys_up = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, env=sys_py_env, home=clean_home)
            self.assertEqual((sys_chk["ok"], sys_chk["status"], sys_up["ok"], sys_up["status"], sys_up.get("runner_venv")), (True, "up_to_date", True, "up_to_date", None))

    def test_chained_sync_rules_and_runners_host_when_already_up_to_date(self) -> None:
        pypi_190 = _pypi_opener("1.9.0")
        pip_info = self_update.InstallInfo("pip", "/opt/venv/bin/python", "pip")
        with TemporaryDirectory() as tmp:
            root, repo_cwd, ssh_calls, remote_state = Path(tmp) / "home", Path(tmp) / "repo", [], {"ver": "1.8.0"}
            [(base / d).mkdir(parents=True) for base, dirs in ((root, (".gemini", ".claude", ".codex", ".grok")), (repo_cwd, (".grok", ".cursor"))) for d in dirs]

            def fake_run(argv, **_kw):
                if "--version" in argv:
                    return subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", "")
                ssh_calls.append(list(argv))
                self.assertEqual(argv[0], "ssh")
                before, remote_state["ver"] = remote_state["ver"], "1.9.0"
                return subprocess.CompletedProcess(argv, 0, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "upgrade", "ok": True, "status": "up_to_date" if before == "1.9.0" else "updated", "venv_path": "/opt/venv", "target": "1.9.0", "dry_run": False, "before_version": before, "after_version": "1.9.0", "affected_runners": ["r1", "r2"]}), "")

            env = {"HOME": str(root)}
            rep = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=fake_run, env=env, home=root, cwd=repo_cwd, sync_rules=True, runners_host="mini.example", runners_user="ops", runners_root="/opt/runners", runners_venv_path="/opt/venv")
            summary = self_update.render_update_summary(rep)
            second = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=fake_run, env=env, home=root, cwd=repo_cwd, sync_rules=True, runners_host="mini.example", runners_user="ops")
            self.assertEqual((rep["ok"], rep["status"], rep["verified"], rep["command"], [s["step"] for s in rep["steps"]], rep["steps"][0]["status"], rep["sync_rules"]["status"], rep["runners_host"]["status"], rep["runners_host"]["host"], len(ssh_calls), "ops@mini.example" in ssh_calls[0] and all(a in ssh_calls[0][-1] for a in ("--target 1.9.0", "--no-downgrade", "--runners-dir /opt/runners", "--venv-path /opt/venv")), all((root / rel).is_file() for rel in (".gemini/config/rules/code-mower-builder.md", ".claude/CLAUDE.md", ".codex/AGENTS.md", ".grok/RULES.md")), (repo_cwd / ".grok/RULES.md").exists() or (repo_cwd / ".cursor/AGENT.md").exists(), all(s in summary for s in ("sync_rules: updated", "--- Copy into Grok Bot ---", "runners_host: ops@mini.example 1.8.0 -> 1.9.0 (updated) [runners: r1, r2]")), second["ok"], second["status"], second["sync_rules"]["status"], second["runners_host"]["status"]), (True, "updated", True, None, ["cli", "runners_host", "sync_rules"], "up_to_date", "updated", "updated", "ops@mini.example", 2, True, True, False, True, True, "up_to_date", "up_to_date", "up_to_date"))

    def test_chained_post_upgrade_uses_installed_cli_and_skips_on_verification_failure(self) -> None:
        pypi_190 = _pypi_opener("1.9.0")
        with TemporaryDirectory() as tmp:
            root, calls, pending, fail_calls = Path(tmp), [], {}, []
            pip_info = self_update.InstallInfo("pip", str(root / "venv/bin/python"), "pip")

            def fake_run(argv, env=None, **_kw):
                calls.append((list(argv), env))
                if "--version" in argv:
                    return subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", "")
                if argv[-3:] == ["agent", "sync-rules", "--json"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"schema": "code_mower.agent_sync_rules.v1", "ok": True, "drifted_count": 0, "audit_runner_detected": False, "results": [{"tool": "antigravity", "kind": "local", "status": "updated", "changed": True, "drifted": False}, {"tool": "grok_bot", "kind": "hosted", "status": "updated", "changed": True, "state_key": "grok_bot", "sha256": "abc123"}]}), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "upgrade", "ok": True, "status": "updated", "venv_path": "/opt/venv", "target": "1.9.0", "dry_run": False, "before_version": "1.8.0", "after_version": "1.9.0", "affected_runners": ["r1"]}) if argv[0] == "ssh" else "ok\n", "")

            with self_update.ExitStack() as lock_stack:
                rep = self_update.run_self_update(current_version="1.8.0", install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root), "PYTHONPATH": "/tmp/stale"}, home=root, cwd=root, sync_rules=True, runners_host="runner.example", _sync_pending_out=pending, _sync_lock_stack=lock_stack)
            sync_call = next(c for c in calls if c[0][-3:] == ["agent", "sync-rules", "--json"])
            bad = self_update.run_self_update(current_version="1.8.0", install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: (fail_calls.append(list(argv)), subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n" if "--version" in argv else "ok\n", ""))[1], env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True, runners_host="runner.example")
            self.assertEqual((rep["ok"], rep["status"], rep["verified"], rep["sync_rules"]["status"], rep["runners_host"]["status"], pending, sync_call[0][:3], sync_call[0][4], "PYTHONPATH" in (sync_call[1] or {}), Path((sync_call[1] or {})["CODE_MOWER_CONFIG_DIR"]) == Path((sync_call[1] or {})["CODE_MOWER_CONFIG_DIR"]).resolve(), bad["ok"], bad["status"], bad["verified"], bad["sync_rules"]["status"], bad["runners_host"]["status"], any(c[0] == "ssh" or "sync-rules" in c for c in fail_calls)), (True, "updated", True, "updated", "updated", {"grok_bot": "abc123"}, [pip_info.executable, "-P", "-c"], "1.9.0", False, True, False, "verification_failed", False, "skipped", "skipped", False))

    def test_chained_dry_run_check_mixed_versions_and_downgrade_guard(self) -> None:
        pypi_190 = _pypi_opener("1.9.0")
        with TemporaryDirectory() as tmp:
            root, rv, pip_info, remote_vers = Path(tmp), Path(tmp) / ".local/share/code-mower/audit-runner-venv", self_update.InstallInfo("pip", str(Path(tmp) / "cli/bin/python"), "pip"), {"primary": "1.8.0", "r2": "1.8.0"}
            [(root / d).mkdir(parents=True) for d in (".gemini", ".grok", ".local/share/code-mower/audit-runner-venv/bin")]
            (rv / "pyvenv.cfg").write_text("home = /usr/bin\ninclude-system-site-packages = true\n", encoding="utf-8"), (rv / "bin/python").write_text("", encoding="utf-8"), os.chmod(rv / "bin/python", 0o755)

            def fake_run(argv, **_kw):
                if "--version" in argv:
                    return subprocess.CompletedProcess(argv, 0, f"code-mower {remote_vers['primary']}\n", "")
                if argv[0] == "ssh":
                    self.assertIn("--no-downgrade", argv[-1])
                    if remote_vers["r2"] == "2.0.0":
                        return subprocess.CompletedProcess(argv, 1, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "upgrade", "ok": False, "status": "ahead_of_target", "venv_path": "/opt/venv", "target": "1.9.0", "dry_run": "--dry-run" in argv[-1], "before_version": "2.0.0", "after_version": "2.0.0", "affected_runners": ["r1", "r2"], "version_drift": True, "error": "runner venv (2.0.0) is ahead of target (1.9.0)"}), "")
                    self.assertIn("--dry-run", argv[-1])
                    need = remote_vers["primary"] != "1.9.0" or remote_vers["r2"] != "1.9.0"
                    cmds = [["/opt/venv/bin/python", "-P", "-m", "pip", "install", "--upgrade", "code-mower==1.9.0"]] if need else []
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "upgrade", "ok": True, "status": "dry_run", "venv_path": "/opt/venv", "target": "1.9.0", "dry_run": True, "before_version": min(remote_vers.values()), "after_version": None, "affected_runners": ["r1", "r2"], "command": cmds[0] if cmds else None, "commands": cmds, "update_available": need}), "")
                raise AssertionError(f"unexpected mutating command in dry-run/check: {argv}")

            dr, dr_no_writes = self_update.run_self_update(current_version="1.8.0", dry_run=True, install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True, runners_host="mini.example"), not ((root / ".gemini/config/rules/code-mower-builder.md").exists() or (root / ".config/code-mower/agent-rules-state.json").exists())
            chk = self_update.run_self_update(current_version="1.9.0", check=True, install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True, runners_host="mini.example")
            (hosted_only := Path(tmp) / "hosted-only").mkdir()
            chk_hosted = self_update.run_self_update(current_version="1.9.0", check=True, skip_runner_venv=True, install_info=pip_info, opener=pypi_190, env={"HOME": str(hosted_only)}, home=hosted_only, sync_rules=True)
            self_update.run_self_update(current_version="1.9.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", ""), env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True)
            remote_vers.update({"primary": "1.9.0", "r2": "1.9.0"})
            chk_clean, dr_clean = self_update.run_self_update(current_version="1.9.0", check=True, install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True, runners_host="mini.example"), self_update.run_self_update(current_version="1.9.0", dry_run=True, install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True, runners_host="mini.example")
            dr_local_ahead = self_update.run_self_update(current_version="1.9.0", dry_run=True, install_info=pip_info, opener=pypi_190, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 2.0.0\n", ""), env={"HOME": str(root)}, home=root)
            with mock.patch.object(runners.subprocess, "run", side_effect=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 2.0.0\n", "")), redirect_stdout(r_out := io.StringIO()):
                r_rc = runners.main(["upgrade", "--venv-path", str(rv), "--target", "1.9.0", "--no-downgrade", "--json"])
            self.assertEqual((dr["ok"], dr["status"], dr["dry_run"], dr["update_available"], dr["sync_rules"]["status"], dr["runners_host"]["status"], dr["sync_rules"]["template_version"], "code-mower==1.9.0" in dr["command"], dr_no_writes, all(t in self_update.render_update_summary(dr) for t in ("dry_run: true", "planned_command:", "planned_runners_host (mini.example):", "note: preview uses currently installed CLI (1.8.0)")), chk["ok"], chk["status"], chk["update_available"], chk["sync_rules"]["status"], chk["runners_host"]["status"], chk_hosted["ok"], chk_hosted["status"], chk_hosted["update_available"], chk_hosted["sync_rules"]["status"], chk_clean["ok"], chk_clean["status"], chk_clean["update_available"], dr_clean["ok"], dr_clean["status"], dr_clean["update_available"], dr_clean["runners_host"]["commands"], dr_clean["runner_venv"]["commands"], dr_local_ahead["ok"], dr_local_ahead["status"], dr_local_ahead["runner_venv"]["status"], r_rc, json.loads(r_out.getvalue())["status"]), (True, "dry_run", True, True, "dry_run", "dry_run", "1.8.0", True, True, True, True, "update_available", True, "drifted", "update_available", True, "update_available", True, "drifted", True, "up_to_date", False, True, "dry_run", False, [], [], False, "runner_venv_failed", "ahead_of_target", 1, "ahead_of_target"))
            self.assertRaises(runners.RunnerError, runners.upgrade_runner_venv, venv_path=rv, target="latest", allow_downgrade=False, home=root, env={"HOME": str(root)})
            for bad_rc, bad_out, bad_err in ((1, "", "python crashed\n"), (1, "", "ModuleNotFoundError: No module named 'yaml'\n"), (1, "", "ModuleNotFoundError: No module named 'code_mower.cli'\n"), (0, "code-mower 1.9.0+local\n", "")):
                bad_probe_run = lambda argv, _rc=bad_rc, _o=bad_out, _e=bad_err, **_kw: subprocess.CompletedProcess(argv, _rc, _o, _e)  # noqa: E731
                pf, cpf = runners.upgrade_runner_venv(venv_path=rv, target="1.9.0", allow_downgrade=False, home=root, env={"HOME": str(root)}, run=bad_probe_run), self_update.run_self_update(current_version="1.9.0", check=True, install_info=pip_info, opener=pypi_190, env={"HOME": str(root)}, home=root, run=bad_probe_run)
                self.assertEqual((pf["ok"], pf["status"], cpf["ok"], cpf["runner_venv"]["status"]), (False, "probe_failed", False, "probe_failed"))
            (rv / "lib/python3.12/site-packages/code_mower_extra-1.0.0.dist-info").mkdir(parents=True)
            empty_dr = runners.upgrade_runner_venv(venv_path=rv, target="1.9.0", dry_run=True, allow_downgrade=False, home=root, env={"HOME": str(root)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, "", "No module named 'code_mower'\n"))
            old_cli_calls: list[str] = []
            if os.name == "posix":
                os.chmod(rv / "pyvenv.cfg", 0o444), os.chmod(rv, 0o555)
                try:
                    ro_ok, ro_cli = runners.upgrade_runner_venv(venv_path=rv, target="1.9.0", allow_downgrade=False, home=root, env={"HOME": str(root)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", "")), self_update.run_self_update(current_version="1.8.0", version="1.9.0", skip_runner_venv=True, install_info=self_update.InstallInfo("pip", str(rv / "bin/python"), "pip"), opener=pypi_190, env={"HOME": str(root)}, home=root, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if "--version" in argv else "ok\n", ""))
                    with runners._venv_upgrade_lock(rv, timeout_seconds=0.1), mock.patch.object(runners, "UPGRADE_TIMEOUT", 0.01), mock.patch.object(self_update, "INSTALLER_TIMEOUT", 0.01):
                        self.assertRaises(runners.RunnerError, runners.upgrade_runner_venv, venv_path=rv, target="1.9.0", allow_downgrade=False, home=root, env={"HOME": str(root)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
                        self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, current_version="1.8.0", version="1.9.0", skip_runner_venv=True, install_info=self_update.InstallInfo("pip", str(rv / "bin/python"), "pip"), opener=pypi_190, env={"HOME": str(root)}, home=root, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if "--version" in argv else "ok\n", ""))
                    (custom_tool := root / "custom-slot/my-tool").parent.mkdir(parents=True)
                    with runners._venv_upgrade_lock(custom_tool, timeout_seconds=0.1), mock.patch.object(runners, "UPGRADE_TIMEOUT", 0.01), mock.patch.object(self_update, "INSTALLER_TIMEOUT", 0.01):
                        self.assertRaisesRegex(runners.RunnerError, "unable to lock", runners.upgrade_runner_venv, venv_path=custom_tool, target="1.9.0", allow_downgrade=False, home=root, env={"HOME": str(root)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
                        (custom_tool / "bin").mkdir(parents=True), (custom_tool / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8"), (custom_tool / "bin/python").write_text("", encoding="utf-8"), os.chmod(custom_tool / "bin/python", 0o755)
                        self.assertRaisesRegex(runners.RunnerError, "unable to lock", runners.upgrade_runner_venv, venv_path=custom_tool, target="1.9.0", allow_downgrade=False, home=root, env={"HOME": str(root)}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.8.0\n", ""))
                        self.assertRaisesRegex(self_update.SelfUpdateError, "timed out", self_update.run_self_update, current_version="1.8.0", version="1.9.0", skip_runner_venv=True, install_info=self_update.InstallInfo("uv", str(custom_tool / "bin/python"), "uv"), opener=pypi_190, which=lambda n: f"/usr/bin/{n}", env={"HOME": str(root)}, home=root, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n" if "--version" in argv else "ok\n", ""))
                    self.assertEqual((ro_ok["ok"], ro_ok["status"], ro_cli["ok"], ro_cli["status"]), (True, "up_to_date", True, "updated"))
                finally:
                    os.chmod(rv, 0o755), os.chmod(rv / "pyvenv.cfg", 0o644)
            legacy_cmd = ["/opt/venv/bin/python", "-P", "-m", "pip", "install", "--upgrade", "code-mower==1.9.0"]
            leg_dr = self_update.run_self_update(current_version="1.9.0", version="1.9.0", dry_run=True, skip_runner_venv=True, install_info=pip_info, opener=pypi_190, env={"HOME": str(root)}, home=root, runners_host="mini.example", run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "status", "ok": True, "venv_path": "/opt/venv", "venv_exists": True, "venv_version": "1.9.0", "runners": [{"name": "r0", "code_mower_runner": True}, {"name": "r1", "code_mower_runner": True, "venv_version": "1.9.0"}], "issues": []} if "runners status" in argv[-1] else {"schema_version": runners.SCHEMA_VERSION, "action": "upgrade", "ok": True, "status": "dry_run", "venv_path": "/opt/venv", "target": "1.9.0", "dry_run": True, "before_version": "1.9.0", "after_version": None, "affected_runners": ["r0", "r1"], "command": legacy_cmd, "commands": [legacy_cmd]}), ""))
            leg_inc = self_update.run_self_update(current_version="1.9.0", version="1.9.0", dry_run=True, skip_runner_venv=True, install_info=pip_info, opener=pypi_190, env={"HOME": str(root)}, home=root, runners_host="mini.example", run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "status", "ok": True, "venv_path": "/opt/venv", "venv_exists": True, "venv_version": "1.9.0", "runners": [{"name": "r1", "code_mower_runner": True, "venv_version": None}], "issues": []} if "runners status" in argv[-1] else {"schema_version": runners.SCHEMA_VERSION, "action": "upgrade", "ok": True, "status": "dry_run", "venv_path": "/opt/venv", "target": "1.9.0", "dry_run": True, "before_version": "1.9.0", "after_version": None, "affected_runners": ["r1"], "command": legacy_cmd, "commands": [legacy_cmd]}), ""))
            old_cli = self_update.run_self_update(current_version="1.9.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_190, env={"HOME": str(root)}, home=root, runners_host="mini.example", run=lambda argv, **_kw: (old_cli_calls.append(argv[-1]), subprocess.CompletedProcess(argv, 2, "", "error: unrecognized arguments: --no-downgrade\n"))[1])
            remote_vers["r2"] = "1.8.0"
            chk_mix, dr_mix = self_update.run_self_update(current_version="1.9.0", check=True, skip_runner_venv=True, install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root, runners_host="mini.example"), self_update.run_self_update(current_version="1.9.0", dry_run=True, skip_runner_venv=True, install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root, runners_host="mini.example")
            remote_vers["r2"] = "2.0.0"
            no_down = self_update.run_self_update(current_version="1.9.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_190, run=fake_run, env={"HOME": str(root)}, home=root, runners_host="mini.example")
            self.assertEqual((empty_dr["ok"], empty_dr["status"], empty_dr["update_available"], leg_dr["ok"], leg_dr["runners_host"]["update_available"], leg_dr["runners_host"]["command"], leg_dr["runners_host"]["commands"], "planned_runners_host" in self_update.render_update_summary(leg_dr), leg_inc["ok"], leg_inc["runners_host"]["status"], old_cli["ok"], old_cli["status"], len(old_cli_calls), "does not support --no-downgrade" in old_cli["error"], chk_mix["update_available"], chk_mix["runners_host"]["status"], dr_mix["update_available"], no_down["ok"], no_down["status"], no_down["verified"], no_down["runners_host"]["status"]), (True, "dry_run", True, True, False, None, [], False, False, "probe_failed", False, "runners_host_failed", 1, True, True, "update_available", True, False, "runners_host_failed", True, "ahead_of_target"))

    def test_chained_partial_failures_and_cli_flag_validation(self) -> None:
        pypi_190, pip_info = _pypi_opener("1.9.0"), self_update.InstallInfo("pip", "/opt/venv/bin/python", "pip")
        with TemporaryDirectory() as tmp:
            ((root := Path(tmp)) / ".claude").mkdir()
            (root / ".claude/CLAUDE.md").write_text("<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\nonly begin\n", encoding="utf-8")
            ssh_ok, ssh_fail = (lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", "") if "--version" in argv else subprocess.CompletedProcess(argv, 0, json.dumps({"schema_version": runners.SCHEMA_VERSION, "action": "status", "ok": True, "venv_path": "/opt/venv", "venv_exists": True, "venv_version": "1.8.0", "runners": [{"name": "r1", "code_mower_runner": True, "venv_version": "1.8.0"}], "issues": []} if "runners status" in argv[-1] else {"schema_version": runners.SCHEMA_VERSION, "action": "upgrade", "ok": True, "status": "updated", "venv_path": "/opt/venv", "target": "1.9.0", "dry_run": False, "before_version": "1.8.0", "after_version": "1.9.0", "affected_runners": ["r1"]}), "")), (lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 1.9.0\n", "") if "--version" in argv else subprocess.CompletedProcess(argv, 255, "", "ssh: connection refused\n"))
            sr_fail, both_fail = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=ssh_ok, env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True, runners_host="mini.example"), self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=ssh_fail, env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True, runners_host="mini.example")
            (root / ".claude/CLAUDE.md").write_text("", encoding="utf-8")
            rh_fail = self_update.run_self_update(current_version="1.9.0", install_info=pip_info, opener=pypi_190, run=ssh_fail, env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True, runners_host="mini.example")
            self.assertEqual((sr_fail["ok"], sr_fail["status"], sr_fail["verified"], sr_fail["sync_rules"]["ok"], sr_fail["runners_host"]["ok"], both_fail["ok"], both_fail["status"], "sync_rules:" in both_fail["error"], "runners_host:" in both_fail["error"], rh_fail["ok"], rh_fail["status"], rh_fail["verified"], rh_fail["sync_rules"]["ok"], rh_fail["runners_host"]["ok"], "runners_host: mini.example error" in self_update.render_update_summary(rh_fail)), (False, "sync_rules_failed", True, False, True, False, "partial_failure", True, True, False, "runners_host_failed", True, True, False, True))
            self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, install_info=self_update.InstallInfo("editable", "/opt/src/.venv/bin/python", "editable", editable=True), opener=pypi_190, env={"HOME": str(root)}, home=root, cwd=root, sync_rules=True)
            with mock.patch.dict(os.environ, {"HOME": str(root)}, clear=False), mock.patch.object(self_update, "detect_installation", return_value=pip_info), mock.patch.object(self_update, "_default_pypi_opener", side_effect=pypi_190), mock.patch.object(self_update.subprocess, "run", side_effect=ssh_fail), mock.patch.object(self_update, "__version__", "1.9.0"), redirect_stdout(out := io.StringIO()), redirect_stderr(err := io.StringIO()):
                rc_json, rc_txt = cli.main(["self-update", "--sync-rules", "--runners-host", "mini.example", "--runners-user", "ops", "--runners-root", "/opt/runners", "--json"]), cli.main(["self-update", "--sync-rules", "--runners-host", "mini.example"])
            payload, no_pypi = json.loads(out.getvalue()), mock.Mock(side_effect=AssertionError("must not query PyPI on invalid flags"))
            self.assertEqual((rc_json, rc_txt, payload["ok"], payload["status"], payload["runners_host"]["host"], "status: runners_host_failed" in err.getvalue()), (1, 1, False, "runners_host_failed", "ops@mini.example", True))
            for bad_args in (["--runners-user", "ops"], ["--runners-root", "/opt/runners"], ["--runners-host", "ops@mini.example", "--runners-user", "ops"], ["--runners-host=-oProxyCommand=evil"], ["--runners-host", "mini.example", "--runners-user=-evil"], ["--runners-host", "mini.example", "--runners-root=-bad"]):
                with mock.patch.object(self_update, "_default_pypi_opener", no_pypi), redirect_stdout(j_out := io.StringIO()):
                    self.assertEqual((cli.main(["self-update", *bad_args, "--json"]), json.loads(j_out.getvalue())["status"]), (1, "error"), bad_args)
            no_pypi.assert_not_called()

    def test_pipx_benign_metadata_handling_and_safety_guards(self) -> None:
        with TemporaryDirectory() as tmp:
            pipx_home, venv_root = Path(tmp) / "pipx", Path(tmp) / "pipx/venvs/code-mower"
            (venv_root / "bin").mkdir(parents=True); (venv_root / "bin/python").write_text("", encoding="utf-8")  # noqa: E702
            info, env_map = self_update.InstallInfo("pipx", str(venv_root / "bin/python"), "detected pipx environment"), {"PIPX_HOME": str(pipx_home)}
            for meta, exp_head, exp_spec in (
                ({"backend": "uv", "main_package": {"package": "code-mower", "package_or_url": "code-mower == 1.15.0", "pip_args": ["", "  "], "include_dependencies": False, "pinned": False}, "injected_packages": {}, "venv_args": ["--without-pip", ""]}, ["pipx", "install", "--backend", "uv", "--force"], "code-mower==1.16.0"),
                ({"main_package": {"package": "code-mower", "package_or_url": "code_mower", "pip_args": ""}, "injected_packages": {}, "venv_args": ""}, ["pipx", "install", "--force"], "code-mower==1.16.0"),
                ({"main_package": {"package": "code-mower", "package_or_url": "code-mower [coworker] == 1.15.0", "pip_args": None}, "injected_packages": {}, "venv_args": None}, ["pipx", "install", "--force"], "code-mower[coworker]==1.16.0"),
            ):
                (venv_root / "pipx_metadata.json").write_text(json.dumps(meta), encoding="utf-8")
                cmd = self_update.build_update_command(info, "1.16.0", which=lambda n: f"/usr/bin/{n}", env=env_map)
                self.assertEqual((cmd[: len(exp_head)], cmd[-2:], cmd.count("--pip-args=--no-cache-dir")), (exp_head, ["--pip-args=--no-cache-dir", exp_spec], 1))
            for preserved_pip_args in (["--no-cache-dir"], ["--no-cache-dir", "", " --no-cache-dir "], "--no-cache-dir"):
                (venv_root / "pipx_metadata.json").write_text(json.dumps({"main_package": {"package": "code-mower", "package_or_url": "code-mower==1.15.0", "pip_args": preserved_pip_args}, "injected_packages": {}}), encoding="utf-8")
                cmd = self_update.build_update_command(info, "1.16.0", which=lambda n: f"/usr/bin/{n}", env=env_map)
                self.assertEqual((cmd[-2:], cmd.count("--pip-args=--no-cache-dir")), (["--pip-args=--no-cache-dir", "code-mower==1.16.0"], 1))
            for meta in (
                {"backend": "custom", "main_package": {"package": "code-mower"}}, {"main_package": {"package": "code-mower", "pinned": True}}, {"main_package": {"package": "code-mower"}, "pinned": True},
                {"main_package": {"package": "code-mower"}, "venv_args": ["--system-site-packages"]}, {"main_package": {"package": "code-mower"}, "venv_args": ["--without-pip", "--system-site-packages"]},
                {"main_package": {"package": "code-mower", "pip_args": ["--no-deps"]}}, {"main_package": {"package": "code-mower", "pip_args": ["--no-cache-dir", "--no-deps"]}}, {"main_package": {"package": "code-mower", "pip_args": "--no-cache-dir --no-deps"}},
                {"main_package": {"package": "code-mower", "package_or_url": "code-mower >= 1.14.0, < 2.0"}}, {"main_package": {"package": "code-mower", "package_or_url": "code-mower==1.15.0+local"}},
                {"main_package": {"package": "code-mower", "package_or_url": "code-mower==1.15.0; python_version >= '3.12'"}}, {"main_package": {"package": "code-mower", "package_or_url": 123}},
            ):
                (venv_root / "pipx_metadata.json").write_text(json.dumps(meta), encoding="utf-8"); self.assertRaises(self_update.SelfUpdateError, self_update.build_update_command, info, "1.16.0", which=lambda n: f"/usr/bin/{n}", env=env_map)  # noqa: E702

    def test_uv_and_pipx_cache_hygiene_overrides_env_and_renders_dry_run(self) -> None:
        pypi_230 = _pypi_opener("2.3.0")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            uv_dir, uv_bin, pipx_home = root / "uv/tools", root / "uv/bin", root / "pipx"
            uv_root, pipx_root = uv_dir / "code-mower", pipx_home / "venvs/code-mower"
            for d in (uv_root / "bin", uv_bin, pipx_root / "bin"):
                d.mkdir(parents=True)
            for b in (uv_root / "bin/code-mower", pipx_root / "bin/code-mower"):
                b.write_text("", encoding="utf-8")
            (uv_root / "uv-receipt.toml").write_text(f'[tool]\nrequirements = [{{ name = "code-mower" }}]\nentrypoints = [{{ name = "code-mower", install-path = "{uv_bin / "code-mower"}" }}]\n', encoding="utf-8")
            (pipx_root / "pipx_metadata.json").write_text(json.dumps({"backend": "uv", "main_package": {"package": "code-mower", "package_or_url": "code-mower==2.2.0", "pip_args": []}, "injected_packages": {}}), encoding="utf-8")
            for method, exe, env_in in (("uv", uv_root / "bin/python", {"UV_NO_CACHE": "0"}), ("pipx", pipx_root / "bin/python", {"PIPX_HOME": str(pipx_home), "UV_NO_CACHE": "0"})):
                info = self_update.InstallInfo(method, str(exe), f"detected {method}")
                dr = self_update.run_self_update(current_version="2.2.0", dry_run=True, skip_runner_venv=True, install_info=info, opener=pypi_230, which=lambda n: f"/usr/bin/{n}", env=env_in)
                self.assertEqual((dr["ok"], dr["status"], dr["command_env"]["UV_NO_CACHE"]), (True, "dry_run", "1"))
                self.assertIn("planned_command: UV_NO_CACHE=1 ", self_update.render_update_summary(dr))
                seen_envs: list[dict[str, str]] = []
                live = self_update.run_self_update(current_version="2.2.0", skip_runner_venv=True, install_info=info, opener=pypi_230, which=lambda n: f"/usr/bin/{n}", env=env_in, run=lambda argv, env=None, _e=seen_envs, **_kw: (_e.append(dict(env or {})), subprocess.CompletedProcess(argv, 0, "code-mower 2.3.0\n" if "--version" in argv else "ok\n", ""))[1])
                self.assertEqual((live["ok"], live["status"], live["command_env"]["UV_NO_CACHE"], seen_envs[0]["UV_NO_CACHE"]), (True, "updated", "1", "1"))
                if method == "pipx":
                    self.assertIn("--backend", live["command"])
                    self.assertIn("--pip-args=--no-cache-dir", live["command"])

    def test_refresh_flag_sends_no_cache_header_on_json_and_simple_index(self) -> None:
        seen_headers, base_open = [], _pypi_opener("9.9.0")
        def routing_opener(req, *, timeout, context):
            seen_headers.append((req.full_url, req.get_header("Cache-control"), req.get_header("Accept")))
            return base_open(req, timeout=timeout, context=context)
        with TemporaryDirectory() as tmp:
            (pip_exe := Path(tmp) / "venv/bin/python").parent.mkdir(parents=True)
            pip_info = self_update.InstallInfo("pip", str(pip_exe), "pip")
            rep_no_refresh = self_update.run_self_update(check=True, current_version="3.2.0", install_info=pip_info, opener=routing_opener)
            self.assertEqual((rep_no_refresh["status"], seen_headers[-1]), ("update_available", (self_update.PYPI_JSON_URL, None, "application/json")))
            seen_headers.clear()
            with mock.patch.object(self_update, "detect_installation", return_value=pip_info), mock.patch.object(self_update, "_default_pypi_opener", side_effect=routing_opener), mock.patch.object(self_update.subprocess, "run", side_effect=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 9.9.0\n" if "--version" in argv else "ok\n", "")), redirect_stdout(out := io.StringIO()):
                rc = cli.main(["self-update", "--refresh", "--version", "9.9.0", "--skip-runner-venv", "--json"])
            payload = json.loads(out.getvalue())
            self.assertEqual((rc, payload["ok"], payload["status"], payload["new_version"], "--no-cache-dir" in payload["command"], seen_headers), (0, True, "updated", "9.9.0", True, [(self_update.PYPI_JSON_URL, "no-cache", "application/json"), (self_update.PYPI_SIMPLE_URL, "no-cache", self_update.PYPI_SIMPLE_JSON_ACCEPT)]))

    def test_wait_for_pypi_simple_index_json_html_backoff_and_security_guards(self) -> None:
        self.assertTrue(all(self_update._filename_matches_version(g, "3.3.0") for g in ("code_mower-3.3.0-py3-none-any.whl", "code-mower-3.3.0-1-py3-none-any.whl", "code_mower-3.3.0.tar.gz", "code-mower-3.3.0.tar.gz", "code_mower-3.3.0.zip")))
        self.assertFalse(any(self_update._filename_matches_version(b, "3.3.0") for b in ("code_mower-3.3.0rc1-py3-none-any.whl", "code_mower-3.3.0.post1.tar.gz", "code_mower_extra-3.3.0-py3-none-any.whl", "code_mower-3.3.0-py3-none-any.whl.metadata", "dir/code_mower-3.3.0.tar.gz", "code_mower-3.3.0-py3.whl")))
        self.assertFalse(any(self_update._is_safe_file_url(u) for u in ("", "#frag", "?q=1", "https://files.pythonhosted.org/", "https://u:p@files.pythonhosted.org/a.whl", "https://files.pythonhosted.org/a b.whl", "https://[bad/a.whl", "http://evil.example/a.whl", "//evil.example/a.whl", "javascript:alert(1)")))

        clock, sleeps, calls = [0.0], [], [0]
        def json_backoff_opener(req, *, timeout, context):
            calls[0] += 1
            if calls[0] == 1:
                return _simple_resp([
                    {"filename": "code_mower-3.2.0-py3-none-any.whl", "url": "https://files.pythonhosted.org/a.whl", "yanked": False},
                    *({"filename": "code_mower-3.3.0-py3-none-any.whl", "url": f"https://files.pythonhosted.org/y{i}/code_mower-3.3.0-py3-none-any.whl", "yanked": y} for i, y in enumerate((True, "", 0, None))),
                    *({"filename": "code-mower-3.3.0.tar.gz", "url": u, "yanked": False} for u in ("#fragment", "https://files.pythonhosted.org/code-mower-3.2.0.tar.gz", "//evil.example/code-mower-3.3.0.tar.gz")),
                ], ct=f"{self_update.PYPI_SIMPLE_JSON_ACCEPT}; charset=utf-8")
            if calls[0] == 2:
                raise urllib.error.HTTPError(self_update.PYPI_SIMPLE_URL, 503, "Service Unavailable", {}, io.BytesIO(b""))
            return _simple_resp([{"filename": "code-mower-3.3.0.tar.gz", "url": "https://files.pythonhosted.org/code-mower-3.3.0.tar.gz", "yanked": False}])
        res = self_update.wait_for_pypi_simple_index("3.3.0", refresh=True, timeout=30.0, max_attempts=5, initial_delay=2.0, max_delay=3.0, opener=json_backoff_opener, sleep=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s))[0], monotonic=lambda: clock[0])
        self.assertEqual((res["ok"], res["attempts"], res["format"], res["files"], sleeps), (True, 3, "json", ["code-mower-3.3.0.tar.gz"], [2.0, 3.0]))

        html_calls, html_sleeps = [0], []
        html_bodies = [
            b'<html><body><a href="https://files.pythonhosted.org/code_mower-3.3.0.tar.gz#sha256=1" data-yanked="false">y</a><a href="#code_mower-3.3.0.tar.gz">frag</a><a href="http://evil.example/code_mower-3.3.0.tar.gz">bad</a></body></html>',
            b'<html><body><a href="https://files.pythonhosted.org/code_mower-3.3.0-py3-none-any.whl#sha256=abc">code_mower-3.3.0-py3-none-any.whl</a></body></html>',
        ]
        html_res = self_update.wait_for_pypi_simple_index("3.3.0", timeout=10.0, max_attempts=3, initial_delay=1.0, max_delay=2.0, opener=lambda *_a, **_kw: _fake_raw_resp(html_bodies[(html_calls.__setitem__(0, html_calls[0] + 1), html_calls[0] - 1)[1]], content_type="text/html; charset=utf-8"), sleep=html_sleeps.append, monotonic=lambda: 0.0)
        self.assertEqual((html_res["format"], html_res["attempts"], html_res["files"], html_sleeps), ("html", 2, ["code_mower-3.3.0-py3-none-any.whl"], [1.0]))

        t_clock, t_sleeps, t_calls = [0.0], [], [0]
        with self.assertRaisesRegex(self_update.SelfUpdateError, "did not propagate code-mower==3.3.0"):
            self_update.wait_for_pypi_simple_index("3.3.0", timeout=5.0, max_attempts=8, initial_delay=2.0, max_delay=10.0, opener=lambda *_a, **_kw: (t_calls.__setitem__(0, t_calls[0] + 1), _simple_resp([]))[1], sleep=lambda s: (t_sleeps.append(s), t_clock.__setitem__(0, t_clock[0] + s))[0], monotonic=lambda: t_clock[0])
        self.assertEqual((t_calls[0], t_sleeps, t_clock[0]), (3, [2.0, 2.0], 4.0))

        d_clock = [0.0]
        class _SlowStream(io.BytesIO):
            def read(self, size: int = -1) -> bytes:
                d_clock[0] += 3.0
                return super().read(size)
            read1 = read
        for fn, body_prefix in (
            (lambda op: self_update.wait_for_pypi_simple_index("3.3.0", timeout=5.0, max_attempts=2, initial_delay=0.0, opener=op, sleep=lambda _s: None, monotonic=lambda: d_clock[0]), b'{"name":"code-mower","files":[]}'),
            (lambda op: self_update.fetch_pypi_version("3.3.0", timeout=5.0, opener=op, monotonic=lambda: d_clock[0]), b'{"info":{"version":"3.3.0"},"releases":{}}'),
        ):
            d_clock[0] = 0.0
            self.assertRaisesRegex(self_update.SelfUpdateError, "deadline exceeded", fn, lambda *_a, _b=body_prefix, **_kw: _SlowStream(_b + b" " * 70000))

        body = json.dumps({"name": "code-mower", "files": [{"filename": "code_mower-3.3.0-py3-none-any.whl", "url": "https://files.pythonhosted.org/packages/code_mower-3.3.0-py3-none-any.whl", "yanked": False}]}).encode("utf-8")
        for content_len, expect_ok in ((len(body), True), (len(body) + 50, False)):
            s_wr, s_rd = socket.socketpair()
            with s_wr, s_rd:
                s_wr.sendall(f"HTTP/1.1 200 OK\r\nContent-Type: {self_update.PYPI_SIMPLE_JSON_ACCEPT}\r\nContent-Length: {content_len}\r\nConnection: close\r\n\r\n".encode("ascii") + body)
                s_wr.close()
                real_resp = http.client.HTTPResponse(s_rd)
                real_resp.begin()
                real_resp.url = self_update.PYPI_SIMPLE_URL
                if expect_ok:
                    self.assertEqual(self_update.wait_for_pypi_simple_index("3.3.0", timeout=5.0, max_attempts=1, opener=lambda *_a, _r=real_resp, **_kw: _r)["files"], ["code_mower-3.3.0-py3-none-any.whl"])
                else:
                    self.assertRaisesRegex(self_update.SelfUpdateError, "IncompleteRead", self_update.wait_for_pypi_simple_index, "3.3.0", timeout=5.0, max_attempts=1, opener=lambda *_a, _r=real_resp, **_kw: _r)

        from code_mower import worker as cm_worker, worker_drain as cm_worker_drain
        with mock.patch.object(cm_worker_drain, "_build_deadline_opener", return_value=mock.Mock(handlers=[], open=mock.Mock(side_effect=cm_worker.WorkerControlPlaneError("redirect", status_code=302)))):
            self.assertRaisesRegex(self_update.SelfUpdateError, "HTTP 302", self_update._default_pypi_opener, self_update.urllib.request.Request(self_update.PYPI_SIMPLE_URL), timeout=5.0, context=ssl.create_default_context())
        for idx, bad_opener in enumerate((
            lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.HTTPError(self_update.PYPI_SIMPLE_URL, 302, "Found", {}, io.BytesIO(b""))),
            lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.URLError(ssl.SSLError("cert failed"))),
            lambda *_a, **_kw: _fake_raw_resp(b"x" * (self_update.MAX_PYPI_BYTES + 1), content_type=self_update.PYPI_SIMPLE_JSON_ACCEPT),
            lambda *_a, **_kw: _simple_resp([], url="https://evil.example/simple/code-mower/"),
            lambda *_a, **_kw: _simple_resp([], name="other-pkg"),
            lambda *_a, **_kw: _fake_raw_resp(b"plain text", content_type="text/plain"),
        )):
            seen_calls, seen_sleeps = [0], []
            self.assertRaises(self_update.SelfUpdateError, self_update.wait_for_pypi_simple_index, "3.3.0", timeout=10.0, max_attempts=4, initial_delay=1.0, opener=lambda *a, _fn=bad_opener, _c=seen_calls, **kw: (_c.__setitem__(0, _c[0] + 1), _fn(*a, **kw))[1], sleep=seen_sleeps.append, monotonic=lambda: 0.0)
            self.assertEqual((seen_calls[0], seen_sleeps), (1, []), msg=f"case {idx} must not retry")
        for bad_kw in ({"max_attempts": 0}, {"timeout": float("nan")}, {"timeout": True}, {"initial_delay": False}):
            self.assertRaises(ValueError, self_update.wait_for_pypi_simple_index, "3.3.0", **bad_kw)

        # Retry attempts send Cache-Control: no-cache even with refresh=False, and honor Retry-After within budget.
        ra_headers, ra_sleeps, ra_calls = [], [], [0]
        def simple_ra_opener(req, *, timeout, context):
            ra_calls[0] += 1
            ra_headers.append(req.get_header("Cache-control"))
            if ra_calls[0] == 1:
                raise urllib.error.HTTPError(self_update.PYPI_SIMPLE_URL, 429, "Too Many Requests", {"Retry-After": "4"}, io.BytesIO(b""))
            return _simple_resp([{"filename": "code_mower-3.3.0-py3-none-any.whl", "url": "https://files.pythonhosted.org/packages/code_mower-3.3.0-py3-none-any.whl", "yanked": False}])
        ra_res = self_update.wait_for_pypi_simple_index("3.3.0", refresh=False, timeout=20.0, max_attempts=3, initial_delay=1.0, opener=simple_ra_opener, sleep=ra_sleeps.append, monotonic=lambda: 0.0)
        self.assertEqual((ra_res["ok"], ra_res["attempts"], ra_headers, ra_sleeps), (True, 2, [None, "no-cache"], [4.0]))
        ov_sleeps, ov_calls = [], [0]
        self.assertRaises(self_update.SelfUpdateError, self_update.wait_for_pypi_simple_index, "3.3.0", timeout=10.0, max_attempts=3, opener=lambda *_a, **_kw: (ov_calls.__setitem__(0, ov_calls[0] + 1), (_ for _ in ()).throw(urllib.error.HTTPError(self_update.PYPI_SIMPLE_URL, 429, "Too Many Requests", {"Retry-After": "60"}, io.BytesIO(b""))))[1], sleep=ov_sleeps.append, monotonic=lambda: 0.0)
        self.assertEqual((ov_calls[0], ov_sleeps), (1, []))

    def test_run_self_update_simple_index_propagation_and_installer_retries(self) -> None:
        pypi_330 = _pypi_opener("3.3.0")
        with TemporaryDirectory() as tmp:
            (pip_exe := Path(tmp) / "venv/bin/python").parent.mkdir(parents=True)
            pip_info, no_install = self_update.InstallInfo("pip", str(pip_exe), "pip"), mock.Mock(side_effect=AssertionError("must not run installer"))
            self.assertRaisesRegex(self_update.SelfUpdateError, "did not propagate code-mower==3.3.0", self_update.run_self_update, current_version="3.2.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_330, simple_index_opener=lambda *_a, **_kw: _simple_resp([]), simple_index_timeout=1.0, simple_index_max_attempts=2, run=no_install, sleep=lambda _s: None, monotonic=lambda: 0.0)
            no_install.assert_not_called()

            for err_msg in (
                "ERROR: Ignored the following yanked versions: 1.9.2\nERROR: Could not find a version that satisfies the requirement code-mower==3.3.0 (from versions: 3.1.0, 3.2.0)\nERROR: No matching distribution found for code-mower==3.3.0\n",
                "Because code-mower==3.3.0 was not found in the package registry\n",
                "Because there is no version of code-mower==3.3.0 and you require code-mower==3.3.0\n",
                "Because only the following versions of code-mower are available: code-mower==3.2.0\n",
                "package code-mower has no version 3.3.0\n",
            ):
                attempts, retry_sleeps = [0], []
                rep = self_update.run_self_update(
                    version="3.3.0", current_version="3.2.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_330, install_retries=2,
                    run=lambda argv, _m=err_msg, _a=attempts, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 3.3.0\n", "") if "--version" in argv else (_a.__setitem__(0, _a[0] + 1), subprocess.CompletedProcess(argv, 0 if _a[0] >= 3 else 1, "ok\n" if _a[0] >= 3 else "", "" if _a[0] >= 3 else _m))[1],
                    sleep=retry_sleeps.append, monotonic=lambda: 0.0,
                )
                self.assertEqual((rep["ok"], rep["status"], attempts[0], retry_sleeps), (True, "updated", 3, [3.0, 6.0]))

            pic_hits = [0]
            def stale_pic() -> None:
                pic_hits[0] += 1
                if pic_hits[0] >= 2:
                    raise self_update.SelfUpdateError("worker became active during simple-index wait")
            self.assertRaisesRegex(self_update.SelfUpdateError, "worker became active", self_update.run_self_update, version="3.3.0", current_version="3.2.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_330, pre_install_check=stale_pic, run=no_install, sleep=lambda _s: None, monotonic=lambda: 0.0)
            self.assertEqual(pic_hits[0], 2)

            from code_mower import upgrade_fleet
            fleet_simple_calls = [0]
            with mock.patch.object(self_update, "_default_pypi_opener", side_effect=lambda req, **kw: (fleet_simple_calls.__setitem__(0, fleet_simple_calls[0] + 1), pypi_330(req, **kw))[1]):
                fleet_rep = self_update.run_self_update(version="3.3.0", current_version="3.2.0", skip_runner_venv=True, install_info=pip_info, opener=upgrade_fleet._static_pypi_opener("3.3.0"), run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 3.3.0\n" if "--version" in argv else "ok\n", ""), sleep=lambda _s: None, monotonic=lambda: 0.0)
            self.assertEqual((fleet_rep["ok"], fleet_simple_calls[0]), (True, 1))

            exh_attempts, exh_sleeps = [0], []
            with self.assertRaises(self_update.SelfUpdateError) as ctx:
                self_update.run_self_update(version="3.3.0", current_version="3.2.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_330, install_retries=2, run=lambda argv, **_kw: (exh_attempts.__setitem__(0, exh_attempts[0] + 1), subprocess.CompletedProcess(argv, 1, "", "\x1b[31mERROR: No matching distribution found for code-mower==3.3.0 at https://tok:secret@pypi.org/simple/\x1b[0m\n"))[1], sleep=exh_sleeps.append, monotonic=lambda: 0.0)
            err_text = str(ctx.exception)
            self.assertEqual((exh_attempts[0], exh_sleeps, "after 3 attempts" in err_text, "\x1b" in err_text, "tok:secret" in err_text, "https://<redacted>@pypi.org/simple/" in err_text), (3, [3.0, 6.0], True, False, False, True))

            for non_retry_msg in (
                "PermissionError: denied\n",
                "Collecting code-mower==3.3.0\nERROR: No matching distribution found for pyyaml>=99\n",
                "Because code-mower==3.3.0 depends on pyyaml>=99 and pyyaml>=99 was not found in the package registry\n",
                "ERROR: Ignored the following versions that require a different python version: 3.3.0 Requires-Python >=3.13\nERROR: No matching distribution found for code-mower==3.3.0\n",
                "ERROR: Could not find a version that satisfies the requirement code-mower==3.3.0 (from versions: 3.2.0, 3.3.0)\nERROR: No matching distribution found for code-mower==3.3.0\n",
                "Because code-mower==3.3.0 was yanked and there is no version of code-mower==3.3.0\n",
                "WARNING: 401 Client Error: Unauthorized for url: https://pypi.org/simple/code-mower/\nERROR: No matching distribution found for code-mower==3.3.0\n",
                "HTTP error 403 while getting https://pypi.org/simple/code-mower/\nERROR: No matching distribution found for code-mower==3.3.0\n",
                "407 Proxy Authentication Required\nBecause code-mower==3.3.0 was not found in the package registry\n",
            ):
                nr_attempts, nr_sleeps = [0], []
                self.assertRaises(self_update.SelfUpdateError, self_update.run_self_update, version="3.3.0", current_version="3.2.0", skip_runner_venv=True, install_info=pip_info, opener=pypi_330, install_retries=2, run=lambda argv, _m=non_retry_msg, _a=nr_attempts, **_kw: (_a.__setitem__(0, _a[0] + 1), subprocess.CompletedProcess(argv, 1, "", _m))[1], sleep=nr_sleeps.append, monotonic=lambda: 0.0)
                self.assertEqual((nr_attempts[0], nr_sleeps), (1, []), non_retry_msg)

    def test_refresh_uv_pipx_pip_no_cache_env_flags_and_pipx_uv_retries(self) -> None:
        pypi_350 = _pypi_opener("3.5.0")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            uv_dir, uv_bin, pipx_home, pip_venv, rv = root / "uv/tools", root / "uv/bin", root / "pipx", root / "pip-venv", root / ".local/share/code-mower/audit-runner-venv"
            uv_root, pipx_root = uv_dir / "code-mower", pipx_home / "venvs/code-mower"
            for d in (uv_root / "bin", uv_bin, pipx_root / "bin", pip_venv / "bin", rv / "bin"):
                d.mkdir(parents=True)
            for b in (uv_root / "bin/code-mower", pipx_root / "bin/code-mower", rv / "bin/python"):
                b.write_text("", encoding="utf-8")
            os.chmod(rv / "bin/python", 0o755)
            (rv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            (uv_root / "uv-receipt.toml").write_text(f'[tool]\nrequirements = [{{ name = "code-mower" }}]\nentrypoints = [{{ name = "code-mower", install-path = "{uv_bin / "code-mower"}" }}]\n', encoding="utf-8")
            (pipx_root / "pipx_metadata.json").write_text(json.dumps({"backend": "uv", "main_package": {"package": "code-mower", "package_or_url": "code-mower==3.4.0", "pip_args": ["--no-cache"]}, "injected_packages": {}}), encoding="utf-8")
            uv_info, pipx_info, pip_info = self_update.InstallInfo("uv", str(uv_root / "bin/python"), "uv"), self_update.InstallInfo("pipx", str(pipx_root / "bin/python"), "pipx"), self_update.InstallInfo("pip", str(pip_venv / "bin/python"), "pip")
            # 1. --refresh sets UV_NO_CACHE=1 + UV_NO_CONFIG=1 across uv, pipx (--backend uv + --verbose + --pip-args=--no-cache), pip, and chained runner_venv; uv gets --no-cache.
            for info, env_in, want_flags in (
                (uv_info, {"UV_NO_CACHE": "0", "UV_NO_CONFIG": "0"}, ("--no-cache", "--reinstall")),
                (pipx_info, {"PIPX_HOME": str(pipx_home), "UV_NO_CACHE": "0"}, ("--verbose", "--backend", "uv", "--pip-args=--no-cache")),
                (pip_info, {"UV_NO_CACHE": "0"}, ("--no-cache-dir",)),
            ):
                dr = self_update.run_self_update(version="3.5.0", current_version="3.4.0", dry_run=True, refresh=True, skip_runner_venv=True, install_info=info, opener=pypi_350, which=lambda n: f"/usr/bin/{n}", env=env_in)
                self.assertEqual((dr["ok"], dr["command_env"]["UV_NO_CACHE"], dr["command_env"]["UV_NO_CONFIG"]), (True, "1", "1"))
                self.assertTrue(all(f in dr["command"] for f in want_flags), (info.method, dr["command"]))
            # Previous --no-cache in pipx_metadata.json is accepted for backend="uv" (normalized to --no-cache-dir when refresh=False), rejected for backend="pip".
            self.assertIn("--pip-args=--no-cache-dir", self_update.build_update_command(pipx_info, "3.5.0", which=lambda n: f"/usr/bin/{n}", env={"PIPX_HOME": str(pipx_home)}, refresh=False))
            (pipx_root / "pipx_metadata.json").write_text(json.dumps({"backend": "pip", "main_package": {"package": "code-mower", "pip_args": ["--no-cache"]}, "injected_packages": {}}), encoding="utf-8")
            self.assertRaises(self_update.SelfUpdateError, self_update.build_update_command, pipx_info, "3.5.0", which=lambda n: f"/usr/bin/{n}", env={"PIPX_HOME": str(pipx_home)}, refresh=False)
            (pipx_root / "pipx_metadata.json").write_text(json.dumps({"backend": "uv", "main_package": {"package": "code-mower", "pip_args": []}, "injected_packages": {}}), encoding="utf-8")
            # 2. Chained runner_venv upgrade inherits UV_NO_CACHE=1 + UV_NO_CONFIG=1 when refresh=True.
            rv_envs: list[dict[str, str]] = []
            rv_done = [False]
            def rv_run(argv, env=None, **_kw):
                if str(rv) in argv[0]:
                    if "--version" in argv:
                        return subprocess.CompletedProcess(argv, 0, f"code-mower {'3.5.0' if rv_done[0] else '3.4.0'}\n", "")
                    rv_envs.append(dict(env or {}))
                    rv_done[0] = True
                return subprocess.CompletedProcess(argv, 0, "code-mower 3.5.0\n" if "--version" in argv else "ok\n", "")
            rv_rep = self_update.run_self_update(version="3.5.0", current_version="3.4.0", refresh=True, install_info=pip_info, opener=pypi_350, run=rv_run, env={"HOME": str(root), "UV_NO_CACHE": "0"}, home=root)
            self.assertEqual((rv_rep["ok"], rv_envs[0]["UV_NO_CACHE"], rv_envs[0]["UV_NO_CONFIG"]), (True, "1", "1"))
            # Runner discovery with refresh=True still resolves Path.home() when HOME is unset and env=None.
            rv_done[0] = False
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(Path, "home", return_value=root):
                os.environ.pop("HOME", None)
                no_home_rv = self_update._maybe_runner_venv(target="3.5.0", check=False, skip_runner_venv=False, allow_downgrade=False, run=rv_run, env=None, home=None, refresh=True)
            self.assertEqual((no_home_rv["ok"], no_home_rv["status"]), (True, "updated"))
            # 3. Verbose pipx --backend uv surfaces ANSI-colored uv fresh-publish errors for retry, while permanent/opaque/other-pkg errors never retry.
            verbose_uv_err = "pipx > running uv pip install\n\x1b[31mBecause \x1b[32mcode-mower==3.5.0\x1b[0m was not found in the package registry\nFatal error from uv prevented installation.\nError installing code-mower from spec 'code-mower==3.5.0'.\n"
            att, slp = [0], []
            ok_retry = self_update.run_self_update(
                version="3.5.0", current_version="3.4.0", refresh=True, skip_runner_venv=True, install_info=pipx_info, opener=pypi_350, which=lambda n: f"/usr/bin/{n}", env={"PIPX_HOME": str(pipx_home)}, install_retries=2,
                run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 3.5.0\n", "") if "--version" in argv else (att.__setitem__(0, att[0] + 1), subprocess.CompletedProcess(argv, 0 if att[0] >= 2 else 1, "ok\n" if att[0] >= 2 else "", "" if att[0] >= 2 else verbose_uv_err))[1],
                sleep=slp.append, monotonic=lambda: 0.0,
            )
            self.assertEqual((ok_retry["ok"], att[0], slp), (True, 2, [3.0]))
            self.assertNotIn("UV_NO_CONFIG", self_update.run_self_update(version="3.5.0", current_version="3.4.0", dry_run=True, refresh=False, skip_runner_venv=True, install_info=uv_info, opener=pypi_350, which=lambda n: f"/usr/bin/{n}", env={})["command_env"])
            self.assertTrue(self_update._is_retryable_install_error("Because there are no versions of code-mower==3.5.0\n", "3.5.0"))
            for bad_pipx_out in (
                "Fatal error from uv prevented installation.\nError installing code-mower from spec 'code-mower==3.5.0'.\n",
                "Because code-mower==3.5.0 depends on pyyaml>=99 and pyyaml>=99 was not found in the package registry\nError installing code-mower from spec 'code-mower==3.5.0'.\n",
                "error: unexpected argument '--no-cache'\nError installing code-mower from spec 'code-mower==3.5.0'.\n",
                "401 Unauthorized\nBecause code-mower==3.5.0 was not found in the package registry\n",
            ):
                self.assertFalse(self_update._is_retryable_install_error(bad_pipx_out, "3.5.0"), bad_pipx_out)

    def test_fetch_pypi_version_transient_retry_propagation_lag_and_fail_fast(self) -> None:
        # 1. Transient _RetryablePyPIError (HTTP 429, 503, URLError, TimeoutError, IncompleteRead) retries with backoff and recovers.
        for transient_exc in (
            urllib.error.HTTPError(self_update.PYPI_JSON_URL, 429, "Too Many Requests", {}, io.BytesIO(b"")),
            urllib.error.HTTPError(self_update.PYPI_JSON_URL, 503, "Service Unavailable", {}, io.BytesIO(b"")),
            urllib.error.URLError("temporary dns failure"),
            TimeoutError("timed out"),
            http.client.IncompleteRead(b"{"),
        ):
            clock, sleeps, calls = [0.0], [], [0]
            def transient_opener(req, *, timeout, context, _exc=transient_exc, _c=calls):
                _c[0] += 1
                if _c[0] <= 2:
                    raise _exc
                return _fake_resp({"info": {"version": "3.6.0"}, "releases": {"3.6.0": _FILE}})
            ver = self_update.fetch_pypi_version(timeout=10.0, max_attempts=4, initial_delay=0.5, max_delay=4.0, opener=transient_opener, sleep=lambda s, _sl=sleeps, _cl=clock: (_sl.append(s), _cl.__setitem__(0, _cl[0] + s))[0], monotonic=lambda _cl=clock: _cl[0])
            self.assertEqual((ver, calls[0], sleeps), ("3.6.0", 3, [0.5, 1.0]), type(transient_exc).__name__)

        # 2. Post-publish target_version propagation lag retries with Cache-Control: no-cache on retry until visible.
        lag_clock, lag_sleeps, lag_cache_headers = [0.0], [], []
        def lag_opener(req, *, timeout, context):
            lag_cache_headers.append(req.get_header("Cache-control"))
            if len(lag_cache_headers) < 3:
                return _fake_resp({"info": {"version": "3.5.0"}, "releases": {"3.5.0": _FILE}})
            return _fake_resp({"info": {"version": "3.6.0"}, "releases": {"3.5.0": _FILE, "3.6.0": _FILE}})
        got = self_update.fetch_pypi_version("3.6", timeout=10.0, max_attempts=4, initial_delay=1.0, max_delay=4.0, opener=lag_opener, sleep=lambda s: (lag_sleeps.append(s), lag_clock.__setitem__(0, lag_clock[0] + s))[0], monotonic=lambda: lag_clock[0])
        self.assertEqual((got, lag_cache_headers, lag_sleeps), ("3.6.0", [None, "no-cache", "no-cache"], [1.0, 2.0]))

        # 3. Exhaustion by max_attempts and by deadline fails closed with clear error without oversleeping.
        ex_sleeps, ex_calls = [], [0]
        stale_opener = lambda *_a, _c=ex_calls, **_kw: (_c.__setitem__(0, _c[0] + 1), _fake_resp({"info": {"version": "3.5.0"}, "releases": {"3.5.0": _FILE}}))[1]  # noqa: E731
        with self.assertRaisesRegex(self_update.SelfUpdateError, "version 3.6.0 not found on PyPI"):
            self_update.fetch_pypi_version("3.6.0", timeout=20.0, max_attempts=3, initial_delay=0.5, max_delay=4.0, opener=stale_opener, sleep=ex_sleeps.append, monotonic=lambda: 0.0)
        self.assertEqual((ex_calls[0], ex_sleeps), (3, [0.5, 1.0]))
        dl_clock, dl_sleeps, dl_calls = [0.0], [], [0]
        with self.assertRaisesRegex(self_update.SelfUpdateError, "version 3.6.0 not found on PyPI"):
            self_update.fetch_pypi_version("3.6.0", timeout=3.0, max_attempts=8, initial_delay=1.0, max_delay=4.0, opener=lambda *_a, **_kw: (dl_calls.__setitem__(0, dl_calls[0] + 1), _fake_resp({"info": {"version": "3.5.0"}, "releases": {"3.5.0": _FILE}}))[1], sleep=lambda s: (dl_sleeps.append(s), dl_clock.__setitem__(0, dl_clock[0] + s))[0], monotonic=lambda: dl_clock[0])
        self.assertEqual((dl_calls[0], dl_sleeps, dl_clock[0]), (3, [1.0, 1.0], 2.0))

        # 4. Non-retryable errors fail fast (1 call, 0 sleeps) and invalid parameters fail before any call.
        no_call = mock.Mock(side_effect=AssertionError("must not call"))
        self.assertRaises(ValueError, self_update.fetch_pypi_version, "--bad-version", opener=no_call)
        for bad_kw in ({"max_attempts": 0}, {"max_attempts": True}, {"initial_delay": -1.0}, {"max_delay": float("nan")}):
            self.assertRaises(ValueError, self_update.fetch_pypi_version, opener=no_call, **bad_kw)
        self.assertRaises(self_update.SelfUpdateError, self_update.fetch_pypi_version, timeout=0.0, opener=no_call)
        for idx, (target_v, bad_opener) in enumerate((
            (None, lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.HTTPError(self_update.PYPI_JSON_URL, 400, "Bad Request", {}, io.BytesIO(b"")))),
            (None, lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.HTTPError(self_update.PYPI_JSON_URL, 401, "Unauthorized", {}, io.BytesIO(b"")))),
            (None, lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.HTTPError(self_update.PYPI_JSON_URL, 403, "Forbidden", {}, io.BytesIO(b"")))),
            (None, lambda *_a, **_kw: (_ for _ in ()).throw(urllib.error.URLError(ssl.SSLError("cert failed")))),
            (None, lambda *_a, **_kw: _fake_raw_resp(b"{not-json", content_type="application/json", url=self_update.PYPI_JSON_URL)),
            ("3.6.0", lambda *_a, **_kw: _fake_resp({"info": {"version": "3.6.0"}, "releases": {}})),
            ("3.6.0", lambda *_a, **_kw: _fake_resp({"info": {"version": "3.6.0"}, "releases": {"3.6.0": [{"url": "https://files.pythonhosted.org/y.whl", "yanked": True}]}})),
        )):
            nr_calls, nr_sleeps = [0], []
            self.assertRaises(self_update.SelfUpdateError, self_update.fetch_pypi_version, target_v, max_attempts=4, initial_delay=1.0, opener=lambda *a, _fn=bad_opener, _c=nr_calls, **kw: (_c.__setitem__(0, _c[0] + 1), _fn(*a, **kw))[1], sleep=nr_sleeps.append, monotonic=lambda: 0.0)
            self.assertEqual((nr_calls[0], nr_sleeps), (1, []), f"case {idx} must fail fast")

        # 5. PyPI Retry-After headers are honored within budget and fail closed if exceeding deadline or malformed; timeout > DEFAULT_HTTP_TIMEOUT is preserved; run_self_update threads sleep/monotonic in both modes.
        ra_sleeps, ra_calls = [], [0]
        def pypi_ra_opener(req, *, timeout, context):
            ra_calls[0] += 1
            if ra_calls[0] == 1:
                raise urllib.error.HTTPError(self_update.PYPI_JSON_URL, 429, "Too Many Requests", {"Retry-After": "2"}, io.BytesIO(b""))
            return _fake_resp({"info": {"version": "3.6.0"}, "releases": {"3.6.0": _FILE}})
        self.assertEqual((self_update.fetch_pypi_version(timeout=10.0, max_attempts=3, initial_delay=0.5, opener=pypi_ra_opener, sleep=ra_sleeps.append, monotonic=lambda: 0.0), ra_sleeps), ("3.6.0", [2.0]))
        for bad_ra in ("60", "invalid", "   "):
            b_sleeps, b_calls = [], [0]
            self.assertRaises(self_update.SelfUpdateError, self_update.fetch_pypi_version, timeout=10.0, max_attempts=3, opener=lambda *_a, _v=bad_ra, _c=b_calls, **_kw: (_c.__setitem__(0, _c[0] + 1), (_ for _ in ()).throw(urllib.error.HTTPError(self_update.PYPI_JSON_URL, 429, "Too Many Requests", {"Retry-After": _v}, io.BytesIO(b""))))[1], sleep=b_sleeps.append, monotonic=lambda: 0.0)
            self.assertEqual((b_calls[0], b_sleeps), (1, []), bad_ra)
        seen_timeouts: list[float] = []
        self.assertEqual(self_update.fetch_pypi_version(timeout=25.0, opener=lambda req, *, timeout, context: (seen_timeouts.append(timeout), _fake_resp({"info": {"version": "3.6.0"}, "releases": {"3.6.0": _FILE}}))[1], monotonic=lambda: 0.0), "3.6.0")
        self.assertEqual(seen_timeouts, [25.0])
        pip_info = self_update.InstallInfo("pip", "/opt/venv/bin/python", "pip")
        for check_mode in (True, False):
            su_sleeps, su_calls = [], [0]
            def su_lag_opener(req, *, timeout, context, _c=su_calls):
                if req.full_url == self_update.PYPI_SIMPLE_URL:
                    return _simple_resp([{"filename": "code_mower-3.6.0-py3-none-any.whl", "url": "https://files.pythonhosted.org/packages/code_mower-3.6.0-py3-none-any.whl", "yanked": False}])
                _c[0] += 1
                return _fake_resp({"info": {"version": "3.5.0"}, "releases": {"3.5.0": _FILE}} if _c[0] == 1 else {"info": {"version": "3.6.0"}, "releases": {"3.5.0": _FILE, "3.6.0": _FILE}})
            rep = self_update.run_self_update(check=check_mode, version="3.6.0", current_version="3.5.0", skip_runner_venv=True, install_info=pip_info, opener=su_lag_opener, sleep=su_sleeps.append, monotonic=lambda: 0.0, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, "code-mower 3.6.0\n" if "--version" in argv else "ok\n", ""))
            self.assertEqual((rep["ok"], rep["status"], rep["target_version"], su_calls[0], su_sleeps), (True, "update_available" if check_mode else "updated", "3.6.0", 2, [1.0]))
