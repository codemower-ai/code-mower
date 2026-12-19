from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import antigravity_cli_audit_pr, gemini_cli_audit_pr
from code_mower.provider_runners.process import EPHEMERAL_AUTH_RELPATHS


class AntigravityCliAuditPrTests(unittest.TestCase):
    def test_build_antigravity_audit_argv_structure(self) -> None:
        workspace = Path("/tmp/mock-workspace")
        argv = antigravity_cli_audit_pr.build_antigravity_audit_argv(
            command="agy",
            workspace_dir=workspace,
            prompt_instruction="Read prompt.txt and return JSON.",
            timeout_seconds=300,
            model="gemini-2.5-pro",
        )

        self.assertIsInstance(argv, list)
        self.assertTrue(all(isinstance(item, str) for item in argv))
        self.assertEqual(argv[0], "agy")
        self.assertIn("--sandbox", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertEqual(argv[argv.index("--json-schema") + 1], str(antigravity_cli_audit_pr.VERDICT_SCHEMA_PATH.resolve()))
        self.assertIn("--add-dir", argv)
        self.assertEqual(argv[argv.index("--add-dir") + 1], str(workspace))
        self.assertIn("--print-timeout", argv)
        self.assertEqual(argv[argv.index("--print-timeout") + 1], "300s")
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-2.5-pro")
        self.assertIn("--print", argv)
        self.assertEqual(
            argv[argv.index("--print") + 1],
            "Read prompt.txt and return JSON.",
        )
        self.assertLess(
            argv.index("--output-format"),
            argv.index("--add-dir"),
        )

    def test_build_antigravity_audit_argv_without_model(self) -> None:
        workspace = Path("/tmp/mock-workspace")
        argv = antigravity_cli_audit_pr.build_antigravity_audit_argv(
            command="agy",
            workspace_dir=workspace,
            prompt_instruction="Review PR.",
            timeout_seconds=60,
        )
        self.assertEqual(argv[argv.index("--model") + 1], antigravity_cli_audit_pr.DEFAULT_ANTIGRAVITY_MODEL)
        self.assertIn("--sandbox", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_capability_probe_success(self) -> None:
        help_output = """
Usage of agy:
  --add-dir                       Add a directory to the workspace
  --json-schema                   JSON schema path
  --new-project                   Fresh project
  --model                         Set model
  --output-format                 Output format
  --settings                      Session settings
  --print                         Run a single prompt non-interactively and print the response
  --print-timeout                 Timeout for print mode wait
  --sandbox                       Run in a sandbox with terminal restrictions enabled
"""
        with mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["agy", "--help"],
                0,
                stdout=help_output,
                stderr="",
            ),
        ) as mock_run:
            antigravity_cli_audit_pr.verify_antigravity_cli_contract(
                "agy",
                cwd=Path("/tmp"),
                env={},
            )
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args[0][0], ["agy", "--help"])

    def test_capability_probe_missing_permission_flag_fails_closed(self) -> None:
        help_output = """
Usage of agy:
  --add-dir                       Add a directory to the workspace
  --print                         Run a single prompt non-interactively and print the response
  --print-timeout                 Timeout for print mode wait
  --sandbox                       Run in a sandbox with terminal restrictions enabled
"""
        with mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["agy", "--help"],
                0,
                stdout=help_output,
                stderr="",
            ),
        ):
            with self.assertRaises(antigravity_cli_audit_pr.AntigravityCliUnsupportedError) as ctx:
                antigravity_cli_audit_pr.verify_antigravity_cli_contract(
                    "agy",
                    cwd=Path("/tmp"),
                    env={},
                )
            error_message = str(ctx.exception)
            self.assertIn("--json-schema", error_message)
            self.assertIn("Antigravity CLI must support", error_message)

    def test_capability_probe_failed_command_raises_unsupported_error(self) -> None:
        with mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["agy", "--help"],
                1,
                stdout="",
                stderr="command failed",
            ),
        ):
            with self.assertRaises(antigravity_cli_audit_pr.AntigravityCliUnsupportedError) as ctx:
                antigravity_cli_audit_pr.verify_antigravity_cli_contract(
                    "agy",
                    cwd=Path("/tmp"),
                    env={},
                )
            self.assertIn("Antigravity CLI must support", str(ctx.exception))

    def test_run_antigravity_cli_audit_passes_structured_argv(self) -> None:
        calls: list[list[str]] = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            if "--help" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout="--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema",
                    stderr="",
                )
            verdict_payload = {
                "status": "SUCCESS",
                "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "Clean code.", "findings": []},
                "usage": {"input_tokens": 120, "output_tokens": 45, "total_tokens": 165},
            }
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=json.dumps(verdict_payload),
                stderr="",
            )

        with (
            mock.patch.dict(
                "os.environ",
                {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": ""},
                clear=False,
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request",
                return_value={"head": {"sha": "abc123"}},
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request_diff",
                return_value="diff --git a/file.py b/file.py\n+new line\n",
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.subprocess.run",
                side_effect=fake_run,
            ),
        ):
            payload = antigravity_cli_audit_pr.run_antigravity_cli_audit(
                repo="owner/repo",
                pr_number=42,
                github_token="secret-token",
                command="agy",
                allow_ambient_home=True,
            )

        self.assertEqual(len(calls), 2)
        help_args, audit_args = calls

        self.assertEqual(help_args, ["agy", "--help"])

        self.assertEqual(audit_args[0], "agy")
        self.assertIn("--sandbox", audit_args)
        self.assertNotIn("--dangerously-skip-permissions", audit_args)
        self.assertIn("--settings", audit_args)
        self.assertTrue(Path(audit_args[audit_args.index("--settings") + 1]).is_absolute())
        self.assertIn("--json-schema", audit_args)
        self.assertEqual(audit_args[audit_args.index("--model") + 1], antigravity_cli_audit_pr.DEFAULT_ANTIGRAVITY_MODEL)
        self.assertIn("--add-dir", audit_args)
        self.assertIn("--print-timeout", audit_args)
        self.assertIn("--print", audit_args)
        self.assertTrue(all(isinstance(arg, str) for arg in audit_args))

        self.assertEqual(payload["verdict"]["verdict"], "pass")
        self.assertEqual(payload["mode"], "antigravity-cli-audit")
        self.assertEqual(payload["returncode"], 0)

    def test_run_antigravity_cli_audit_unsupported_cli_fails_closed(self) -> None:
        def fake_run(args, **kwargs):
            if "--help" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout="--print --print-timeout --sandbox --add-dir",
                    stderr="",
                )
            raise AssertionError("Audit subprocess should not be reached when capability probe fails")

        with (
            mock.patch.dict(
                "os.environ",
                {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": ""},
                clear=False,
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request",
                return_value={"head": {"sha": "abc123"}},
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request_diff",
                return_value="diff --git a/file.py b/file.py\n+new line\n",
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.subprocess.run",
                side_effect=fake_run,
            ),
        ):
            with self.assertRaises(antigravity_cli_audit_pr.AntigravityCliUnsupportedError) as ctx:
                antigravity_cli_audit_pr.run_antigravity_cli_audit(
                    repo="owner/repo",
                    pr_number=42,
                    github_token="secret-token",
                    command="agy",
                    allow_ambient_home=True,
                )
            self.assertIn("--json-schema", str(ctx.exception))

    def test_successful_blocked_verdict_parsing(self) -> None:
        blocked_json = {
            "schema": "codeMower.codexAudit.v1",
            "verdict": "blocked",
            "summary": "Security regression identified.",
            "findings": [
                {
                    "severity": "P1",
                    "title": "Unsanitized command input",
                    "file": "audit.py",
                    "line": 55,
                    "detail": "Passing unsanitized shell string to subprocess.",
                }
            ],
        }

        def fake_run(args, **kwargs):
            if "--help" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout="--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema",
                    stderr="",
                )
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=json.dumps({"status": "SUCCESS", "structured_output": blocked_json}),
                stderr="",
            )

        with (
            mock.patch.dict(
                "os.environ",
                {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": ""},
                clear=False,
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request",
                return_value={"head": {"sha": "abc123"}},
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request_diff",
                return_value=(
                    "diff --git a/audit.py b/audit.py\n"
                    "--- a/audit.py\n"
                    "+++ b/audit.py\n"
                    "@@ -54,2 +54,3 @@ def run(cmd):\n"
                    " args = cmd\n"
                    "+subprocess.run(args, shell=True)\n"
                    " return args\n"
                ),
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.subprocess.run",
                side_effect=fake_run,
            ),
        ):
            payload = antigravity_cli_audit_pr.run_antigravity_cli_audit(
                repo="owner/repo",
                pr_number=42,
                github_token="secret-token",
                command="agy",
                allow_ambient_home=True,
            )

        self.assertEqual(payload["verdict"]["verdict"], "blocked")
        self.assertEqual(payload["verdict"]["blocker_count"], 1)
        self.assertEqual(payload["verdict"]["findings"][0]["severity"], "P1")
        self.assertEqual(
            payload["verdict"]["findings"][0]["title"],
            "Unsanitized command input",
        )

    def test_main_unsupported_cli_returns_one_and_prints_actionable_error(self) -> None:
        def fake_run(args, **kwargs):
            return subprocess.CompletedProcess(
                args,
                0,
                stdout="--print --print-timeout --sandbox --add-dir",
                stderr="",
            )

        stderr_buf = io.StringIO()
        with (
            mock.patch(
                "code_mower.gemini_cli_audit_pr.resolve_github_token",
                return_value="test-token",
            ),
            mock.patch.dict("os.environ", {"ANTIGRAVITY_CLI_USE_AMBIENT_HOME": "1"}),
            mock.patch.dict(
                "os.environ",
                {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": ""},
                clear=False,
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request",
                return_value={"head": {"sha": "abc123"}},
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request_diff",
                return_value="diff --git a/a b/a\n",
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.subprocess.run",
                side_effect=fake_run,
            ),
            redirect_stderr(stderr_buf),
        ):
            exit_code = antigravity_cli_audit_pr.main(
                ["--repo", "owner/repo", "--pr", "42"]
            )

        self.assertEqual(exit_code, 1)
        err_output = stderr_buf.getvalue()
        self.assertIn("error:", err_output)
        self.assertIn("--json-schema", err_output)

    def test_main_success_verdict_returns_zero(self) -> None:
        def fake_run(args, **kwargs):
            if "--help" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout="--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema",
                    stderr="",
                )
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=json.dumps({"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "Looks good.", "findings": []}}),
                stderr="",
            )

        stdout_buf = io.StringIO()
        with (
            mock.patch(
                "code_mower.gemini_cli_audit_pr.resolve_github_token",
                return_value="test-token",
            ),
            mock.patch.dict("os.environ", {"ANTIGRAVITY_CLI_USE_AMBIENT_HOME": "1"}),
            mock.patch.dict(
                "os.environ",
                {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": ""},
                clear=False,
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request",
                return_value={"head": {"sha": "abc123"}},
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.fetch_pull_request_diff",
                return_value="diff --git a/a b/a\n",
            ),
            mock.patch(
                "code_mower.gemini_cli_audit_pr.subprocess.run",
                side_effect=fake_run,
            ),
            redirect_stdout(stdout_buf),
        ):
            exit_code = antigravity_cli_audit_pr.main(
                ["--repo", "owner/repo", "--pr", "42", "--json"]
            )

        self.assertEqual(exit_code, 0)
        output_payload = json.loads(stdout_buf.getvalue())
        self.assertEqual(output_payload["verdict"]["verdict"], "pass")

    def test_ambient_home_opt_in_required(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            antigravity_cli_audit_pr.run_antigravity_cli_audit(
                repo="owner/repo",
                pr_number=42,
                github_token="token",
                allow_ambient_home=False,
            )
        self.assertIn("requires explicit ambient-home opt-in", str(ctx.exception))
        self.assertIn("ANTIGRAVITY_CLI_USE_AMBIENT_HOME=1", str(ctx.exception))

    def test_api_key_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            antigravity_cli_audit_pr.run_antigravity_cli_audit(
                repo="owner/repo",
                pr_number=42,
                github_token="token",
                antigravity_api_key="api-key-123",
                allow_ambient_home=True,
            )
        self.assertIn("does not currently support Gemini API keys", str(ctx.exception))

    def test_google_model_guard_schema_and_envelope_fail_closed(self) -> None:
        self.assertEqual(antigravity_cli_audit_pr.resolve_antigravity_model(env={"CODE_MOWER_ANTIGRAVITY_MODEL": "gemini-4-neon-xhigh", "ANTIGRAVITY_MODEL": "gemini-4-neon-low"}), "gemini-4-neon-xhigh")
        self.assertEqual(antigravity_cli_audit_pr.resolve_antigravity_model(env={"ANTIGRAVITY_MODEL": "gemini-4-neon-medium"}), "gemini-4-neon-medium")
        deny_rules = antigravity_cli_audit_pr.ANTIGRAVITY_SESSION_SETTINGS_OBJECT["permissions"]["deny"]
        self.assertTrue(all(r in deny_rules for r in ("command(*)", "write_file(*)", "read_url(*)", "mcp(*)", "unsandboxed(*)")))
        rel_argv = antigravity_cli_audit_pr.build_antigravity_audit_argv(command="agy", workspace_dir=Path("/tmp/w"), prompt_instruction="p", schema_path=Path("s.json"), settings_path=Path("cfg.json"))
        self.assertTrue(Path(rel_argv[rel_argv.index("--json-schema") + 1]).is_absolute() and Path(rel_argv[rel_argv.index("--settings") + 1]).is_absolute())
        for bad_model in ("claude-opus-5-5-high", "gpt-5", "", "--evil", "gemini 4"):
            with self.assertRaises(ValueError):
                antigravity_cli_audit_pr.validate_antigravity_model(bad_model)
        for bad_status in ("", None, 0, {"code": 500}):
            with self.assertRaises(antigravity_cli_audit_pr.AntigravityCliEnvelopeError):
                antigravity_cli_audit_pr.parse_antigravity_json_envelope(json.dumps({"status": bad_status, "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}))
        with self.assertRaises(antigravity_cli_audit_pr.AntigravityCliEnvelopeError):
            antigravity_cli_audit_pr.parse_antigravity_json_envelope(json.dumps({"structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}))
        for bad_env in (
            {"status": "SUCCESS", "structured_output": None, "response": json.dumps({"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []})},
            {"status": "SUCCESS", "structured_output": {"verdict": "pass", "summary": "ok", "findings": []}},
            {"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": [], "extra": 1}},
            {"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": ["P1"], "title": "t", "file": "a.py", "line": 1, "detail": "d"}]}},
            {"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "a.py", "line": True, "detail": "d"}]}},
            {"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok"}},
            {"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": "bad"}},
        ):
            with self.assertRaises(ValueError):
                antigravity_cli_audit_pr.parse_antigravity_json_envelope(json.dumps(bad_env))
        for bad_json in (
            '{"status": "ERROR", "status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}',
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "verdict": "pass", "summary": "ok", "findings": []}}',
            '{"status": "SUCCESS", "usage": {"cost": NaN}, "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}',
            '{"status": "SUCCESS", "usage": {"cost": Infinity}, "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}',
            '{"status": "SUCCESS", "usage": {"cost": 1e400}, "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}',
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "a.py", "line": 42.5, "detail": "d"}]}}',
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "a.py", "line": 42.000000000000001, "detail": "d"}]}}',
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "a.py", "line": 0, "detail": "d"}]}}',
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "s", "findings": [{"severity": "P3", "title": "t", "file": "a.py", "line": -1, "detail": "d"}]}}',
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": []}}',
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P3", "title": "t", "file": "a.py", "line": 1, "detail": "d"}]}}',
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "", "line": 1, "detail": "d"}]}}',
        ):
            with self.assertRaises(ValueError):
                antigravity_cli_audit_pr.parse_antigravity_json_envelope(bad_json)
        # Schema-valid integral float line numbers (42.0 / 4.2e1) are normalized to int.
        parsed_float_line = antigravity_cli_audit_pr.parse_antigravity_json_envelope(
            '{"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "a.py", "line": 4.2e1, "detail": "d"}]}}'
        )
        self.assertIs(type(parsed_float_line["findings"][0]["line"]), int)
        self.assertEqual(parsed_float_line["findings"][0]["line"], 42)
        # Rejected NaN envelope in run_antigravity_cli_audit must not leak NaN into raw_output/usage JSON artifacts.
        nan_stdout = '{"status": "SUCCESS", "usage": {"cost": NaN}, "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}'
        def _nan_run(args, **kwargs):
            if "--help" in args:
                return subprocess.CompletedProcess(args, 0, stdout="--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=nan_stdout, stderr="")
        with (
            mock.patch.dict("os.environ", {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": ""}, clear=False),
            mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request", return_value={"head": {"sha": "abc123"}}),
            mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request_diff", return_value="diff --git a/f.py b/f.py\n+x\n"),
            mock.patch("code_mower.gemini_cli_audit_pr.subprocess.run", side_effect=_nan_run),
        ):
            nan_payload = antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", command="agy", allow_ambient_home=True)
        self.assertNotIn("raw_output", nan_payload)
        self.assertNotIn("usage", nan_payload)
        self.assertEqual(nan_payload["verdict"]["verdict"], "unknown")
        self.assertTrue(json.dumps(nan_payload, allow_nan=False))

    def test_verdict_blocker_invariants_and_diff_citation_validation(self) -> None:
        sample_diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -10,2 +10,3 @@ def f():\n"
            " keep = 1\n"
            "+bug = 2\n"
            " return bug\n"
            "diff --git a/old.py b/old.py\n"
            "deleted file mode 100644\n"
            "--- a/old.py\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-a = 1\n"
            "-b = 2\n"
            "diff --git a/dir/my file.py b/dir/my file.py\n"
            "--- a/dir/my file.py\t\n"
            "+++ b/dir/my file.py\t\n"
            "@@ -1 +1 @@\n"
            "-x = 1\n"
            "+x = 2\n"
            "diff --git a/a.png b/a.png\n"
            "Binary files a/a.png and b/a.png differ\n"
        )

        def _run_with(structured: dict[str, object], *, diff_text: str = sample_diff, max_diff_bytes: int = 120_000) -> dict[str, object]:
            def _fake(args, **kwargs):
                if "--help" in args:
                    return subprocess.CompletedProcess(args, 0, stdout="--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema", stderr="")
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"status": "SUCCESS", "structured_output": structured}), stderr="")
            with (
                mock.patch.dict("os.environ", {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": ""}, clear=False),
                mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request", return_value={"head": {"sha": "abc123"}}),
                mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request_diff", return_value=diff_text),
                mock.patch("code_mower.gemini_cli_audit_pr.subprocess.run", side_effect=_fake),
            ):
                return antigravity_cli_audit_pr.run_antigravity_cli_audit(
                    repo="owner/repo", pr_number=42, github_token="tok", command="agy", allow_ambient_home=True, max_diff_bytes=max_diff_bytes
                )

        # pass with P1 finding on a valid reviewed hunk line promotes to blocked.
        promoted = _run_with({"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": [{"severity": "P1", "title": "t", "file": "app.py", "line": 11, "detail": "d"}]})
        self.assertEqual(promoted["verdict"]["verdict"], "blocked")
        self.assertEqual(promoted["verdict"]["blocker_count"], 1)
        # Deleted/binary files without surviving text accept line 1; spaced paths accept hunk line.
        for valid_file, valid_line in (("old.py", 1), ("a.png", 1), ("dir/my file.py", 1)):
            ok = _run_with({"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P2", "title": "t", "file": valid_file, "line": valid_line, "detail": "d"}]})
            self.assertEqual(ok["verdict"]["verdict"], "blocked")
        # pass with metadata:0 P3 advisory finding remains usable pass.
        p3_pass = _run_with({"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": [{"severity": "P3", "title": "note", "file": "metadata", "line": 0, "detail": "d"}]})
        self.assertEqual(p3_pass["verdict"]["verdict"], "pass")
        # Blocked without blockers, empty file, out-of-diff file, out-of-hunk line, or deleted-file line>1 all fail closed.
        for invalid in (
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": []},
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P3", "title": "t", "file": "app.py", "line": 11, "detail": "d"}]},
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "", "line": 1, "detail": "d"}]},
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "missing.py", "line": 1, "detail": "d"}]},
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "app.py", "line": 99, "detail": "d"}]},
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "old.py", "line": 2, "detail": "d"}]},
        ):
            res = _run_with(invalid)
            self.assertEqual(res["verdict"]["verdict"], "unknown")
            self.assertTrue(res["verdict"]["parse_failed"])
        # Citation beyond clipped diff truncation boundary fails closed.
        clipped_res = _run_with(
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "a.png", "line": 1, "detail": "d"}]},
            max_diff_bytes=120,
        )
        self.assertEqual(clipped_res["verdict"]["verdict"], "unknown")
        self.assertTrue(clipped_res["verdict"]["parse_failed"])
        # Clipped mid-line right after '+' must reject that cut-off hunk line.
        cut_diff = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -10,1 +10,2 @@\n keep = 1\n+bug = 2\n"
        cut_limit = cut_diff.index("+bug = 2") + 1
        cut_hunk_res = _run_with(
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "app.py", "line": 11, "detail": "d"}]},
            diff_text=cut_diff, max_diff_bytes=cut_limit,
        )
        self.assertEqual(cut_hunk_res["verdict"]["verdict"], "unknown")
        # Clipped after a complete `diff --git` header before its hunk must NOT allow line 1 fallback.
        hdr_limit = cut_diff.index("--- a/app.py")
        hdr_only_res = _run_with(
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "app.py", "line": 1, "detail": "d"}]},
            diff_text=cut_diff, max_diff_bytes=hdr_limit,
        )
        self.assertEqual(hdr_only_res["verdict"]["verdict"], "unknown")
        # Clipped leading deletion hunk (@@ -1 +0,0 @@) in a non-deleted file must NOT allow line 1 fallback.
        lead_del_diff = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +0,0 @@\n-old\n@@ -20 +19 @@\n-x\n+y\n"
        lead_del_res = _run_with(
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P1", "title": "t", "file": "app.py", "line": 1, "detail": "d"}]},
            diff_text=lead_del_diff, max_diff_bytes=lead_del_diff.index("@@ -20"),
        )
        self.assertEqual(lead_del_res["verdict"]["verdict"], "unknown")
        # Clipping right at section end, after "diff", or inside the next header preserves completed run.sh:1 while rejecting next.py:1.
        mode_then_next = "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\ndiff --git a/next.py b/next.py\n"
        run_end = mode_then_next.index("diff --git a/next.py")
        for clip_at in (run_end, run_end + 4, mode_then_next.index("b/next.py") + 4):
            mode_ok = _run_with(
                {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P2", "title": "t", "file": "run.sh", "line": 1, "detail": "d"}]},
                diff_text=mode_then_next, max_diff_bytes=clip_at,
            )
            self.assertEqual(mode_ok["verdict"]["verdict"], "blocked")
            next_bad = _run_with(
                {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P2", "title": "t", "file": "next.py", "line": 1, "detail": "d"}]},
                diff_text=mode_then_next, max_diff_bytes=clip_at,
            )
            self.assertEqual(next_bad["verdict"]["verdict"], "unknown")
        # Clipping 1 byte before run.sh finishes rejects run.sh:1.
        mode_short = _run_with(
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P2", "title": "t", "file": "run.sh", "line": 1, "detail": "d"}]},
            diff_text=mode_then_next, max_diff_bytes=run_end - 1,
        )
        self.assertEqual(mode_short["verdict"]["verdict"], "unknown")
        # Exact Git paths with leading/trailing whitespace are preserved and accepted when in diff.
        ws_diff = "diff --git a/config.py  b/config.py \n--- a/config.py \t\n+++ b/config.py \t\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        ws_res = _run_with(
            {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "s", "findings": [{"severity": "P2", "title": "t", "file": "config.py ", "line": 1, "detail": "d"}]},
            diff_text=ws_diff,
        )
        self.assertEqual(ws_res["verdict"]["verdict"], "blocked")
        self.assertEqual(ws_res["verdict"]["findings"][0]["file"], "config.py ")

    def test_effort_calibration_hook_validation_contract_and_env(self) -> None:
        self.assertEqual((antigravity_cli_audit_pr.resolve_antigravity_effort(env={}), antigravity_cli_audit_pr.resolve_antigravity_effort(env={"CODE_MOWER_ANTIGRAVITY_EFFORT": "Medium"}), antigravity_cli_audit_pr.resolve_antigravity_effort("LOW", env={"CODE_MOWER_ANTIGRAVITY_EFFORT": "high"})), (None, "medium", "low"))
        for bad in ("none", "--evil", "ultra", "", 123):
            with self.assertRaises(ValueError):
                antigravity_cli_audit_pr.validate_antigravity_effort(bad)  # type: ignore[arg-type]
        argv_eff = antigravity_cli_audit_pr.build_antigravity_audit_argv(workspace_dir=Path("/tmp/w"), prompt_instruction="p", effort="low")
        argv_env = antigravity_cli_audit_pr.build_antigravity_audit_argv(workspace_dir=Path("/tmp/w"), prompt_instruction="p", env={"CODE_MOWER_ANTIGRAVITY_EFFORT": "low"})
        with mock.patch.dict("os.environ", {"CODE_MOWER_ANTIGRAVITY_EFFORT": "medium"}, clear=False):
            argv_os = antigravity_cli_audit_pr.build_antigravity_audit_argv(workspace_dir=Path("/tmp/w"), prompt_instruction="p")
        self.assertTrue("--effort" not in antigravity_cli_audit_pr.build_antigravity_audit_argv(workspace_dir=Path("/tmp/w"), prompt_instruction="p", env={}) and argv_eff[argv_eff.index("--effort") + 1] == "low" and argv_env[argv_env.index("--effort") + 1] == "low" and argv_os[argv_os.index("--effort") + 1] == "medium")
        seen_calls, base_help = [], "--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema"
        def _run_with_help(help_out: str, effort_arg: str | None = None, env_extra: dict[str, str] | None = None) -> dict[str, object]:
            seen_calls.clear()
            _fake = lambda args, **kw: (seen_calls.append(list(args)), subprocess.CompletedProcess(args, 0, stdout=help_out if "--help" in args else json.dumps({"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}), stderr=""))[1]  # noqa: E731
            with mock.patch.dict("os.environ", {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": "", "CODE_MOWER_ANTIGRAVITY_EFFORT": "", **(env_extra or {})}, clear=False), mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request", return_value={"head": {"sha": "abc123"}}), mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request_diff", return_value="diff --git a/a.py b/a.py\n+x\n"), mock.patch("code_mower.gemini_cli_audit_pr.subprocess.run", side_effect=_fake):
                return antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True, effort=effort_arg)
        with self.assertRaises(antigravity_cli_audit_pr.AntigravityCliUnsupportedError) as ctx:
            _run_with_help(base_help, effort_arg="medium")
        ok_res = _run_with_help(base_help + " --effort", env_extra={"CODE_MOWER_ANTIGRAVITY_EFFORT": "medium"})
        self.assertTrue("--effort" in str(ctx.exception) and (ok_res["effort"], ok_res["diagnostics"]["effort"], seen_calls[1][seen_calls[1].index("--effort") + 1]) == ("medium", "medium", "medium"))  # type: ignore[index]

    def test_delta_context_file_and_env_validation_wrapping_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            advisory_file, symlink_file, bin_file, empty_file = (root / n for n in ("advisory.md", "link.md", "bin.md", "empty.md"))
            advisory_file.write_text("Prior note: check null guard in src/app.py.\n", encoding="utf-8")
            empty_file.write_text(" \n", encoding="utf-8")
            symlink_file.symlink_to(advisory_file)
            bin_file.write_bytes(b"a\x00b")
            for bad_path, kw in ((symlink_file, {}), (root / "missing.md", {}), (bin_file, {}), (empty_file, {}), (advisory_file, {"max_bytes": 4})):
                with self.assertRaises(ValueError):
                    antigravity_cli_audit_pr.load_antigravity_delta_context_file(bad_path, **kw)  # type: ignore[arg-type]
            for bad_ctx in ({"delta_context_file": advisory_file, "include_delta_context": False}, {"delta_context_file": advisory_file, "delta_context_text": "inline"}):
                with self.assertRaises(ValueError):
                    antigravity_cli_audit_pr.resolve_antigravity_delta_context(**bad_ctx)  # type: ignore[arg-type]
            self.assertEqual(antigravity_cli_audit_pr.resolve_antigravity_delta_context(include_delta_context=False, env={"CODE_MOWER_DELTA_CONTEXT_FILE": str(advisory_file)}), ("", False, "none"))
            self.assertEqual(antigravity_cli_audit_pr.resolve_antigravity_delta_context(env={"CODE_MOWER_DELTA_CONTEXT": "0", "CODE_MOWER_DELTA_CONTEXT_FILE": str(advisory_file)}), ("", False, "none"))
            self.assertEqual(antigravity_cli_audit_pr.resolve_antigravity_delta_context(env={"CODE_MOWER_DELTA_CONTEXT": "disabled", "CODE_MOWER_DELTA_CONTEXT_FILE": str(advisory_file)}), ("", False, "none"))
            self.assertEqual(antigravity_cli_audit_pr.resolve_antigravity_delta_context(include_delta_context=True, env={"CODE_MOWER_DELTA_CONTEXT": "0", "CODE_MOWER_DELTA_CONTEXT_FILE": str(advisory_file)})[1:], (True, "env_file"))
            self.assertEqual(antigravity_cli_audit_pr.resolve_antigravity_delta_context(env={"CODE_MOWER_DELTA_CONTEXT": "1"}), ("", True, "env_flag_no_file"))
            captured_prompts: list[str] = []
            def _fake_run(args, **kw):
                if "--help" in args:
                    return subprocess.CompletedProcess(args, 0, stdout="--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema --effort", stderr="")
                captured_prompts.append((Path(kw["cwd"]) / "antigravity-cli.prompt-input.txt").read_text(encoding="utf-8"))
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}), stderr="")
            out_dir = root / "out"
            for call_kw, env_cfg, exp_src in (({"delta_context_file": advisory_file, "output_dir": out_dir}, {}, "cli_file"), ({}, {"CODE_MOWER_DELTA_CONTEXT": "1", "CODE_MOWER_DELTA_CONTEXT_FILE": str(advisory_file)}, "env_file"), ({}, {"CODE_MOWER_DELTA_CONTEXT_FILE": str(advisory_file)}, "env_file")):
                with mock.patch.dict("os.environ", {"CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": "", "CODE_MOWER_ANTIGRAVITY_EFFORT": "", "CODE_MOWER_DELTA_CONTEXT": "", "CODE_MOWER_DELTA_CONTEXT_FILE": "", **env_cfg}, clear=False), mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request", return_value={"head": {"sha": "abc123"}}), mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request_diff", return_value="diff --git a/a.py b/a.py\n+x\n") as m_diff, mock.patch("code_mower.gemini_cli_audit_pr.subprocess.run", side_effect=_fake_run):
                    res = antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True, effort="low", **call_kw)  # type: ignore[arg-type]
                self.assertEqual((m_diff.call_count, res["effort"], res["diagnostics"]["delta_mode"], res["diagnostics"]["delta_source"], res["diagnostics"]["delta_context_included"]), (1, "low", "advisory", exp_src, True))  # type: ignore[index]
            before, after = captured_prompts[0].split("BEGIN PRIOR ROUND DELTA CONTEXT", 1)
            self.assertTrue("do not narrow review scope or skip files in the PR diff" in before and "Prior note: check null guard" in after and json.loads((out_dir / "antigravity-cli.summary.json").read_text(encoding="utf-8"))["diagnostics"]["delta_mode"] == "advisory")
            buf = io.StringIO()
            with mock.patch.dict("os.environ", {"ANTIGRAVITY_CLI_USE_AMBIENT_HOME": "1", "GITHUB_TOKEN": "tok"}, clear=False), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", return_value={"verdict": {"verdict": "pass"}, "returncode": 0}) as m_run, redirect_stdout(buf):
                rc = antigravity_cli_audit_pr.main(["--repo", "owner/repo", "--pr", "42", "--effort", "low", "--delta-context-file", str(advisory_file), "--json"])
            self.assertEqual((rc, m_run.call_args.kwargs["effort"], m_run.call_args.kwargs["delta_context_file"]), (0, "low", advisory_file))

    def _assert_audit_home(
        self, home: str | None, *, platform: str = "darwin", source_home: Path | None = None,
        fallback: bool = False, auth_relpath: str | None = None,
    ) -> None:
        def fake_run(args, *, cwd, env, **kwargs):
            root = Path(cwd).resolve().parent
            self.assertEqual(env["HOME"], home if fallback else str(root / "home"))
            for key, relpath in {
                "XDG_CONFIG_HOME": "home/.config",
                "XDG_CACHE_HOME": "home/.cache",
                "XDG_STATE_HOME": "home/.local/state",
                "TMPDIR": "tmp", "TEMP": "tmp", "TMP": "tmp",
            }.items():
                self.assertEqual(Path(env[key]), root / relpath, key)
            if "--help" in args:
                help_text = " ".join(antigravity_cli_audit_pr.ANTIGRAVITY_HELP_SENTINELS)
                return subprocess.CompletedProcess(args, 0, stdout=help_text, stderr="")

            settings = Path(args[args.index("--settings") + 1])
            self.assertEqual(settings.parent, root)
            self.assertEqual(
                json.loads(settings.read_text(encoding="utf-8")),
                antigravity_cli_audit_pr.ANTIGRAVITY_SESSION_SETTINGS_OBJECT,
            )
            for subdir in (".gemini", ".gemini/antigravity-cli"):
                self.assertEqual((Path(env["HOME"]) / subdir / "settings.json").is_file(), not fallback)
            if auth_relpath:
                self.assertTrue((Path(env["HOME"]) / auth_relpath).is_file())
            verdict = {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}
            output = json.dumps({"status": "SUCCESS", "structured_output": verdict})
            return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

        with (
            mock.patch("sys.platform", platform),
            mock.patch.dict("os.environ", {"HOME": home} if home is not None else {}, clear=True),
            mock.patch.object(gemini_cli_audit_pr, "fetch_pull_request", return_value={"head": {"sha": "abc123"}}),
            mock.patch.object(gemini_cli_audit_pr, "fetch_pull_request_diff", return_value="diff --git a/a.py b/a.py\n+x\n"),
            mock.patch.object(subprocess, "run", side_effect=fake_run),
            mock.patch.object(
                gemini_cli_audit_pr, "write_google_cli_safety_settings",
                wraps=gemini_cli_audit_pr.write_google_cli_safety_settings,
            ) as write_settings,
        ):
            result = antigravity_cli_audit_pr.run_antigravity_cli_audit(
                repo="owner/repo", pr_number=42, github_token="tok",
                allow_ambient_home=True, isolate_home=True, source_home=source_home,
            )
        self.assertEqual(result["verdict"]["verdict"], "pass")
        self.assertEqual(write_settings.call_count, 0 if fallback else 1)
        diagnostics = result["diagnostics"]
        self.assertIs(diagnostics["preserve_ambient_home"], fallback)
        self.assertIs(diagnostics["ephemeral_home"], not fallback)
        self.assertIs(diagnostics["macos_keychain_home_fallback"], fallback)

    def test_macos_keychain_preserves_only_home_and_uses_session_settings(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            self._assert_audit_home(home, fallback=True)
            self.assertFalse((Path(home) / ".gemini").exists())

    def test_macos_any_allowlisted_auth_file_keeps_home_isolated(self) -> None:
        for relpath in EPHEMERAL_AUTH_RELPATHS["antigravity"]:
            with self.subTest(relpath=relpath), tempfile.TemporaryDirectory() as home:
                auth = Path(home) / relpath
                auth.parent.mkdir(parents=True)
                auth.write_text("{}\n", encoding="utf-8")
                self._assert_audit_home(home, auth_relpath=relpath)

    def test_keychain_fallback_requires_macos_and_valid_implicit_home(self) -> None:
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as other:
            for source in (Path(home), Path(other)):
                with self.subTest(source=source):
                    self._assert_audit_home(home, source_home=source)
            for invalid in (str(Path(home) / "missing"), ".", "", None):
                with self.subTest(home=invalid):
                    self._assert_audit_home(invalid)
            self._assert_audit_home(home, platform="linux")

    def test_gemini_keychain_fallback_requires_opt_in_and_default_auth(self) -> None:
        with (
            tempfile.TemporaryDirectory() as home,
            tempfile.TemporaryDirectory() as other,
            mock.patch("sys.platform", "darwin"),
            mock.patch.dict("os.environ", {"HOME": home}, clear=True),
            mock.patch.object(gemini_cli_audit_pr, "fetch_pull_request", return_value={"head": {"sha": "abc123"}}),
            mock.patch.object(gemini_cli_audit_pr, "fetch_pull_request_diff", return_value="diff --git a/a.py b/a.py\n+x\n"),
            mock.patch.object(subprocess, "run") as run,
        ):
            opted_in = {"allow_macos_keychain_home_fallback": True, "ephemeral_home_source": Path(home)}
            for options in (
                {"ephemeral_home_source": Path(home)},
                {**opted_in, "gemini_api_key": "explicit"},
                {**opted_in, "ephemeral_auth_relpaths": ()},
                {**opted_in, "ephemeral_home_source": Path(other)},
                {**opted_in, "ephemeral_home_source": None},
            ):
                with self.subTest(options=options):
                    run.side_effect = [
                        subprocess.CompletedProcess([], 0, gemini_cli_audit_pr.GEMINI_STDIN_HELP_SENTINEL, ""),
                        subprocess.CompletedProcess([], 0, '{"verdict":"pass","summary":"ok","findings":[]}', ""),
                    ]
                    result = gemini_cli_audit_pr.run_gemini_cli_audit(
                        repo="owner/repo", pr_number=42, github_token="tok", **options,
                    )
                    self.assertFalse(result["diagnostics"]["macos_keychain_home_fallback"])
                    self.assertTrue(result["diagnostics"]["ephemeral_home"])
                    self.assertNotEqual(run.call_args.kwargs["env"]["HOME"], home)

    def test_keychain_fallback_rejects_preserve_ambient_home(self) -> None:
        with mock.patch.object(gemini_cli_audit_pr, "fetch_pull_request") as fetch:
            with self.assertRaisesRegex(ValueError, "preserve_ambient_home"):
                gemini_cli_audit_pr.run_gemini_cli_audit(
                    repo="owner/repo", pr_number=42, github_token="tok",
                    preserve_ambient_home=True, allow_macos_keychain_home_fallback=True,
                )
            fetch.assert_not_called()

    def test_ephemeral_home_isolation_default_and_raw_ambient_escape_hatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirty_home = Path(tmp) / "dirty-home"
            (dirty_home / ".gemini").mkdir(parents=True)
            (dirty_home / ".gemini/oauth_creds.json").write_text('{"token":"ok"}\n', encoding="utf-8")
            (dirty_home / ".gemini/plugins.json").write_text('{"plugins":["x"]}\n', encoding="utf-8")
            seen_envs: list[dict[str, str]] = []
            def _fake(args, **kw):
                if "--help" in args:
                    return subprocess.CompletedProcess(args, 0, stdout="--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema", stderr="")
                seen_envs.append(dict(kw["env"]))
                iso = Path(kw["env"]["HOME"])
                self.assertTrue((iso / ".gemini/oauth_creds.json").is_file() and (iso / ".gemini/settings.json").is_file() and (iso / ".gemini/antigravity-cli/settings.json").is_file() and not (iso / ".gemini/plugins.json").exists())
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}), stderr="")
            with mock.patch.dict("os.environ", {"HOME": str(dirty_home), "CODE_MOWER_ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_MODEL": ""}, clear=False), mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request", return_value={"head": {"sha": "abc123"}}), mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request_diff", return_value="diff --git a/a.py b/a.py\n+x\n"), mock.patch("code_mower.gemini_cli_audit_pr.subprocess.run", side_effect=_fake):
                res = antigravity_cli_audit_pr.run_antigravity_cli_audit(repo="owner/repo", pr_number=42, github_token="tok", allow_ambient_home=True)
            self.assertNotEqual(seen_envs[0]["HOME"], str(dirty_home))
            self.assertTrue(res["diagnostics"]["ephemeral_home"] and not res["diagnostics"]["preserve_ambient_home"])
            self.assertFalse(antigravity_cli_audit_pr._resolve_isolate_home(env={"ANTIGRAVITY_CLI_RAW_AMBIENT_HOME": "1"}))
            self.assertFalse(antigravity_cli_audit_pr._resolve_isolate_home(env={"CODE_MOWER_EPHEMERAL_RUNNER_HOME": "0"}))
            with self.assertRaises(ValueError):
                antigravity_cli_audit_pr._resolve_isolate_home(env={"CODE_MOWER_EPHEMERAL_RUNNER_HOME": "bogus"})

    def test_live_prompt_includes_recall_floor_reminder(self) -> None:
        prompt, _ = gemini_cli_audit_pr.build_prompt(
            repo="owner/repo",
            pr_number=42,
            pr_meta={"title": "Fix check", "body": "Body"},
            head_sha="a" * 40,
            diff="diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+x = 1\n",
            prompt_lenses=("base-audit",),
            display_name=antigravity_cli_audit_pr.DEFAULT_ANTIGRAVITY_DISPLAY_NAME,
        )
        self.assertIn(gemini_cli_audit_pr.RECALL_FLOOR_REMINDER, prompt)
        self.assertIn("flag every concrete, reproducible P0-P2 regression", prompt)
        self.assertIn("keep speculative hardening beyond the PR's stated contract as advisory P3", prompt)


if __name__ == "__main__":
    unittest.main()
