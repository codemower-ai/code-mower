from __future__ import annotations

import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest import mock

from code_mower import cli


CORE = (
    "init", "doctor", "policy", "preflight", "council", "app", "worker", "upgrade", "gate",
    "replay", "mcp", "smoke",
)
OPTIONAL = (
    "slack", "tracker", "context-graph", "context-packs", "cloud", "calibration",
    "release", "builder-experiment", "telemetry", "productivity", "reviewer-metrics",
)
CORE_HEADING = "Core commands:"
OPTIONAL_HEADING = "Optional integrations (plugin-ready):"
LEGACY_HEADING = "Legacy / internal workflow commands:"


def _command_sections(text: str) -> list[tuple[str, tuple[str, ...]]]:
    sections = []
    for block in text.strip().split("\n\n"):
        heading, *rows = block.splitlines()
        if heading.endswith(":") and heading != "Common first run:":
            sections.append((heading, tuple(row.split()[0] for row in rows)))
    return sections


class CliCoreSurfaceTests(unittest.TestCase):
    def test_command_groups_partition_the_registry(self) -> None:
        self.assertEqual(cli.CORE_COMMANDS, CORE)
        self.assertNotIn("board", cli.CORE_COMMANDS)
        self.assertNotIn("board", cli.COMMAND_HANDLERS)
        self.assertNotIn("board", cli.COMMAND_DESCRIPTIONS)
        with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            self.assertEqual(cli.main(["board", "service", "remove"]), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("code-mower board", err.getvalue())
        self.assertIn("launchctl bootout", err.getvalue())
        self.assertNotIn("|| true", err.getvalue())
        self.assertNotIn("rm -f", err.getvalue())
        self.assertIn("ai.codemower.board.", err.getvalue())
        self.assertIs(cli.FIRST_USER_COMMANDS, cli.CORE_COMMANDS)
        self.assertEqual(cli.OPTIONAL_INTEGRATION_COMMANDS, OPTIONAL)
        legacy = cli._legacy_internal_commands()
        self.assertCountEqual(CORE + OPTIONAL + legacy, tuple(cli.COMMAND_HANDLERS))
        advanced = tuple(name for name in cli.COMMAND_HANDLERS if name not in CORE)
        self.assertEqual(cli._advanced_commands(), advanced)
        self.assertEqual(legacy, tuple(name for name in advanced if name not in OPTIONAL))
        for name in cli.COMMAND_HANDLERS:
            self.assertTrue(cli.COMMAND_DESCRIPTIONS[name].strip(), name)
        self.assertEqual(cli._format_command_rows(()), [])

    def test_default_help_only_advertises_core_commands(self) -> None:
        for argv in ([], ["-h"], ["--help"]):
            with self.subTest(argv=argv), redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(argv), 0)
                text = out.getvalue()
                self.assertEqual(text, cli.build_help_text())
                self.assertEqual(_command_sections(text), [(CORE_HEADING, CORE)])
                self.assertIn("code-mower --help-all", text)
                self.assertNotIn(OPTIONAL_HEADING, text)
                self.assertNotIn(LEGACY_HEADING, text)
                for name in cli._advanced_commands():
                    self.assertNotIn(f"  {name} ", text)
                    self.assertNotIn(f"code-mower {name}\n", text)
                    self.assertNotIn(f"code-mower {name} ", text)

    def test_help_all_lists_every_command_once_in_its_group(self) -> None:
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(cli.main(["--help-all"]), 0)
        self.assertEqual(out.getvalue(), cli.build_help_text(show_all=True))
        self.assertEqual(
            _command_sections(out.getvalue()),
            [
                (CORE_HEADING, CORE),
                (OPTIONAL_HEADING, OPTIONAL),
                (LEGACY_HEADING, cli._legacy_internal_commands()),
            ],
        )

    def _parser_help(self, handler: cli.CommandHandler, argv: list[str]) -> str:
        with redirect_stdout(StringIO()) as out, self.assertRaises(SystemExit) as raised:
            handler([*argv, "--help"])
        self.assertEqual(raised.exception.code, 0)
        return out.getvalue()

    def test_gate_help_and_usage_errors(self) -> None:
        text = self._parser_help(cli.main, ["gate"])
        self.assertIn("explain", text)
        self.assertIn("decide", text)
        for argv in (["gate"], ["gate", "unknown"]):
            with self.subTest(argv=argv), redirect_stderr(StringIO()) as err:
                with redirect_stdout(StringIO()) as out, self.assertRaises(SystemExit) as raised:
                    cli.main(argv)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("usage: code-mower gate", err.getvalue())
                self.assertEqual(out.getvalue(), "")

    def test_gate_explain_forwards_the_subcommand_and_exit_code(self) -> None:
        argv = ["explain", "--pr", "42", "--repo", "owner/repo", "--json"]
        with mock.patch.object(cli.code_mower_policy_profiles, "main_gate", return_value=1) as gate:
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(cli.main(["gate", *argv]), 1)
            gate.assert_called_once_with(argv)
        self.assertEqual(out.getvalue(), "")

    def test_gate_decide_matches_direct_decide_json_byte_for_byte(self) -> None:
        argv = ["--id", "ADR-007", "--resolves", "Example finding", "--dry-run", "--json"]
        with redirect_stdout(StringIO()) as direct:
            self.assertEqual(cli.main(["decide", *argv]), 0)
        decisions = cli.code_mower_decisions
        with mock.patch.object(decisions, "main", wraps=decisions.main) as decide:
            with redirect_stdout(StringIO()) as nested:
                self.assertEqual(cli.main(["gate", "decide", *argv]), 0)
            decide.assert_called_once_with(argv)
        self.assertEqual(nested.getvalue(), direct.getvalue())
        self.assertEqual(json.loads(nested.getvalue())["decision"]["id"], "ADR-007")

    def test_direct_commands_keep_their_original_help_output(self) -> None:
        handlers = {
            "decide": cli.code_mower_decisions.main,
            "lanes": cli.code_mower_lane_status.main,
            "audit-findings": cli.code_mower_audit_findings.main,
            "config": cli._config_main,
            "slack": cli.code_mower_slack.main,
            "tracker": cli.code_mower_jira_mutations.main,
            "cloud": cli.code_mower_cloud.main,
            "codex-audit": cli.codex_audit_pr.main,
            "self-update": cli.code_mower_self_update.main,
        }
        for name, handler in handlers.items():
            with self.subTest(command=name):
                self.assertEqual(self._parser_help(cli.main, [name]), self._parser_help(handler, []))

    def test_all_noncore_commands_forward_arguments_and_return_codes_silently(self) -> None:
        argv = ["--offline-contract-probe", "value", "--json"]
        for name in cli._advanced_commands():
            handler = mock.Mock(return_value=7)
            with self.subTest(command=name), mock.patch.dict(cli.COMMAND_HANDLERS, {name: handler}):
                with redirect_stdout(StringIO()) as out:
                    self.assertEqual(cli.main([name, *argv]), 7)
                handler.assert_called_once_with(argv)
                self.assertEqual(out.getvalue(), "")
