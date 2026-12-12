from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from code_mower import __version__, agent_rules, cli as code_mower_cli, init as code_mower_init, lane_status, upgrade as code_mower_upgrade
from code_mower.config import ConfigError, load_config, validate_config
from code_mower.package_rendering import _render_provider_catalog
ROOT, VALID_SHA, EXPECTED_PIN = Path(__file__).resolve().parents[1], "0123456789abcdef0123456789abcdef01234567", f"v{__version__}"


class ThinProfileTests(unittest.TestCase):
    def _run_cli(self, cwd: Path, argv: list[str]) -> tuple[int, str, str]:
        prev_cwd, out_buf, err_buf = Path.cwd(), io.StringIO(), io.StringIO()
        try:
            os.chdir(cwd)
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc = code_mower_cli.main(argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_init_profile_thin_creates_only_three_files_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace, out_dir = Path(tmp) / "fresh-repo", Path(tmp) / "fresh-repo/.code-mower.generated"
            workspace.mkdir()
            rc_dry, out_dry, err_dry = self._run_cli(workspace, ["init", "--profile", "thin", "--json"])
            self.assertEqual(rc_dry, 0, msg=err_dry)
            plan = json.loads(out_dry)
            paths = [e["path"] for e in plan["generated_files"]]
            self.assertTrue(set(paths) == {"code-mower.yml", ".github/workflows/code-mower.yml", ".code-mower/AGENT_RULES.md"} and not any(p.startswith("tools/") for p in paths) and {"CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"}.issubset(plan["required_secrets"]))
            rc_apply, out_apply, err_apply = self._run_cli(workspace, ["init", "--profile", "thin", "--apply", "--output-dir", str(out_dir), "--json"])
            self.assertTrue(rc_apply == 0 and json.loads(out_apply)["placeholder_files"] == [] and not (out_dir / "tools").exists(), msg=err_apply)
            self.assertEqual((sorted(p.name for p in (out_dir / ".github/workflows").iterdir()), sorted(p.name for p in (out_dir / ".code-mower").iterdir())), (["code-mower.yml"], ["AGENT_RULES.md"]))
            cfg_path, wf_path = out_dir / "code-mower.yml", out_dir / ".github/workflows/code-mower.yml"
            loaded, wf_text = load_config(cfg_path), wf_path.read_text(encoding="utf-8")
            self.assertTrue(self._run_cli(out_dir, ["config", "validate", str(cfg_path)])[0] == 0 and validate_config(loaded) == [] and loaded["merge_authority_excludes_author"] and loaded["profiles"]["thin"]["lanes"] == ["codex", "claude_audit"] and "secrets: inherit" not in wf_text)
            gate_job = yaml.safe_load(wf_text)["jobs"]["gate"]
            self.assertEqual((gate_job["uses"], gate_job["with"]["runtime_ref"], gate_job["with"]["lane_profile"], gate_job["with"]["use_github_app_token"], gate_job["secrets"]["CODE_MOWER_APP_ID"], gate_job["secrets"]["CODE_MOWER_APP_PRIVATE_KEY"]), (f"{agent_rules.REUSABLE_GATE_WORKFLOW}@{EXPECTED_PIN}", EXPECTED_PIN, "thin", True, "${{ secrets.CODE_MOWER_APP_ID }}", "${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}"))
            self.assertTrue("github.event_name != 'issue_comment' || github.event.issue.pull_request" in " ".join(gate_job["if"].split()) and "CODE_MOWER_DECISION" not in gate_job["if"])
            detected = agent_rules.detect_thin_gate_caller(wf_text)
            self.assertTrue(detected is not None and not any(detected[k] for k in ("invalid_secrets", "invalid_permissions", "invalid_job_if", "invalid_workflow_run_workflows")))
            if actionlint_bin := shutil.which("actionlint"):
                self.assertEqual(subprocess.run([actionlint_bin, str(wf_path)], capture_output=True, text=True, check=False).returncode, 0)

    def test_thin_profile_pin_override_app_optout_and_fail_closed_ref(self) -> None:
        starter_cfg = load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        plan_sha = code_mower_init.render_init_plan(starter_cfg, profile_id="thin", package_mode=True, repo_root=None, reusable_gate_ref=VALID_SHA, use_github_app_token=False)
        self.assertNotIn("CODE_MOWER_APP_ID", plan_sha.data["required_secrets"])
        self.assertRaises(ConfigError, code_mower_init.render_init_plan, starter_cfg, profile_id="thin", package_mode=True, repo_root=None, builders=("codex",))
        g_plan = code_mower_init.render_init_plan(starter_cfg, profile_id="thin", package_mode=True, repo_root=None, graphify=True)
        self.assertTrue("graphify" in g_plan.data.get("optional_integrations", {}) and "Optional Graphify setup" in g_plan.text and len(g_plan.data["generated_files"]) == 3)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            code_mower_init.apply_init_plan(plan_sha, out, source_root=ROOT)
            wf_text = (out / ".github/workflows/code-mower.yml").read_text(encoding="utf-8")
            self.assertTrue(f"{agent_rules.REUSABLE_GATE_WORKFLOW}@{VALID_SHA}" in wf_text and "use_github_app_token: false" in wf_text and "CODE_MOWER_APP_ID:" not in wf_text)
            self.assertRaises(ConfigError, code_mower_init.render_init_plan, starter_cfg, profile_id="thin", package_mode=True, repo_root=None, reusable_gate_ref="main")

    def test_upgrade_supports_thin_profile_and_pin_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, stage = Path(tmp) / "thin-repo", Path(tmp) / "stage"
            repo.mkdir()
            self.assertEqual(self._run_cli(repo, ["init", "--profile", "thin", "--apply", "--output-dir", str(stage), "--skip-actionlint", "--json"])[0], 0)
            for rel in ("code-mower.yml", ".github/workflows/code-mower.yml", ".code-mower/AGENT_RULES.md"):
                (repo / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(stage / rel, repo / rel)
            self.assertEqual((code_mower_upgrade.run_upgrade(repo=repo, check=True, no_actionlint=True)[1], code_mower_upgrade.run_upgrade(repo=repo, pin="v1.10.0", no_actionlint=True)[1]), (0, 0))
            wf_text = (repo / ".github/workflows/code-mower.yml").read_text(encoding="utf-8")
            self.assertTrue(f"{agent_rules.REUSABLE_GATE_WORKFLOW}@v1.10.0" in wf_text and 'runtime_ref: "v1.10.0"' in wf_text and not (repo / "tools").exists())

    def test_thin_preserves_existing_config_custom_bindings_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, stage, stage2 = Path(tmp) / "existing", Path(tmp) / "stage", Path(tmp) / "stage2"
            repo.mkdir()
            cfg = load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
            cfg = {**cfg, "audit": {**cfg["audit"], "budget_usd": "4.50"}, "owner_surface": {**cfg["owner_surface"], "owner_login": "octocat", "status_issue": "42", "lane_runner_builders": ["codex"]}, "decisions": {"authorities": ["octocat"]}, "profiles": {k: v for k, v in cfg["profiles"].items() if k != "thin"}}
            (repo / "code-mower.yml").write_text(_render_provider_catalog(cfg), encoding="utf-8")
            with mock.patch("code_mower.participants.pick_participants", side_effect=lambda init_p: tuple(init_p)) as picker_mock:
                self.assertEqual(self._run_cli(repo, ["init", "code-mower.yml", "--profile", "thin", "--interactive", "--json"])[0], 0)
                self.assertTrue(set(picker_mock.call_args.args[0]) >= {"codex", "claude"})
            self.assertEqual(self._run_cli(repo, ["init", "code-mower.yml", "--profile", "thin", "--apply", "--output-dir", str(stage), "--skip-actionlint", "--json"])[0], 0)
            preserved = load_config(stage / "code-mower.yml")
            self.assertTrue(validate_config(preserved) == [] and {"thin", "recommended", "deep_review"}.issubset(preserved["profiles"]) and "greptile" in preserved["lanes"])
            self.assertEqual((preserved["audit"]["budget_usd"], preserved["owner_surface"]["owner_login"], preserved["owner_surface"]["status_issue"], preserved["decisions"]["authorities"]), ("4.50", "octocat", "42", ["octocat"]))
            for rel in ("code-mower.yml", ".code-mower/AGENT_RULES.md"):
                (repo / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(stage / rel, repo / rel)
            wf_path = repo / ".github/workflows/code-mower.yml"
            wf_path.parent.mkdir(parents=True)
            wf_path.write_text((stage / ".github/workflows/code-mower.yml").read_text(encoding="utf-8").replace("secrets.CODE_MOWER_APP_ID", "secrets.CUSTOM_APP_ID").replace("secrets.CODE_MOWER_APP_PRIVATE_KEY", "secrets.CUSTOM_APP_KEY").replace("      audit_bot_authors_json:", '      claude_audit_bot_authors: "custom-claude[bot]"\n      audit_bot_authors_json:'), encoding="utf-8")
            self.assertEqual(self._run_cli(repo, ["init", "code-mower.yml", "--profile", "thin", "--apply", "--output-dir", str(stage2), "--skip-actionlint", "--json"])[0], 0)
            req_sec = json.loads((stage2 / "code-mower-init-plan.json").read_text(encoding="utf-8"))["required_secrets"]
            reinit_wf = (stage2 / ".github/workflows/code-mower.yml").read_text(encoding="utf-8")
            self.assertTrue({"CUSTOM_APP_ID", "CUSTOM_APP_KEY"}.issubset(req_sec) and "CODE_MOWER_APP_ID" not in req_sec and all(t in reinit_wf for t in ("secrets.CUSTOM_APP_ID", "secrets.CUSTOM_APP_KEY", 'claude_audit_bot_authors: "custom-claude[bot]"')))
            shutil.copy2(stage2 / ".github/workflows/code-mower.yml", wf_path)
            self.assertEqual(code_mower_upgrade.run_upgrade(repo=repo, pin="v1.10.0", no_actionlint=True)[1], 0)
            upgraded_wf = wf_path.read_text(encoding="utf-8")
            self.assertTrue(all(t in upgraded_wf for t in (f"{agent_rules.REUSABLE_GATE_WORKFLOW}@v1.10.0", "secrets.CUSTOM_APP_ID", "secrets.CUSTOM_APP_KEY", 'claude_audit_bot_authors: "custom-claude[bot]"')))
            for git_cmd in (["git", "init", "-q"], ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"]):
                subprocess.run(git_cmd, cwd=repo, check=True)
            self.assertIn("gh workflow run code-mower-gate.yml ", lane_status._gate_rerun_command("owner/repo", 7, VALID_SHA))
            pr_stub = [{"number": 7, "title": "t", "url": "u", "headRefName": "b", "headRefOid": VALID_SHA, "author": {"login": "dev"}, "isDraft": False, "mergeStateStatus": "CLEAN", "updatedAt": "2026-01-01T00:00:00Z", "labels": [], "statusCheckRollup": []}]
            sub, prev_cwd = repo / "sub" / "dir", Path.cwd()
            sub.mkdir(parents=True)
            try:
                os.chdir(sub)
                for target_repo, remote_wfs, expected_wf in (("owner/repo", [], "code-mower.yml"), ("owner/repo", [{"path": ".github/workflows/code-mower-gate.yml", "name": "Code Mower gate", "state": "active"}], "code-mower-gate.yml"), ("owner/remote-thin", [{"path": ".github/workflows/code-mower-gate.yml", "name": "Unrelated Gate", "state": "active"}, {"path": ".github/workflows/code-mower.yml", "name": "Code Mower", "state": "active"}], "code-mower.yml"), ("owner/other", [{"path": ".github/workflows/code-mower.yml", "name": "Custom CI", "state": "active"}], "code-mower-gate.yml")):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        self.assertEqual(lane_status.main(["status", "--repo", target_repo, "--json"], gh_json_runner=lambda a, w=remote_wfs: pr_stub if a[:2] == ["pr", "list"] else w if a[:2] == ["workflow", "list"] else [], command_runner=lambda c: subprocess.CompletedProcess(c, 1, "", "")), 0)
                    self.assertIn(f"gh workflow run {expected_wf} ", json.loads(buf.getvalue())["remote"]["pull_requests"][0]["gate_rerun_command"])
            finally:
                os.chdir(prev_cwd)
            repo_cfg, std_wf, yaml_gate = load_config(repo / "code-mower.yml"), repo / ".github/workflows/code-mower-gate.yml", repo / ".github/workflows/code-mower-gate.yaml"
            self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id="recommended", package_mode=True, repo_root=repo)
            wf_path.write_text(upgraded_wf.replace('policy_profile: "team"', 'policy_profile: "regulated"'), encoding="utf-8")
            self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id="thin", package_mode=True, repo_root=repo)
            wf_path.write_text(upgraded_wf, encoding="utf-8")
            std_wf.write_text("name: Old Gate\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\n", encoding="utf-8")
            self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id="thin", package_mode=True, repo_root=repo)
            self.assertRaises(code_mower_upgrade.UpgradeError, code_mower_upgrade.run_upgrade, repo=repo, check=True, no_actionlint=True)
            std_wf.write_text("name: Unrelated Gate\non: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")
            self.assertEqual((code_mower_upgrade._resolve_profile(repo.resolve(), repo_cfg, None), code_mower_init.render_init_plan(repo_cfg, profile_id="thin", package_mode=True, repo_root=repo).data["profile"]["id"], agent_rules.installed_gate_workflow_filename(repo)), ("thin", "thin", "code-mower.yml"))
            wf_path.write_text("name: Custom CI\non: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")
            std_wf.write_text(upgraded_wf.replace('lane_profile: "thin"', 'lane_profile: "recommended"'), encoding="utf-8")
            self.assertEqual(code_mower_upgrade._resolve_profile(repo.resolve(), repo_cfg, None), "recommended")
            std_wf.unlink()
            self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id="thin", package_mode=True, repo_root=repo)
            wf_path.unlink()
            yaml_gate.write_text("name: Old Gate\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\n", encoding="utf-8")
            for prof in ("thin", "recommended"):
                self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id=prof, package_mode=True, repo_root=repo)
            yaml_gate.unlink()
            (repo / ".github/workflows/code-mower.yaml").write_text(upgraded_wf, encoding="utf-8")
            self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id="recommended", package_mode=True, repo_root=repo)


if __name__ == "__main__":
    unittest.main()
