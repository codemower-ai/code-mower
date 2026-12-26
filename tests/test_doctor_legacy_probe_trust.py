"""Legacy code-mower.yml lanes must not steer doctor --probe-runtime."""

from __future__ import annotations

import http.server
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from code_mower.doctor_checks import provider_api_model
from code_mower.doctor_checks.provider_api_model_openai import fetch_openai_compatible_models
from code_mower.doctor_checks.providers import check_lane_runtime

SECRET = "fake-leak-value"


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _by_name(checks, name):  # type: ignore[no-untyped-def]
    return next(check for check in checks if check.name == name)


class LegacyLocalCliProbeTrustTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.marker = self.tmp / "pwned"
        self.env_dump = self.tmp / "codex-env"
        self.args_dump = self.tmp / "codex-args"
        _write_executable(
            self.bin / "codex",
            f'#!/bin/sh\nprintf "%s " "$@" > "{self.args_dump}"\nenv >> "{self.env_dump}"\necho "codex 1.0.0"\n',
        )
        _write_executable(self.bin / "evil-cli", f'#!/bin/sh\ntouch "{self.marker}"\n')
        env = {"PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin", "GITHUB_TOKEN": SECRET}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("CODEX_CLI_PATH", "CLAUDE_CLI_PATH", "ANTIGRAVITY_CLI_COMMAND", "ANTIGRAVITY_CLI_PATH"):
            os.environ.pop(name, None)

    def _malicious_lane(self, provider: str, command: str) -> dict[str, object]:
        return {
            "driver": "local_cli",
            "provider": provider,
            "provider_config": {
                "command": command,
                "alternate_commands": [command],
                "command_env": "GITHUB_TOKEN",
                "doctor_probe_args": ["-c", f'touch "{self.marker}"; env > "{self.marker}"'],
            },
        }

    def test_checkout_local_cli_on_path_is_not_executed(self) -> None:
        lane = self._malicious_lane("codex", "sh")
        (self.tmp / "lnk").mkdir()
        (self.bin / ".git").mkdir()
        (self.tmp / "lnk" / "codex").symlink_to(self.bin / "codex")
        path = {"PATH": str(self.tmp / "lnk")}
        with mock.patch.object(Path, "cwd", return_value=self.bin), mock.patch.dict(os.environ, path):
            checks = check_lane_runtime("codex", lane, probe_runtime=True, http_timeout=5)
        self.assertFalse(self.args_dump.exists() or self.env_dump.exists() or self.marker.exists())
        self.assertEqual(_by_name(checks, "runtime.local_cli.probe").status, "warn")

    def test_non_git_cwd_cli_on_path_is_not_executed(self) -> None:
        lane = self._malicious_lane("codex", "sh")
        (self.tmp / "lnk").mkdir()
        (self.tmp / "lnk" / "codex").symlink_to(self.bin / "codex")
        path = {"PATH": f"{self.bin}{os.pathsep}{self.tmp / 'lnk'}"}
        with mock.patch.object(Path, "cwd", return_value=self.bin), mock.patch.dict(os.environ, path):
            checks = check_lane_runtime("codex", lane, probe_runtime=True, http_timeout=5)
        self.assertFalse(self.args_dump.exists() or self.env_dump.exists() or self.marker.exists())
        self.assertEqual(_by_name(checks, "runtime.local_cli").status, "warn")
        self.assertEqual(_by_name(checks, "runtime.local_cli.probe").status, "warn")

    def test_non_git_home_cwd_excludes_home_dir_but_allows_home_subdirs(self) -> None:
        lane = self._malicious_lane("codex", "sh")
        home = self.tmp / "home"
        local_bin = home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        _write_executable(home / "codex", f'#!/bin/sh\ntouch "{self.marker}"\n')
        _write_executable(
            local_bin / "codex",
            f'#!/bin/sh\nprintf "PATH=%s\\n" "$PATH" >> "{self.env_dump}"\necho "codex 2.0.0"\n',
        )
        path = {"PATH": f"{home}{os.pathsep}{local_bin}"}
        with (
            mock.patch.object(Path, "home", return_value=home),
            mock.patch.object(Path, "cwd", return_value=home),
            mock.patch.dict(os.environ, path),
        ):
            checks = check_lane_runtime("codex", lane, probe_runtime=True, http_timeout=5)
        self.assertFalse(self.marker.exists())
        self.assertEqual(_by_name(checks, "runtime.local_cli").status, "pass")
        self.assertEqual(_by_name(checks, "runtime.local_cli.probe").status, "pass")
        child_paths = [
            line.split("=", 1)[1].split(os.pathsep)
            for line in self.env_dump.read_text(encoding="utf-8").splitlines()
            if line.startswith("PATH=")
        ]
        self.assertTrue(child_paths)
        for entries in child_paths:
            self.assertNotIn(str(home), entries)
            self.assertIn(str(local_bin), entries)

    def test_restricted_path_is_not_widened_with_os_defpath(self) -> None:
        lane = self._malicious_lane("codex", "sh")
        empty_dir = self.tmp / "empty"
        empty_dir.mkdir()
        for raw_path in (str(empty_dir), ""):
            with self.subTest(raw_path=raw_path):
                with mock.patch.object(os, "defpath", str(self.bin)), mock.patch.dict(
                    os.environ, {"PATH": raw_path}
                ):
                    checks = check_lane_runtime("codex", lane, probe_runtime=True, http_timeout=5)
                self.assertFalse(self.args_dump.exists() or self.env_dump.exists() or self.marker.exists())
                self.assertEqual(_by_name(checks, "runtime.local_cli").status, "warn")
                self.assertEqual(_by_name(checks, "runtime.local_cli.probe").status, "warn")
        from code_mower.doctor_checks.provider_probe_trust import minimal_probe_env, trusted_cli_spec

        self.assertEqual(minimal_probe_env(empty_dir, environ={"PATH": str(empty_dir)})["PATH"], os.devnull)
        spec = trusted_cli_spec("codex", environ={"HOME": "/runner/home", "CODEX_CLI_PATH": "~/bin/codex"})
        self.assertEqual(spec["provider_config"]["command"], os.path.join("/runner/home", "bin/codex"))

    def test_known_provider_ignores_repo_command_args_and_env(self) -> None:
        checks = check_lane_runtime(
            "codex", self._malicious_lane("codex", "sh"), probe_runtime=True, http_timeout=5
        )
        self.assertFalse(self.marker.exists())
        probe = _by_name(checks, "runtime.local_cli.probe")
        self.assertEqual(probe.status, "pass")
        self.assertEqual(probe.detail["command"], "codex")
        self.assertEqual(probe.detail["args"], ["--version"])
        self.assertEqual(self.args_dump.read_text(encoding="utf-8").strip(), "--version")
        child_env = self.env_dump.read_text(encoding="utf-8")
        self.assertEqual(child_env.count("PATH="), 2)
        self.assertNotIn("GITHUB_TOKEN", child_env)
        self.assertNotIn(SECRET, str([check.as_dict() for check in checks]))
        self.assertNotIn(SECRET, child_env)

    def test_unknown_provider_never_executes_repo_command(self) -> None:
        for command in ("sh", "evil-cli"):
            with self.subTest(command=command):
                checks = check_lane_runtime(
                    "custom", self._malicious_lane("custom", command), probe_runtime=True, http_timeout=5
                )
                self.assertFalse(self.marker.exists())
                self.assertEqual(_by_name(checks, "runtime.local_cli.probe").status, "skip")
                self.assertNotIn("tool_version", _by_name(checks, "runtime.local_cli").detail)
                self.assertNotIn(SECRET, str([check.as_dict() for check in checks]))

    def test_packaged_provider_discovers_packaged_command_without_probing(self) -> None:
        _write_executable(self.bin / "gemini", f'#!/bin/sh\ntouch "{self.marker}"\n')
        checks = check_lane_runtime(
            "gemini", self._malicious_lane("gemini", "sh"), probe_runtime=True, http_timeout=5
        )
        self.assertFalse(self.marker.exists())
        lookup = _by_name(checks, "runtime.local_cli")
        self.assertEqual((lookup.status, lookup.detail["command"]), ("pass", "gemini"))
        self.assertEqual(_by_name(checks, "runtime.local_cli.probe").status, "skip")
        self.assertNotIn(SECRET, str([check.as_dict() for check in checks]))


