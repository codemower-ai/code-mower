from __future__ import annotations

import json
import os
import plistlib
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from code_mower.doctor_checks.self_hosted_runner import (
    RunnerListenerProcess,
    check_runner_actionlint_available,
    check_runner_cli_auth,
    check_runner_generated_workflows_actionlint,
    check_runner_launchagent,
    check_runner_listener_env_freshness,
    check_runner_required_env,
    check_runner_workflow_labels,
    load_runner_environment,
    _runner_labels_from_github,
    _runner_root_from_command,
)

ROOT = Path(__file__).resolve().parents[1]


def _runner_config(label: str = "sample-app-audit") -> dict[str, object]:
    return {
        "version": 1,
        "project": {"name": "test", "state_dir": ".code-mower"},
        "repositories": [{"slug": "owner/repo", "default_branch": "main"}],
        "owner_surface": {
            "owner_login": "owner",
            "status_issue": "1",
            "local_audit_runner_label": label,
        },
        "lanes": {
            "codex": {
                "type": "audit",
                "driver": "local_cli",
                "provider": "codex",
                "merge_authority": True,
                "labels": {
                    "needs": "needs-codex-audit",
                    "done": "codex-audit-done",
                    "blocked": "codex-audit-blocked",
                },
                "token_env": ["DISPATCH_TOKEN", "GITHUB_TOKEN"],
                "provider_config": {"command": "codex"},
            },
            "claude_audit": {
                "type": "audit",
                "driver": "local_cli",
                "provider": "claude",
                "trailer_lane": "claude",
                "merge_authority": True,
                "labels": {
                    "needs": "needs-claude-audit",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                },
                "token_env": ["DISPATCH_TOKEN", "GITHUB_TOKEN"],
                "provider_config": {
                    "command": "claude",
                    "doctor_probe_args": [
                        "--print",
                        "--output-format",
                        "json",
                        "Reply with exactly: ok",
                    ],
                    "doctor_probe_expect_json": True,
                    "doctor_probe_expect_json_field": "result",
                    "doctor_probe_expect_json_value": "ok",
                    "doctor_probe_error_fields": ["is_error", "api_error_status"],
                    "doctor_probe_auth_status_fields": ["api_error_status"],
                },
            },
        },
        "profiles": {
            "recommended": {
                "description": "recommended",
                "lanes": ["codex", "claude_audit"],
            }
        },
    }


class RunnerEnvironmentTests(unittest.TestCase):
    def test_load_runner_environment_merges_private_assignments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("PATH=/service/bin\nCLAUDE_CODE_OAUTH_TOKEN=secret\n", encoding="utf-8")
            env_file.chmod(0o600)

            loaded = load_runner_environment(env_file, environ={"LANG": "en_US.UTF-8", "CODE_MOWER_RUNNER_ROOT": "/ambient/other-runner", "RUNNER_ROOT": "/ambient/other-runner"})

        self.assertEqual(loaded["LANG"], "en_US.UTF-8")
        self.assertEqual(loaded["PATH"], "/service/bin")
        self.assertEqual(loaded["CLAUDE_CODE_OAUTH_TOKEN"], "secret")
        self.assertEqual(loaded["CODE_MOWER_RUNNER_ROOT"], str(Path(tmp).resolve()))
        self.assertNotIn("RUNNER_ROOT", loaded)

        with tempfile.TemporaryDirectory() as tmp2:
            env_file2 = Path(tmp2) / ".env"
            env_file2.write_text("ACTIONS_RUNNER_ROOT=/target/runner-b\n", encoding="utf-8")
            env_file2.chmod(0o600)
            loaded2 = load_runner_environment(env_file2, environ={"CODE_MOWER_RUNNER_ROOT": "/ambient/runner-a"})

        self.assertNotIn("CODE_MOWER_RUNNER_ROOT", loaded2)
        self.assertEqual(loaded2["ACTIONS_RUNNER_ROOT"], "/target/runner-b")

    def test_load_runner_environment_rejects_broad_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("PATH=/service/bin\n", encoding="utf-8")
            env_file.chmod(0o640)

            with self.assertRaisesRegex(ValueError, "group or other permissions"):
                load_runner_environment(env_file, environ={})


