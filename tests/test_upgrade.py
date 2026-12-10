"""Unit and integration tests for single-command `code-mower upgrade`."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from code_mower import cli, config, init, upgrade, workflow_actionlint

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = ROOT / "src" / "code_mower" / "templates" / "code-mower.example.yml"


def _make_repo(parent: Path, name: str = "repo", *, builders: tuple[str, ...] = ()) -> Path:
    repo = parent / name
    repo.mkdir()
    plan = init.render_init_plan(
        config.load_config(EXAMPLE_CONFIG), profile_id="recommended", config_path=str(EXAMPLE_CONFIG),
        builders=builders, repo_root=repo, source_kind="explicit_repository_config",
    )
    with tempfile.TemporaryDirectory() as stage_raw:
        stage = Path(stage_raw) / "out"
        init.apply_init_plan(plan, stage, source_root=ROOT)
        for entry in plan.data["generated_files"]:
            rel = str(entry["path"])
            dst = repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stage / rel, dst)
    return repo


class UpgradeTests(unittest.TestCase):
    def test_fresh_init_repo_check_is_clean_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report, code = upgrade.run_upgrade(repo=_make_repo(Path(tmp)), check=True)
            self.assertEqual(code, 0)
            self.assertEqual(report["schema"], upgrade.UPGRADE_REPORT_SCHEMA)
            self.assertEqual((report["summary"]["created"], report["summary"]["updated"]), (0, 0))
            self.assertGreater(report["summary"]["unchanged"], 10)
            self.assertIn("code-mower.yml", report["preserved_customizations"])
            self.assertTrue(report["validation"]["config_valid"])

    def test_drifted_workflow_check_dry_run_apply_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            gate, script = repo / ".github/workflows/code-mower-gate.yml", repo / "tools/run_codex_audit_pr.sh"
            gate_drifted = gate.read_text(encoding="utf-8") + "\n# drifted-line\n"
            gate.write_text(gate_drifted, encoding="utf-8")
            script.unlink()

            check_report, check_code = upgrade.run_upgrade(repo=repo, check=True)
            self.assertEqual((check_code, check_report["summary"]["updated"], check_report["summary"]["created"]), (1, 1, 1))
            self.assertEqual((gate.read_text(encoding="utf-8"), script.exists()), (gate_drifted, False))

            dry_report, dry_code = upgrade.run_upgrade(repo=repo, dry_run=True)
            by_path = {f["path"]: f for f in dry_report["files"]}
            self.assertEqual((dry_code, by_path[".github/workflows/code-mower-gate.yml"]["status"], by_path["tools/run_codex_audit_pr.sh"]["status"], script.exists()), (0, "update", "create", False))
            self.assertGreater(by_path[".github/workflows/code-mower-gate.yml"]["removed_lines"], 0)

            apply_report, apply_code = upgrade.run_upgrade(repo=repo)
            self.assertEqual((apply_code, apply_report["summary"]["updated"], apply_report["summary"]["created"]), (0, 1, 1))
            self.assertTrue(script.is_file() and (stat.S_IMODE(script.stat().st_mode) & 0o111) != 0)
            self.assertNotIn("# drifted-line", gate.read_text(encoding="utf-8"))

            second_report, second_code = upgrade.run_upgrade(repo=repo)
            self.assertEqual((second_code, second_report["summary"]["created"], second_report["summary"]["updated"]), (0, 0, 0))

    def test_preserves_custom_config_unrelated_workflows_app_step_builders_and_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp), builders=("codex",))
            cfg_file = repo / "code-mower.yml"
            custom_cfg = "# repo-specific comment\n" + cfg_file.read_text(encoding="utf-8")
            cfg_file.write_text(custom_cfg, encoding="utf-8")
            custom_ci = repo / ".github/workflows/my-ci.yml"
            custom_ci.write_text("name: My CI\non: push\n", encoding="utf-8")
            pin_file = repo / "tools/code_mower_standalone_pin.env"
            pin_file.write_text(
                'CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"\n'
                'CODE_MOWER_STANDALONE_REF="v1.7.0"\n', encoding="utf-8",
            )
            gate = repo / ".github/workflows/code-mower-gate.yml"
            gate.write_text(gate.read_text(encoding="utf-8").replace(
                "          permission-statuses: write\n",
                "          permission-statuses: write\n          owner: example-org\n", 1,
            ), encoding="utf-8")
            notify = repo / ".github/workflows/needs-owner-notify.yml"
            notify.write_text(notify.read_text(encoding="utf-8").replace(
                "    steps:\n",
                "    steps:\n      - name: Mint custom GitHub App token\n        id: app-token\n"
                "        uses: actions/create-github-app-token@fee1f7d63c2ff003460e3d139729b119787bc349\n"
                "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n"
                "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n\n", 1,
            ), encoding="utf-8")

            report1, code1 = upgrade.run_upgrade(repo=repo)
            self.assertEqual(code1, 0)
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), custom_cfg)
            self.assertEqual(custom_ci.read_text(encoding="utf-8"), "name: My CI\non: push\n")
            self.assertEqual((report1["builders"], report1["pin_ref"]), (["codex"], "v1.7.0"))
            self.assertIn("github_app_token_step", report1["preserved_customizations"])
            self.assertIn("standalone_pin", report1["preserved_customizations"])
            self.assertIn("owner: example-org", gate.read_text(encoding="utf-8"))
            self.assertIn("CODE_MOWER_APP_ID", notify.read_text(encoding="utf-8"))
            self.assertIn("steps.app-token.outputs.token", notify.read_text(encoding="utf-8"))

            report2, code2 = upgrade.run_upgrade(repo=repo)
            self.assertEqual(code2, 0)
            self.assertEqual((report2["summary"]["updated"], report2["summary"]["created"]), (0, 0))

            pin_report, pin_code = upgrade.run_upgrade(repo=repo, pin="v1.8.0")
            self.assertEqual((pin_code, pin_report["pin_ref"]), (0, "v1.8.0"))
            pin_text = pin_file.read_text(encoding="utf-8")
            self.assertIn('CODE_MOWER_STANDALONE_REF="v1.8.0"', pin_text)
            self.assertIn('CODE_MOWER_STANDALONE_REPO_URL="https://github.com/example/code-mower.git"', pin_text)

    def test_security_rejects_symlinks_invalid_pin_and_invalid_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.yml"
            outside.write_text("do-not-touch\n", encoding="utf-8")

            r1 = _make_repo(root, "r1")
            gate = r1 / ".github/workflows/code-mower-gate.yml"
            gate.unlink()
            os.symlink(outside, gate)
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=r1, no_actionlint=True)
            self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-touch\n")

            r2 = _make_repo(root, "r2")
            outside_dir = root / "outside-wf"
            outside_dir.mkdir()
            shutil.rmtree(r2 / ".github/workflows")
            os.symlink(outside_dir, r2 / ".github/workflows")
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=r2, no_actionlint=True)

            r3 = _make_repo(root, "r3")
            for bad_pin in ("../bad", "v1.0; rm -rf /", "<pin-a-reviewed-code-mower-commit-or-tag>", "v1.0\n", "a//b", "v1/"):
                with self.assertRaises(upgrade.UpgradeError, msg=bad_pin):
                    upgrade.run_upgrade(repo=r3, pin=bad_pin, no_actionlint=True)
            (r3 / "code-mower.yml").write_text("schema_version: invalid\n", encoding="utf-8")
            with self.assertRaises(upgrade.UpgradeError):
                upgrade.run_upgrade(repo=r3, no_actionlint=True)

    def test_actionlint_unavailable_and_failure_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            with patch.object(workflow_actionlint, "run_actionlint_on_workflows", side_effect=workflow_actionlint.WorkflowLintUnavailable("missing")):
                report, code = upgrade.run_upgrade(repo=repo, check=True)
            self.assertEqual((code, report["validation"]["actionlint"]), (0, "skipped_not_installed"))

            gate = repo / ".github/workflows/code-mower-gate.yml"
            gate.write_text("# drifted\n", encoding="utf-8")
            with patch.object(workflow_actionlint, "run_actionlint_on_workflows", side_effect=workflow_actionlint.WorkflowLintError("bad yaml")):
                with self.assertRaises(upgrade.UpgradeError) as ctx:
                    upgrade.run_upgrade(repo=repo)
            self.assertEqual((ctx.exception.actionlint, gate.read_text(encoding="utf-8")), ("failed", "# drifted\n"))

    def test_cli_dispatch_help_json_and_exit_codes(self) -> None:
        help_buf = io.StringIO()
        with redirect_stdout(help_buf), self.assertRaises(SystemExit) as cm:
            cli.main(["upgrade", "--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("--pin", help_buf.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            out, text_out, err_out = io.StringIO(), io.StringIO(), io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(["upgrade", "--repo", str(repo), "--check", "--json", "--no-actionlint"]), 0)
            self.assertEqual(json.loads(out.getvalue())["schema"], upgrade.UPGRADE_REPORT_SCHEMA)

            (repo / ".github/workflows/code-mower-gate.yml").write_text("# drift\n", encoding="utf-8")
            with redirect_stdout(text_out):
                self.assertEqual(cli.main(["upgrade", "--repo", str(repo), "--check", "--no-actionlint"]), 1)
            self.assertIn("git diff", text_out.getvalue())

            with redirect_stderr(err_out):
                self.assertEqual(cli.main(["upgrade", "--repo", str(repo), "--pin", "../bad"]), 2)
            self.assertIn("error:", err_out.getvalue())


if __name__ == "__main__":
    unittest.main()
