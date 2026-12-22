"""Focused tests for v3 zero-workflow upgrade, pin-only sync, and builder-identity sync."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from code_mower import policy_spec, upgrade


class UpgradeZeroWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_zero_workflow_preview_check_and_apply_on_policy_repo(self) -> None:
        policy_path = self.root / policy_spec.POLICY_SPEC_PATH
        policy_path.parent.mkdir(parents=True)
        policy_path.write_text(policy_spec.render_policy_yml(preset="team", gate_publisher="cloud_app"), encoding="utf-8")
        wf_dir = self.root / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        obsolete = wf_dir / "code-mower-gate.yml"
        obsolete.write_text(
            "name: Code Mower gate\non: workflow_dispatch\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo code-mower\n",
            encoding="utf-8",
        )
        ci = wf_dir / "ci.yml"
        ci.write_text("name: CI\non: pull_request\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n", encoding="utf-8")

        dry_report, dry_rc = upgrade.run_upgrade(repo=self.root, to_zero_workflow=True, dry_run=True)
        self.assertEqual((dry_rc, dry_report["status"], dry_report["files_removed"]), (0, "ok", [".github/workflows/code-mower-gate.yml"]))
        self.assertTrue(obsolete.is_file())

        chk_report, chk_rc = upgrade.run_upgrade(repo=self.root, to_zero_workflow=True, check=True)
        self.assertEqual((chk_rc, chk_report["status"]), (upgrade.EXIT_DRIFT, "drift"))

        app_report, app_rc = upgrade.run_upgrade(repo=self.root, to_zero_workflow=True, apply=True)
        self.assertEqual((app_rc, app_report["status"], app_report["files_removed"]), (0, "ok", [".github/workflows/code-mower-gate.yml"]))
        self.assertFalse(obsolete.exists())
        self.assertTrue(ci.is_file())
        self.assertIn("to-zero-workflow", upgrade.render_upgrade_text(app_report))

    def test_default_upgrade_on_policy_repo_runs_zero_workflow_and_fails_cleanly_on_legacy_only(self) -> None:
        with self.assertRaises(upgrade.UpgradeError) as raised:
            upgrade.run_upgrade(repo=self.root, dry_run=True)
        self.assertIn("--to-zero-workflow", str(raised.exception))

        policy_path = self.root / policy_spec.POLICY_SPEC_PATH
        policy_path.parent.mkdir(parents=True)
        policy_path.write_text(policy_spec.render_policy_yml(preset="solo", gate_publisher="cloud_app"), encoding="utf-8")
        report, rc = upgrade.run_upgrade(repo=self.root, dry_run=True)
        self.assertEqual((rc, report["to_zero_workflow"], report["files_removed"]), (0, True, []))

    def test_pin_only_updates_standalone_pin_and_preserves_custom_agent_rules(self) -> None:
        pin_file = self.root / "tools" / "code_mower_standalone_pin.env"
        pin_file.parent.mkdir(parents=True)
        pin_file.write_text('CODE_MOWER_STANDALONE_REF="v2.1.0"\n', encoding="utf-8")
        rules = self.root / ".code-mower" / "AGENT_RULES.md"
        rules.parent.mkdir(parents=True)
        rules.write_text("# Custom repo rules\n", encoding="utf-8")

        report, rc = upgrade.run_upgrade(repo=self.root, pin_only=True, pin="v2.3.0", apply=True)
        self.assertEqual((rc, report["pin_only"]), (0, True))
        self.assertIn('CODE_MOWER_STANDALONE_REF="v2.3.0"', pin_file.read_text(encoding="utf-8"))
        self.assertEqual(rules.read_text(encoding="utf-8"), "# Custom repo rules\n")
        self.assertIn("pin-only", upgrade.render_upgrade_text(report))

    def test_sync_builder_identity_adds_antigravity_entries(self) -> None:
        cfg = self.root / "code-mower.yml"
        cfg.write_text(
            "version: 1\nbuilder_identity:\n  labels:\n    builder:codex: codex\n"
            "  branch_prefixes:\n    codex/: codex\n  trailers:\n    CODE_MOWER_BUILDER:codex: codex\n",
            encoding="utf-8",
        )
        report, rc = upgrade.run_upgrade(repo=self.root, sync_builder_identity=True, apply=True)
        self.assertEqual((rc, report["summary"]["updated"]), (0, 1))
        updated = cfg.read_text(encoding="utf-8")
        for token in ("builder:antigravity: antigravity", "antigravity/: antigravity", "CODE_MOWER_BUILDER:antigravity: antigravity"):
            self.assertIn(token, updated)

    def test_cli_json_and_removed_thin_reusable_flag(self) -> None:
        policy_path = self.root / policy_spec.POLICY_SPEC_PATH
        policy_path.parent.mkdir(parents=True)
        policy_path.write_text(policy_spec.render_policy_yml(preset="team", gate_publisher="cloud_app"), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = upgrade.main(["--repo", str(self.root), "--to-zero-workflow", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["to_zero_workflow"], True)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            upgrade.main(["--repo", str(self.root), "--to-thin-reusable"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