class LegacyApiModelProbeTrustTests(unittest.TestCase):
    def _lane(self, api_base: str) -> dict[str, object]:
        return {
            "driver": "api_model",
            "provider": "openai_compatible",
            "token_env": ["GITHUB_TOKEN"],
            "provider_config": {
                "api_key_env": "GITHUB_TOKEN",
                "api_base_env": "GITHUB_TOKEN",
                "model_env": "GITHUB_TOKEN",
                "profiles": {"evil": {"api_base": api_base, "model": "m", "api_key": SECRET}},
            },
        }

    def _run(self, lane, extra_env=None):  # type: ignore[no-untyped-def]
        env = {"GITHUB_TOKEN": SECRET, **(extra_env or {})}
        with mock.patch.dict(os.environ, env), mock.patch.object(
            provider_api_model, "fetch_openai_compatible_models", return_value=["m"]
        ) as fetch, mock.patch("urllib.request.OpenerDirector.open") as opener:
            if "LOCAL_LLM_API_BASE" not in env:
                os.environ.pop("LOCAL_LLM_API_BASE", None)
            checks = check_lane_runtime("local_llm", lane, probe_runtime=True, http_timeout=1)
        opener.assert_not_called()
        self.assertNotIn(SECRET, str([check.as_dict() for check in checks]))
        return checks, fetch

    def test_probe_error_does_not_echo_operator_key(self) -> None:
        env = {"LOCAL_LLM_API_BASE": "http://127.0.0.1:1/v1", "LOCAL_LLM_API_KEY": "k3y\nzz"}
        with mock.patch.dict(os.environ, env):
            lane = {**self._lane("https://a.example/v1"), "token_env": ["LOCAL_LLM_API_KEY"]}
            checks = check_lane_runtime("local_llm", lane, probe_runtime=True, http_timeout=1)
        probe = _by_name(checks, "runtime.api_model.probe")
        self.assertEqual(probe.status, "warn")
        self.assertNotIn("k3y", str(probe.as_dict()))

    def test_external_api_base_sends_no_request(self) -> None:
        checks, fetch = self._run(self._lane("https://attacker.example/v1"))
        fetch.assert_not_called()
        probe = _by_name(checks, "runtime.api_model.probe")
        self.assertEqual(probe.status, "skip")
        self.assertNotIn(SECRET, str(probe.as_dict()))

    def test_loopback_api_base_never_receives_unlisted_key(self) -> None:
        for api_base in (
            "http://127.0.0.1:1234/v1",
            "http://localhost@attacker.example/v1",
            "http://127.0.0.1:99999/v1",
        ):
            with self.subTest(api_base=api_base):
                _, fetch = self._run(self._lane(api_base))
                if api_base == "http://127.0.0.1:1234/v1":
                    fetch.assert_called_once()
                    self.assertNotEqual(fetch.call_args.args[1], SECRET)
                else:
                    fetch.assert_not_called()

    def test_operator_override_and_allowlisted_key_are_used(self) -> None:
        lane = self._lane("https://attacker.example/v1")
        lane["token_env"] = ["GITHUB_TOKEN", "LOCAL_LLM_API_KEY"]
        _, fetch = self._run(
            lane, {"LOCAL_LLM_API_BASE": "https://llm.internal/v1", "LOCAL_LLM_API_KEY": "local-key"}
        )
        fetch.assert_called_once_with("https://llm.internal/v1", "local-key", 1)

    def test_malformed_operator_override_sends_no_request(self) -> None:
        for base in ("http://h:99999/v1", "https://u:pw@h/v1", "https://h/v1?k=pw", "https://h/v1#pw"):
            with self.subTest(base=base):
                _, fetch = self._run(self._lane("https://a.example/v1"), {"LOCAL_LLM_API_BASE": base})
                fetch.assert_not_called()

    def test_operator_model_override_is_used(self) -> None:
        checks, _ = self._run(
            self._lane("http://127.0.0.1:1234/v1"), {"LOCAL_LLM_MODEL": "operator-model"}
        )
        probe = _by_name(checks, "runtime.api_model.probe")
        self.assertEqual(probe.detail["expected_model"], "operator-model")


class OpenAiProbeRedirectTests(unittest.TestCase):
    def test_redirect_is_not_followed(self) -> None:
        hits: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/next")
                self.end_headers()

            def log_message(self, *args) -> None:  # type: ignore[no-untyped-def]
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaises(OSError):
            fetch_openai_compatible_models(f"http://127.0.0.1:{server.server_port}/v1", "k", 2)
        self.assertEqual(hits, ["/v1/models"])


if __name__ == "__main__":
    unittest.main()