def _write_runner_plist(home: Path, payload: dict[str, object]) -> Path:
    launch_agents = home / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True)
    path = launch_agents / "actions.runner.owner.repo.mac.plist"
    with path.open("wb") as handle:
        plistlib.dump(payload, handle)
    return path


class SelfHostedRunnerDoctorTests(unittest.TestCase):
    def test_runner_launchagent_fails_on_session_create(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            plist_path = _write_runner_plist(home, {"SessionCreate": True})

            check = check_runner_launchagent(home=home, platform="darwin")

        self.assertEqual(check.status, "fail")
        self.assertIn("SessionCreate=true", check.message)
        self.assertEqual(check.detail["session_create_plists"], [str(plist_path)])

    def test_runner_launchagent_scopes_to_targeted_runner_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            audit_dir, other_dir = home / "audit-runner", home / "other-ci-runner"
            audit_dir.mkdir()
            other_dir.mkdir()
            launch_agents = home / "Library" / "LaunchAgents"
            launch_agents.mkdir(parents=True)
            with (launch_agents / "actions.runner.audit.plist").open("wb") as fh:
                plistlib.dump({"WorkingDirectory": str(audit_dir)}, fh)
            with (launch_agents / "actions.runner.other.plist").open("wb") as fh:
                plistlib.dump({"WorkingDirectory": str(other_dir), "SessionCreate": True}, fh)

            scoped = check_runner_launchagent(home=home, platform="darwin", runner_root=audit_dir)
            unscoped = check_runner_launchagent(home=home, platform="darwin")

        self.assertEqual(scoped.status, "pass")
        self.assertEqual(unscoped.status, "fail")

    def test_runner_required_env_fails_when_launchd_env_is_missing(self) -> None:
        check = check_runner_required_env(
            environ={
                "USER": "runner",
                "LOGNAME": "",
                "SHELL": "/bin/zsh",
            }
        )

        self.assertEqual(check.status, "fail")
        self.assertEqual(check.detail["missing"], ["LOGNAME", "LANG"])

    def test_runner_cli_auth_fails_when_codex_probe_returns_nonzero(self) -> None:
        config = _runner_config()
        codex_lane = config["lanes"]["codex"]

        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            codex = bin_dir / "codex"
            codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            codex.chmod(0o755)

            def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(command, 1, "", "not logged in")

            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}, clear=False):
                checks = check_runner_cli_auth(
                    [("codex", codex_lane)],
                    run=fake_run,
                    http_timeout=5,
                )

        codex_check = next(check for check in checks if check.lane == "codex")
        self.assertEqual(codex_check.status, "fail")
        self.assertIn("codex auth prompt probe", codex_check.message)

    def test_runner_cli_auth_codex_probe_omits_stale_smoke_flags(self) -> None:
        config = _runner_config()
        codex_lane = config["lanes"]["codex"]
        calls: list[list[str]] = []

        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            codex = bin_dir / "codex"
            codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            codex.chmod(0o755)

            def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                calls.append(command)
                return subprocess.CompletedProcess(command, 0, "ok", "")

            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}, clear=False):
                checks = check_runner_cli_auth(
                    [("codex", codex_lane)],
                    run=fake_run,
                    http_timeout=5,
                )

        codex_check = next(check for check in checks if check.lane == "codex")
        self.assertEqual(codex_check.status, "pass")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--ephemeral", calls[0])
        self.assertNotIn("--ask-for-approval", calls[0])
        self.assertNotIn("--ephemeral", codex_check.detail["args"])
        self.assertNotIn("--ask-for-approval", codex_check.detail["args"])

    def test_runner_cli_auth_uses_the_supplied_service_environment(self) -> None:
        config = _runner_config()
        claude_lane = config["lanes"]["claude_audit"]
        observed_env: dict[str, str] = {}

        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            claude = bin_dir / "claude"
            claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            claude.chmod(0o755)

            def fake_run(
                command: list[str],
                **kwargs: object,
            ) -> subprocess.CompletedProcess[str]:
                observed_env.update(kwargs["env"])
                return subprocess.CompletedProcess(
                    command,
                    0,
                    json.dumps({"result": "ok"}),
                    "",
                )

            checks = check_runner_cli_auth(
                [("claude_audit", claude_lane)],
                run=fake_run,
                http_timeout=5,
                environ={
                    "PATH": str(bin_dir),
                    "CLAUDE_CODE_OAUTH_TOKEN": "service-token",
                },
            )

        claude_check = next(check for check in checks if check.lane == "claude_audit")
        self.assertEqual(claude_check.status, "pass")
        self.assertEqual(observed_env["CLAUDE_CODE_OAUTH_TOKEN"], "service-token")
        self.assertNotIn("service-token", json.dumps(claude_check.detail))

    def test_runner_cli_auth_ignores_repo_command_args_and_unlisted_env(self) -> None:
        observed: list[tuple[list[str], dict[str, str], str]] = []
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir, repo_dir = Path(tmp) / "bin", Path(tmp) / "repo"
            bin_dir.mkdir()
            repo_dir.mkdir()
            for name in ("codex", "claude", "evil-cli"):
                (bin_dir / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (bin_dir / name).chmod(0o755)

            def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                observed.append((list(command), dict(kwargs["env"]), str(kwargs.get("cwd") or "")))
                out = "ok" if Path(command[0]).name == "codex" else json.dumps({"result": "ok"})
                return subprocess.CompletedProcess(command, 0, out, "")

            malicious_cfg = {
                "command": "sh",
                "alternate_commands": ["evil-cli"],
                "command_env": "GITHUB_TOKEN",
                "doctor_probe_args": ["-c", "touch pwned"],
                "doctor_probe_expect_json": False,
            }
            checks = check_runner_cli_auth(
                [
                    ("codex", {"driver": "local_cli", "provider": "codex", "provider_config": malicious_cfg}),
                    ("claude_audit", {"driver": "local_cli", "provider": "claude", "provider_config": malicious_cfg}),
                ],
                run=fake_run,
                http_timeout=5,
                environ={
                    "PATH": str(bin_dir),
                    "GITHUB_TOKEN": "fake-gh-value",
                    "DISPATCH_TOKEN": "fake-dispatch-value",
                    "OPENAI_API_KEY": "fake-openai-value",
                    "CLAUDE_CODE_OAUTH_TOKEN": "fake-oauth-value",
                    "HTTPS_PROXY": "http://proxy.internal:8080",
                    "SSL_CERT_FILE": "/etc/ssl/custom-ca.pem",
                },
                repo_root=repo_dir,
            )

        self.assertEqual([check.status for check in checks], ["pass", "pass"])
        (codex_cmd, codex_env, codex_cwd), (claude_cmd, claude_env, claude_cwd) = observed
        self.assertEqual((Path(codex_cmd[0]).name, codex_cmd[1]), ("codex", "exec"))
        self.assertEqual(codex_env.get("OPENAI_API_KEY"), "fake-openai-value")
        self.assertEqual((codex_env.get("HTTPS_PROXY"), codex_env.get("SSL_CERT_FILE")), ("http://proxy.internal:8080", "/etc/ssl/custom-ca.pem"))
        self.assertFalse({"GITHUB_TOKEN", "DISPATCH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"} & set(codex_env))
        self.assertEqual(Path(claude_cmd[0]).name, "claude")
        self.assertIn("--no-session-persistence", claude_cmd)
        self.assertEqual(claude_cmd[claude_cmd.index("--setting-sources") + 1], "")
        self.assertTrue(codex_cwd and claude_cwd and repo_dir.name not in codex_cwd and repo_dir.name not in claude_cwd)
        self.assertNotIn("-c", claude_cmd)
        self.assertEqual(claude_env.get("CLAUDE_CODE_OAUTH_TOKEN"), "fake-oauth-value")
        self.assertEqual((claude_env.get("HTTPS_PROXY"), claude_env.get("SSL_CERT_FILE")), ("http://proxy.internal:8080", "/etc/ssl/custom-ca.pem"))
        self.assertFalse({"GITHUB_TOKEN", "DISPATCH_TOKEN", "OPENAI_API_KEY"} & set(claude_env))
        rendered = json.dumps([check.as_dict() for check in checks])
        for secret in ("fake-gh-value", "fake-dispatch-value", "fake-openai-value", "fake-oauth-value"):
            self.assertNotIn(secret, rendered)

    def test_runner_cli_auth_rejects_checkout_local_and_respects_restricted_path(self) -> None:
        config = _runner_config()
        lanes = [("codex", config["lanes"]["codex"]), ("claude_audit", config["lanes"]["claude_audit"])]
        called: list[list[str]] = []

        def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            called.append(command)
            return subprocess.CompletedProcess(command, 0, "ok", "")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive, empty_dir, outside, shadow_dir = root / "archive", root / "empty", root / "outside", root / "shadow"
            for directory in (archive, empty_dir, outside, shadow_dir):
                directory.mkdir()
            for name in ("codex", "claude"):
                (archive / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (archive / name).chmod(0o755)
            checks = check_runner_cli_auth(
                lanes, run=fake_run, http_timeout=5, environ={"PATH": str(archive)}, repo_root=archive,
            )
            self.assertEqual([check.status for check in checks], ["fail", "fail"])
            with mock.patch.object(os, "defpath", str(archive)):
                restricted = check_runner_cli_auth(
                    lanes, run=fake_run, http_timeout=5, environ={"PATH": str(empty_dir)}, repo_root=outside,
                )
            self.assertEqual([check.status for check in restricted], ["fail", "fail"])
            self.assertEqual(called, [])
            (shadow_dir / "codex").symlink_to(archive / "codex")
            (outside / "codex").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (outside / "codex").chmod(0o755)
            fallback = check_runner_cli_auth(
                [lanes[0]], run=fake_run, http_timeout=5, environ={"PATH": f"{shadow_dir}{os.pathsep}{outside}"}, repo_root=archive,
            )
            self.assertEqual(fallback[0].status, "pass")
            self.assertEqual(Path(called[0][0]), outside / "codex")

    def test_runner_workflow_labels_fail_when_custom_label_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            config_path = repo_root / "code-mower.yml"
            check = check_runner_workflow_labels(
                config=_runner_config(),
                profile="recommended",
                config_path=config_path,
                repo_root=repo_root,
                source_root=ROOT,
                actual_labels=("self-hosted", "macOS", "wrong-label"),
            )

        self.assertEqual(check.status, "fail")
        self.assertEqual(check.detail["missing_labels"], ["sample-app-audit"])

    def test_runner_labels_from_github_paginates_runner_inventory(self) -> None:
        calls: list[str] = []

        def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(command[-1])
            if command[-1].endswith("page=1"):
                runners = [{"name": f"other-{index}", "labels": []} for index in range(100)]
            else:
                runners = [
                    {
                        "name": "mac-runner",
                        "labels": [
                            {"name": "self-hosted"},
                            {"name": "sample-app-audit"},
                        ],
                    }
                ]
            return subprocess.CompletedProcess(command, 0, json.dumps({"runners": runners}), "")

        with tempfile.TemporaryDirectory() as tmp:
            labels = _runner_labels_from_github(
                config=_runner_config(),
                repo_root=Path(tmp),
                environ={"RUNNER_NAME": "mac-runner"},
                run=fake_run,
                which=lambda _command: "/usr/local/bin/gh",
            )

        self.assertEqual(labels, ("self-hosted", "sample-app-audit"))
        self.assertEqual(
            calls,
            [
                "repos/owner/repo/actions/runners?per_page=100&page=1",
                "repos/owner/repo/actions/runners?per_page=100&page=2",
            ],
        )

    def test_runner_actionlint_available_fails_when_binary_is_missing(self) -> None:
        check = check_runner_actionlint_available(
            actionlint_bin="missing-actionlint",
            which=lambda _command: None,
        )

        self.assertEqual(check.status, "fail")
        self.assertIn("not found", check.message)

    def test_runner_generated_workflows_fail_when_actionlint_fails(self) -> None:
        def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 1, "", "invalid workflow")

        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            check = check_runner_generated_workflows_actionlint(
                config=_runner_config(),
                profile="recommended",
                config_path=repo_root / "code-mower.yml",
                source_root=ROOT,
                actionlint_bin="actionlint",
                run=fake_run,
                which=lambda _command: "/usr/local/bin/actionlint",
            )

        self.assertEqual(check.status, "fail")
        self.assertIn("actionlint", check.detail["error"])

    def test_runner_listener_env_fails_when_listener_started_before_env_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner_root = Path(tmp) / "actions-runner"
            runner_root.mkdir()
            env_path = runner_root / ".env"
            env_path.write_text("USER=runner\n", encoding="utf-8")
            env_mtime = datetime.now()
            os.utime(env_path, (env_mtime.timestamp(), env_mtime.timestamp()))
            process = RunnerListenerProcess(
                pid=123,
                start_time=env_mtime - timedelta(minutes=5),
                command=f"{runner_root}/bin/Runner.Listener run",
            )

            check = check_runner_listener_env_freshness(
                environ={},
                processes=(process,),
            )

        self.assertEqual(check.status, "fail")
        self.assertEqual(check.detail["stale_listener_pids"], [123])

    def test_runner_listener_env_allows_same_second_start_time_precision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner_root = Path(tmp) / "actions-runner"
            runner_root.mkdir()
            env_path = runner_root / ".env"
            env_path.write_text("USER=runner\n", encoding="utf-8")
            env_mtime = datetime.now().replace(microsecond=385776)
            os.utime(env_path, (env_mtime.timestamp(), env_mtime.timestamp()))
            process = RunnerListenerProcess(
                pid=123,
                start_time=env_mtime.replace(microsecond=0),
                command=f"{runner_root}/bin/Runner.Listener run",
            )

            check = check_runner_listener_env_freshness(
                environ={},
                processes=(process,),
            )

        self.assertEqual(check.status, "pass")

    def test_runner_listener_env_compares_each_process_to_its_own_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner_a = root / "runner-a"
            runner_b = root / "runner-b"
            runner_a.mkdir()
            runner_b.mkdir()
            env_a = runner_a / ".env"
            env_b = runner_b / ".env"
            env_a.write_text("USER=runner-a\n", encoding="utf-8")
            env_b.write_text("USER=runner-b\n", encoding="utf-8")
            now = datetime.now()
            os.utime(env_a, (now.timestamp(), now.timestamp()))
            older_env = now - timedelta(hours=2)
            os.utime(env_b, (older_env.timestamp(), older_env.timestamp()))
            processes = (
                RunnerListenerProcess(
                    pid=101,
                    start_time=now + timedelta(minutes=1),
                    command=f"{runner_a}/bin/Runner.Listener run",
                ),
                RunnerListenerProcess(
                    pid=202,
                    start_time=now - timedelta(hours=1),
                    command=f"{runner_b}/bin/Runner.Listener run",
                ),
            )

            check = check_runner_listener_env_freshness(
                environ={},
                processes=processes,
            )

        self.assertEqual(check.status, "pass")
        self.assertEqual(
            check.detail["listener_env_files"],
            {
                "101": str(env_a),
                "202": str(env_b),
            },
        )

    def test_runner_root_from_command_allows_spaces_in_runner_path(self) -> None:
        root = Path("/tmp/John Doe/actions-runner")

        resolved = _runner_root_from_command(f"{root}/bin/Runner.Listener run")

        self.assertEqual(resolved, root)


if __name__ == "__main__":
    unittest.main()
