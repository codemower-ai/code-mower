"""Focused tests for v4.0 zero-workflow upgrade CLI guidance and --fleet dispatch."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from code_mower import upgrade


class UpgradeZeroWorkflowTests(unittest.TestCase):
    def test_dry_run_prints_v4_guidance_and_exits_zero(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = upgrade.main(["--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn(".code-mower/policy.yml", out.getvalue())
        self.assertIn("code-mower init --apply", out.getvalue())
        self.assertIn("code-mower upgrade --fleet", out.getvalue())

        json_out = io.StringIO()
        with redirect_stdout(json_out):
            rc_json = upgrade.main(["--dry-run", "--json"])
        self.assertEqual(rc_json, 0)
        payload = json.loads(json_out.getvalue())
        self.assertEqual((payload["schema"], payload["mode"], payload["status"]), (upgrade.UPGRADE_REPORT_SCHEMA, "dry-run", "ok"))
        self.assertEqual(payload["message"], upgrade.V4_ZERO_WORKFLOW_GUIDANCE)
        self.assertEqual((payload["files"], payload["warnings"], payload["summary"], payload["validation"]), ([], [], {"created": 0, "updated": 0, "unchanged": 0, "preserved": 0}, {"config_valid": None, "actionlint": "skipped"}))

    def test_bare_or_apply_without_fleet_prints_actionable_guidance_and_exits_nonzero(self) -> None:
        for argv, expected_mode in (([], "error"), (["--apply"], "apply")):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = upgrade.main(argv)
            self.assertEqual(rc, upgrade.EXIT_ERROR)
            self.assertIn("code-mower upgrade --fleet", err.getvalue())

            out = io.StringIO()
            with redirect_stdout(out):
                rc_json = upgrade.main([*argv, "--json"])
            self.assertEqual(rc_json, upgrade.EXIT_ERROR)
            payload = json.loads(out.getvalue())
            self.assertEqual((payload["schema"], payload["mode"], payload["status"], payload["validation"]), (upgrade.UPGRADE_REPORT_SCHEMA, expected_mode, "error", {"config_valid": False, "actionlint": "skipped"}))
            self.assertEqual(payload["error"], upgrade.V4_ZERO_WORKFLOW_GUIDANCE)

    def test_fleet_dispatch_delegates_lazily_to_upgrade_fleet(self) -> None:
        with mock.patch("code_mower.upgrade_fleet.main_fleet_upgrade", return_value=0) as m_fleet:
            rc = upgrade.main(["--fleet", "--dry-run", "--version", "4.0.0", "--json"])
        self.assertEqual(rc, 0)
        m_fleet.assert_called_once()
        parsed_args = m_fleet.call_args.args[0]
        self.assertEqual((parsed_args.fleet, parsed_args.dry_run, parsed_args.version, parsed_args.json), (True, True, "4.0.0", True))

    def test_help_and_removed_legacy_flags(self) -> None:
        help_out = io.StringIO()
        with redirect_stdout(help_out), self.assertRaises(SystemExit) as raised:
            upgrade.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("--fleet", help_out.getvalue())
        self.assertIn("--dry-run", help_out.getvalue())

        for removed in ("--pin-only", "--to-zero-workflow", "--keep-local-cli-audits", "--sync-builder-identity", "--to-thin-reusable"):
            with self.subTest(flag=removed), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err_exit:
                upgrade.main([removed])
            self.assertEqual(err_exit.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
