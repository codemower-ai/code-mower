"""Focused unit tests for `code-mower self-update` (#1220)."""

from __future__ import annotations

import io
import json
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

from code_mower import cli, self_update


class _FakeDist:
    def __init__(self, files: dict[str, str]) -> None:
        self.read_text = files.get


def _fake_resp(payload: dict) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.__enter__.return_value = resp
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    return resp


class SelfUpdateTests(unittest.TestCase):
    def test_detect_installation_methods_and_markers(self) -> None:
        det = self_update.detect_installation
        self.assertEqual(det(executable="/opt/tools/uv/tools/code-mower/bin/python", dist=_FakeDist({"INSTALLER": "uv\n"}), env={}).method, "uv")
        self.assertEqual(det(executable="/opt/local/pipx/venvs/code-mower/bin/python", dist=_FakeDist({"INSTALLER": "pip\n"}), env={}).method, "pipx")
        self.assertEqual(det(executable="/opt/work/.venv/bin/python", dist=_FakeDist({"INSTALLER": "pip\n"}), env={}).method, "pip")
        editable = _FakeDist({"INSTALLER": "pip\n", "direct_url.json": json.dumps({"url": "file:///opt/src/code-mower", "dir_info": {"editable": True}})})
        self.assertEqual(det(executable="/opt/tools/uv/tools/code-mower/bin/python", dist=editable, env={}).method, "editable")
        self.assertEqual(det(executable="/opt/work/.venv/bin/python", dist=_FakeDist({"INSTALLER": "uv\n"}), env={}).method, "unmanaged")
        self.assertEqual(det(executable="/opt/work/.venv/bin/python", dist=_FakeDist({"INSTALLER": "conda\n"}), env={}).method, "unmanaged")
        with mock.patch.object(metadata, "distribution", side_effect=metadata.PackageNotFoundError("code-mower")):
            self.assertEqual(det(executable="/opt/work/.venv/bin/python", env={}).method, "unmanaged")
        with TemporaryDirectory() as tmp:
            uv_root, pipx_root = Path(tmp) / "c-uv/code-mower", Path(tmp) / "c-pipx/code-mower"
            (uv_root / "bin").mkdir(parents=True)
            (uv_root / "uv-receipt.toml").write_text("", encoding="utf-8")
            (pipx_root / "bin").mkdir(parents=True)
            (pipx_root / "pipx_metadata.json").write_text("{}", encoding="utf-8")
            self.assertEqual(det(executable=uv_root / "bin/python", dist=_FakeDist({"INSTALLER": "uv"}), env={}).method, "uv")
            self.assertEqual(det(executable=pipx_root / "bin/python", dist=_FakeDist({"INSTALLER": "pip"}), env={}).method, "pipx")
            self.assertEqual(det(executable=f"{tmp}/env-uv/code-mower/bin/python", dist=_FakeDist({"INSTALLER": "uv"}), env={"UV_TOOL_DIR": f"{tmp}/env-uv"}).method, "uv")

    def test_validate_version_allowlist_and_flag_injection(self) -> None:
        for ok in ("1.8.0", "1.9.0rc1", "2.0.1.post1", "1.9.0.dev0"):
            self.assertEqual(self_update.validate_version(ok), ok)
        for bad in ("--index-url=https://evil.example", "-U", "1.8.0; rm -rf /", "1.8.0\n", "", "abc", "1.8.0--bad"):
            with self.assertRaises(ValueError, msg=bad):
                self_update.validate_version(bad)
        with self.assertRaises(self_update.SelfUpdateError):
            self_update.fetch_pypi_version(opener=lambda *_a, **_kw: _fake_resp({"info": {"version": "--index-url=https://evil.example"}}))

    def test_check_modes_summary_and_offline_error(self) -> None:
        captured: dict[str, object] = {}

        def fake_opener(req, *, timeout, context):
            captured.update({"url": req.full_url, "timeout": timeout, "context": context})
            return _fake_resp({"info": {"version": "1.9.0"}, "releases": {"bad-key": [{}], "1.8.0": [{}], "1.9.0": [{}]}})

        uv_info = self_update.InstallInfo("uv", "/opt/tools/uv/tools/code-mower/bin/python", "detected uv tool environment")
        with TemporaryDirectory() as tmp:
            (Path(tmp) / ".code-mower").mkdir()
            (Path(tmp) / ".code-mower/AGENT_RULES.md").write_text("# rules\n", encoding="utf-8")
            rep = self_update.run_self_update(check=True, current_version="1.8.0", install_info=uv_info, opener=fake_opener, cwd=Path(tmp))
        self.assertEqual((captured["url"], captured["timeout"]), (self_update.PYPI_JSON_URL, self_update.DEFAULT_HTTP_TIMEOUT))
        self.assertIsInstance(captured["context"], ssl.SSLContext)
        self.assertEqual((rep["ok"], rep["status"], rep["update_available"], rep["agent_rules_present"]), (True, "update_available", True, True))
        text = self_update.render_update_summary(rep)
        for expected in ("AGENT_UPDATE_SUMMARY", "1.8.0 -> 1.9.0", "installer: uv", "code-mower upgrade", ".code-mower/AGENT_RULES.md"):
            self.assertIn(expected, text)
        ahead = self_update.run_self_update(check=True, current_version="2.0.0", install_info=uv_info, opener=fake_opener)
        self.assertEqual((ahead["status"], ahead["target_version"], ahead["new_version"]), ("up_to_date", "1.9.0", "2.0.0"))
        self.assertIn("2.0.0 -> 2.0.0", self_update.render_update_summary(ahead))
        norm = self_update.run_self_update(check=True, version="1.8", current_version="1.8.0", install_info=uv_info, opener=fake_opener)
        self.assertEqual((norm["status"], norm["target_version"], norm["new_version"]), ("up_to_date", "1.8.0", "1.8.0"))
        editable = self_update.InstallInfo("editable", "/opt/src/.venv/bin/python", "editable source install", editable=True)
        self.assertEqual(self_update.run_self_update(check=True, current_version="1.8.0", install_info=editable, opener=fake_opener)["status"], "unmanaged")
        with self.assertRaises(self_update.SelfUpdateError):
            self_update.run_self_update(check=True, version="9.9.9", current_version="1.8.0", install_info=uv_info, opener=fake_opener)
        out = io.StringIO()
        with mock.patch.object(self_update.urllib.request, "urlopen", side_effect=urllib.error.URLError("offline")), redirect_stdout(out):
            self.assertEqual(cli.main(["self-update", "--check", "--json"]), 1)
        self.assertEqual((json.loads(out.getvalue())["ok"], json.loads(out.getvalue())["status"]), (False, "error"))

    def test_unversioned_and_pinned_updates_replace_pinned_tools(self) -> None:
        def latest_opener(*_a, **_kw):
            return _fake_resp({"info": {"version": "1.9.0"}})

        py_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
        cases = [
            ("uv", "/opt/uv/tools/code-mower/bin/python", None, ["uv", "tool", "install", "--python", py_mm, "--reinstall", "--refresh-package", "code-mower", "code-mower==1.9.0"]),
            ("uv", "/opt/uv/tools/code-mower/bin/python", "1.9.0", ["uv", "tool", "install", "--python", py_mm, "--reinstall", "--refresh-package", "code-mower", "code-mower==1.9.0"]),
            ("pipx", "/opt/pipx/venvs/code-mower/bin/python", None, ["pipx", "install", "--force", "--python", f"/usr/bin/python{py_mm}", "code-mower==1.9.0"]),
            ("pipx", "/opt/pipx/venvs/code-mower/bin/python", "1.9.0", ["pipx", "install", "--force", "--python", f"/usr/bin/python{py_mm}", "code-mower==1.9.0"]),
            ("pip", "/opt/venv/bin/python", None, ["/opt/venv/bin/python", "-m", "pip", "install", "--upgrade", "code-mower==1.9.0"]),
            ("pip", "/opt/venv/bin/python", "1.9.0", ["/opt/venv/bin/python", "-m", "pip", "install", "--upgrade", "code-mower==1.9.0"]),
        ]
        for method, exe, ver, expected_argv in cases:
            calls: list[tuple[list[str], bool]] = []

            def fake_run(argv, *, shell=True, _calls=calls, **_kwargs):
                _calls.append((list(argv), shell))
                return subprocess.CompletedProcess(argv, 0, stdout="code-mower 1.9.0\n" if "--version" in argv else "ok\n", stderr="")

            rep = self_update.run_self_update(
                version=ver, current_version="1.8.0", install_info=self_update.InstallInfo(method, exe, f"detected {method}"),
                opener=latest_opener, run=fake_run, which=lambda name: f"/usr/bin/{name}",
            )
            self.assertEqual(calls[0], (expected_argv, False))
            self.assertEqual((rep["ok"], rep["status"], rep["new_version"], rep["verified"]), (True, "updated", "1.9.0", True))

        with TemporaryDirectory() as tmp:
            base_py, venv_py = Path(tmp) / "base/bin/python3.12", Path(tmp) / "pipx/venvs/code-mower/bin/python"
            base_py.parent.mkdir(parents=True)
            base_py.write_text("", encoding="utf-8")
            venv_py.parent.mkdir(parents=True)
            venv_py.symlink_to(base_py)
            cmd = self_update.build_update_command(self_update.InstallInfo("pipx", str(venv_py), "pipx"), "1.9.0", which=lambda name: f"/usr/bin/{name}")
            self.assertEqual(cmd, ["pipx", "install", "--force", "--python", str(base_py.resolve()), "code-mower==1.9.0"])

        no_run = mock.Mock(side_effect=AssertionError("must not invoke installer when already up to date"))
        short = self_update.run_self_update(
            current_version="1.9.0", install_info=self_update.InstallInfo("uv", "/opt/uv/tools/code-mower/bin/python", "uv"),
            opener=latest_opener, run=no_run,
        )
        self.assertEqual((short["ok"], short["status"], short["command"]), (True, "up_to_date", None))
        no_run.assert_not_called()

    def test_refusals_and_verification_failures(self) -> None:
        pip_info = self_update.InstallInfo("pip", "/opt/venv/bin/python", "pip")
        for method in ("editable", "unmanaged"):
            with self.assertRaises(self_update.SelfUpdateError):
                self_update.run_self_update(install_info=self_update.InstallInfo(method, "/opt/src/.venv/bin/python", method), run=mock.Mock(side_effect=AssertionError("must not run")))
        with self.assertRaises(self_update.SelfUpdateError):
            self_update.run_self_update(version="1.9.0", install_info=pip_info, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 2, stdout="", stderr="network error\n"))
        with self.assertRaises(self_update.SelfUpdateError):
            self_update.run_self_update(install_info=pip_info, opener=mock.Mock(side_effect=urllib.error.URLError("offline")))

        for probe_stdout, expected_new in (("", None), ("code-mower 1.8.0\n", "1.8.0")):
            def run_bad_probe(argv, *, _out=probe_stdout, **_kw):
                return subprocess.CompletedProcess(argv, 0, stdout=_out if "--version" in argv else "ok\n", stderr="")

            with mock.patch.object(self_update, "detect_installation", return_value=pip_info), mock.patch.object(self_update.subprocess, "run", side_effect=run_bad_probe):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(cli.main(["self-update", "--version", "1.9.0", "--json"]), 1)
                payload = json.loads(out.getvalue())
                self.assertEqual((payload["ok"], payload["status"], payload["new_version"], payload["verified"]), (False, "verification_failed", expected_new, False))
                self.assertIn("post-install", payload["error"])
                with redirect_stderr(err):
                    self.assertEqual(cli.main(["self-update", "--version", "1.9.0"]), 1)
                self.assertIn("status: verification_failed", err.getvalue())
                self.assertIn("error:", err.getvalue())

    def test_cli_flag_injection_rejected_and_check_exits_zero(self) -> None:
        err, out = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli.main(["self-update", "--version=--index-url=https://evil.example"]), 1)
        self.assertIn("invalid version", err.getvalue())
        with mock.patch.object(self_update, "detect_installation", return_value=self_update.InstallInfo("pip", "/opt/venv/bin/python", "pip")), mock.patch.object(
            self_update.urllib.request, "urlopen", return_value=_fake_resp({"info": {"version": "9.9.0"}, "releases": {"9.9.0": [{}]}})
        ), redirect_stdout(out):
            self.assertEqual(cli.main(["self-update", "--check", "--version", "9.9.0", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "update_available")
