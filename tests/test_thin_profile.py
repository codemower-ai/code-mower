from __future__ import annotations
import base64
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
from packaging.version import Version
from code_mower import __version__, agent_rules, cli as code_mower_cli, doctor_checks, init as code_mower_init, lane_status, upgrade as code_mower_upgrade
from code_mower.config import ConfigError, load_config, validate_config
from code_mower.package_rendering import _render_provider_catalog
_V = Version(__version__)
ROOT, VALID_SHA, EXPECTED_PIN, NEXT_PIN = Path(__file__).resolve().parents[1], "0123456789abcdef0123456789abcdef01234567", f"v{__version__}", f"v{_V.major}.{_V.minor}.{_V.micro + 1}"
class ThinProfileTests(unittest.TestCase):
    def _run_cli(self, cwd: Path, argv: list[str]) -> tuple[int, str, str]:
        prev_cwd, out_buf, err_buf = Path.cwd(), io.StringIO(), io.StringIO()
        try:
            os.chdir(cwd)
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                return code_mower_cli.main(argv), out_buf.getvalue(), err_buf.getvalue()
        finally:
            os.chdir(prev_cwd)
    def test_init_profile_thin_creates_only_three_files_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace, out_dir = Path(tmp) / "fresh-repo", Path(tmp) / "fresh-repo/.code-mower.generated"
            workspace.mkdir()
            rc_dry, out_dry, err_dry = self._run_cli(workspace, ["init", "--profile", "thin", "--json"])
            self.assertTrue(rc_dry == 0 and (plan := json.loads(out_dry)) and {e["path"] for e in plan["generated_files"]} == {"code-mower.yml", ".github/workflows/code-mower.yml", ".code-mower/AGENT_RULES.md"} and plan["required_secrets"] == [] and {"CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY"}.issubset(plan["optional_secrets"]) and "--profile thin" in plan["adoption_config"]["pilot_doctor_command"], msg=err_dry)
            rc_apply, out_apply, err_apply = self._run_cli(workspace, ["init", "--profile", "thin", "--apply", "--output-dir", str(out_dir), "--json"])
            self.assertTrue(rc_apply == 0 and json.loads(out_apply)["placeholder_files"] == [] and not (out_dir / "tools").exists() and (sorted(p.name for p in (out_dir / ".github/workflows").iterdir()), sorted(p.name for p in (out_dir / ".code-mower").iterdir())) == (["code-mower.yml"], ["AGENT_RULES.md"]), msg=err_apply)
            cfg_path, wf_path = out_dir / "code-mower.yml", out_dir / ".github/workflows/code-mower.yml"
            loaded, wf_text, detected = load_config(cfg_path), (t := wf_path.read_text(encoding="utf-8")), agent_rules.detect_thin_gate_caller(t)
            resolve_job, gate_job = (pw := yaml.safe_load(wf_text))["jobs"]["resolve"], pw["jobs"]["gate"]
            self.assertTrue(gate_job["needs"] == "resolve" and gate_job["concurrency"]["cancel-in-progress"] is False and gate_job["concurrency"]["group"].startswith("code-mower-thin-gate-") and "sync-pr-" in gate_job["concurrency"]["group"] and "needs.resolve.outputs.head_sha" in gate_job["concurrency"]["group"] and self._run_cli(out_dir, ["config", "validate", str(cfg_path)])[0] == 0 and validate_config(loaded) == [] and loaded["merge_authority_excludes_author"] and loaded["profiles"]["thin"]["lanes"] == ["codex", "claude_audit"] and "secrets: inherit" not in wf_text and "github.event_name != 'issue_comment' || github.event.issue.pull_request" in " ".join(resolve_job["if"].split()) and "CODE_MOWER_DECISION" not in resolve_job["if"] and detected is not None and not any(detected[k] for k in ("invalid_secrets", "invalid_permissions", "invalid_job_if", "invalid_workflow_run_workflows")))
            self.assertEqual(pw["permissions"].get("checks"), "read")
            self.assertEqual((gate_job["uses"], gate_job["with"]["runtime_ref"], gate_job["with"]["pr_number"], gate_job["with"]["head_sha"], gate_job["with"]["lane_profile"], gate_job["with"]["use_github_app_token"], gate_job["secrets"]["CODE_MOWER_APP_ID"], gate_job["secrets"]["CODE_MOWER_APP_PRIVATE_KEY"]), (f"{agent_rules.REUSABLE_GATE_WORKFLOW}@{EXPECTED_PIN}", EXPECTED_PIN, "${{ needs.resolve.outputs.pr_number || github.event.inputs.pr_number || '' }}", "${{ needs.resolve.outputs.head_sha || github.event.inputs.head_sha || '' }}", "thin", True, "${{ secrets.CODE_MOWER_APP_ID }}", "${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}"))
            if actionlint_bin := shutil.which("actionlint"):
                self.assertEqual(subprocess.run([actionlint_bin, str(wf_path)], capture_output=True, text=True, check=False).returncode, 0)
    def test_thin_profile_pin_override_app_optout_upgrade_and_guards(self) -> None:
        starter_cfg = load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        plan_sha = code_mower_init.render_init_plan(starter_cfg, profile_id="thin", package_mode=True, repo_root=None, reusable_gate_ref=VALID_SHA, use_github_app_token=False)
        self.assertTrue(plan_sha.data["required_secrets"] == [] and "CODE_MOWER_APP_ID" not in plan_sha.data["optional_secrets"])
        self.assertRaises(ConfigError, code_mower_init.render_init_plan, starter_cfg, profile_id="thin", package_mode=True, repo_root=None, builders=("codex",))
        g_plan, w_plan = code_mower_init.render_init_plan(starter_cfg, profile_id="thin", package_mode=True, repo_root=None, graphify=True), code_mower_init.render_init_plan(starter_cfg, profile_id="thin", package_mode=True, repo_root=None, participants=("codex",))
        self.assertTrue("graphify" in g_plan.data.get("optional_integrations", {}) and "Optional Graphify setup" in g_plan.text and len(g_plan.data["generated_files"]) == 3 and "Warnings:" in w_plan.text and "claude_audit" in w_plan.text)
        with tempfile.TemporaryDirectory() as tmp:
            out, repo, stage = Path(tmp) / "out", Path(tmp) / "thin-repo", Path(tmp) / "stage"
            code_mower_init.apply_init_plan(plan_sha, out, source_root=ROOT)
            wf_text = (out / ".github/workflows/code-mower.yml").read_text(encoding="utf-8")
            self.assertTrue(f"{agent_rules.REUSABLE_GATE_WORKFLOW}@{VALID_SHA}" in wf_text and "use_github_app_token: false" in wf_text and "CODE_MOWER_APP_ID:" not in wf_text)
            self.assertRaises(ConfigError, code_mower_init.render_init_plan, starter_cfg, profile_id="thin", package_mode=True, repo_root=None, reusable_gate_ref="main")
            repo.mkdir()
            self.assertEqual((self._run_cli(repo, ["init", "--profile", "thin", "--apply", "--output-dir", str(stage), "--skip-actionlint", "--json"])[0], [((repo / rel).parent.mkdir(parents=True, exist_ok=True), shutil.copy2(stage / rel, repo / rel)) for rel in ("code-mower.yml", ".github/workflows/code-mower.yml", ".code-mower/AGENT_RULES.md")] and 0), (0, 0))
            (repo / ".github/workflows/other.yml").write_text("name: Other\non: push\nenv:\n  CODE_MOWER_STANDALONE_REF: invalid-pin\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")
            self.assertEqual((code_mower_upgrade.run_upgrade(repo=repo, check=True, no_actionlint=True)[1], (repo / ".github/workflows/dispatch-lanes.yml").write_text("name: Legacy\non: workflow_dispatch\nenv:\n  CODE_MOWER_BUILDER_LANES_JSON: not-json\n", encoding="utf-8") > 0, code_mower_upgrade.run_upgrade(repo=repo, pin=NEXT_PIN, no_actionlint=True)[1], self.assertRaises(code_mower_upgrade.UpgradeError, code_mower_upgrade.run_upgrade, repo=repo, builders="codex", no_actionlint=True) or 0), (0, True, 0, 0))
            doc_rep = doctor_checks.run_doctor(config_path=repo / "code-mower.yml", provider_templates_path=ROOT / "src/code_mower/templates/providers.yml", profile="thin", adoption=True, probe_runtime=False, github=False)
            up_text = (repo / ".github/workflows/code-mower.yml").read_text(encoding="utf-8")
            self.assertTrue([c for c in doc_rep.checks if c.name == "provider.review_hygiene" and c.status == "pass"] and not [c for c in doc_rep.checks if c.status == "fail"] and f"{agent_rules.REUSABLE_GATE_WORKFLOW}@{NEXT_PIN}" in up_text and f'runtime_ref: "{NEXT_PIN}"' in up_text and not (repo / "tools").exists())
            self.assertEqual((doctor_checks.check_review_hygiene("codex", {"merge_authority": True, "review_hygiene": {"workflow": ".github/workflows/missing.yml", "token_env": "GITHUB_TOKEN"}}, repo_root=repo, profile_id="thin").status, doctor_checks.check_review_hygiene("codex", {"merge_authority": True}, repo_root=repo, profile_id=None, config=load_config(repo / "code-mower.yml")).status, doctor_checks.check_review_hygiene("codex", {"merge_authority": True}, repo_root=repo, profile_id=None, config={"profiles": {"thin": "bad"}}).status), ("pass", "pass", "fail"))
            narrow_doc_if = agent_rules.render_thin_gate_caller_workflow(reusable_ref=NEXT_PIN, use_github_app_token=True, policy_profile="team", lane_profile="thin").split("  gate:\n", 1)[1].split(f"    uses: {agent_rules.REUSABLE_GATE_WORKFLOW}@", 1)[0]
            for bad_wf in (up_text.replace(f'      runtime_ref: "{NEXT_PIN}"\n', ""), up_text.replace('lane_profile: "thin"', 'lane_profile: "recommended"'), up_text.replace('      head_sha: {description: "Pull request head SHA", required: false, type: string}\n', ""), up_text.replace("|| github.event.inputs.head_sha ", ""), up_text.replace(up_text.split("  resolve:\n", 1)[1].split("    runs-on:", 1)[0], narrow_doc_if), up_text.replace('run: "${{ steps.resolve.outputs.run }}"', 'run: "false"'), up_text.replace("      audit_bot_authors_json: ${{", "      audit_bot_authors_json: {bad: 1}\n      # ")):
                (repo / ".github/workflows/code-mower.yml").write_text(bad_wf, encoding="utf-8")
                self.assertEqual(doctor_checks.check_review_hygiene("codex", {"merge_authority": True}, repo_root=repo, profile_id="thin").status, "fail")
    def test_thin_preserves_existing_config_custom_bindings_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, stage, stage2, cfg = Path(tmp) / "existing", Path(tmp) / "stage", Path(tmp) / "stage2", load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
            repo.mkdir()
            (repo / "code-mower.yml").write_text(_render_provider_catalog({**cfg, "audit": {**cfg["audit"], "budget_usd": "4.50"}, "owner_surface": {**cfg["owner_surface"], "owner_login": "octocat", "status_issue": "42", "lane_runner_builders": ["codex"]}, "decisions": {"authorities": ["octocat"]}, "profiles": {k: v for k, v in cfg["profiles"].items() if k != "thin"}}), encoding="utf-8")
            with mock.patch("code_mower.participants.pick_participants", side_effect=lambda init_p: tuple(init_p)) as picker_mock:
                self.assertEqual(self._run_cli(repo, ["init", "code-mower.yml", "--profile", "thin", "--interactive", "--json"])[0], 0)
                self.assertTrue(set(picker_mock.call_args.args[0]) >= {"codex", "claude"})
            self.assertEqual((self._run_cli(repo, ["init", "code-mower.yml", "--profile", "thin", "--apply", "--output-dir", str(stage), "--skip-actionlint", "--json"])[0], validate_config(preserved := load_config(stage / "code-mower.yml"))), (0, []))
            self.assertTrue({"thin", "recommended", "deep_review"}.issubset(preserved["profiles"]) and "greptile" in preserved["lanes"] and (preserved["audit"]["budget_usd"], preserved["owner_surface"]["owner_login"], preserved["owner_surface"]["status_issue"], preserved["decisions"]["authorities"]) == ("4.50", "octocat", "42", ["octocat"]))
            [((repo / rel).parent.mkdir(parents=True, exist_ok=True), shutil.copy2(stage / rel, repo / rel)) for rel in ("code-mower.yml", ".code-mower/AGENT_RULES.md")]
            wf_path = repo / ".github/workflows/code-mower.yml"
            narrow_if, base_wf = agent_rules.render_thin_gate_caller_workflow(reusable_ref=EXPECTED_PIN, use_github_app_token=True, policy_profile="team", lane_profile="thin", decision_authorities=("octocat", "alice")).split("  gate:\n", 1)[1].split(f"    uses: {agent_rules.REUSABLE_GATE_WORKFLOW}@", 1)[0], (stage / ".github/workflows/code-mower.yml").read_text(encoding="utf-8")
            wf_path.parent.mkdir(parents=True)
            wf_path.write_text(base_wf.replace("    if: >-\n      ", "    if: ${{ ").replace("issue.pull_request)\n", "issue.pull_request) }}\n"), encoding="utf-8")
            self.assertEqual(code_mower_init.render_init_plan(load_config(repo / "code-mower.yml"), profile_id="thin", package_mode=True, repo_root=repo).data["profile"]["id"], "thin")
            wf_path.write_text(base_wf.replace(base_wf.split("  resolve:\n", 1)[1].split("    runs-on:", 1)[0], narrow_if), encoding="utf-8")
            self.assertRaises(ConfigError, code_mower_init.render_init_plan, load_config(repo / "code-mower.yml"), profile_id="thin", package_mode=True, repo_root=repo)
            self.assertRaises(code_mower_upgrade.UpgradeError, code_mower_upgrade.run_upgrade, repo=repo, pin=EXPECTED_PIN, no_actionlint=True)
            wf_path.write_text(base_wf.replace("secrets.CODE_MOWER_APP_ID", "secrets.CUSTOM_APP_ID").replace("secrets.CODE_MOWER_APP_PRIVATE_KEY", "secrets.CUSTOM_APP_KEY").replace("secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN", "secrets.CUSTOM_AM_TOKEN").replace("      audit_bot_authors_json:", '      claude_audit_bot_authors: "custom-claude[bot]"\n      audit_bot_authors_json:'), encoding="utf-8")
            self.assertEqual((self._run_cli(repo, ["init", "code-mower.yml", "--profile", "thin", "--apply", "--output-dir", str(stage2), "--skip-actionlint", "--json"])[0], shutil.copy2(stage2 / ".github/workflows/code-mower.yml", wf_path) and code_mower_upgrade.run_upgrade(repo=repo, pin=EXPECTED_PIN, no_actionlint=True)[1]), (0, 0))
            opt_sec, reinit_wf, upgraded_wf = json.loads((stage2 / "code-mower-init-plan.json").read_text(encoding="utf-8"))["optional_secrets"], (stage2 / ".github/workflows/code-mower.yml").read_text(encoding="utf-8"), wf_path.read_text(encoding="utf-8")
            self.assertTrue({"CUSTOM_APP_ID", "CUSTOM_APP_KEY", "CUSTOM_AM_TOKEN"}.issubset(opt_sec) and "CODE_MOWER_APP_ID" not in opt_sec and "CODE_MOWER_GATE_AUTOMERGE_TOKEN" not in opt_sec and all(t in reinit_wf and t in upgraded_wf for t in ("secrets.CUSTOM_APP_ID", "secrets.CUSTOM_APP_KEY", "secrets.CUSTOM_AM_TOKEN", 'claude_audit_bot_authors: "custom-claude[bot]"')) and f"{agent_rules.REUSABLE_GATE_WORKFLOW}@{EXPECTED_PIN}" in upgraded_wf)
            [subprocess.run(c, cwd=repo, check=True) for c in (["git", "init", "-q"], ["git", "remote", "add", "origin", "https://github.com/owner/repo.git"])]
            self.assertIn("gh workflow run code-mower-gate.yml ", lane_status._gate_rerun_command("owner/repo", 7, VALID_SHA))
            pr_stub, sub, prev_cwd = [{"number": 7, "title": "t", "url": "u", "headRefName": "b", "headRefOid": VALID_SHA, "author": {"login": "dev"}, "isDraft": False, "mergeStateStatus": "CLEAN", "updatedAt": "2026-01-01T00:00:00Z", "labels": [], "statusCheckRollup": []}], repo / "sub" / "dir", Path.cwd()
            sub.mkdir(parents=True)
            try:
                os.chdir(sub)
                std_ok, std_no_sha, fake_ci, thin_extra, page50 = "name: Code Mower gate\non:\n  workflow_dispatch:\n    inputs:\n      pr_number:\n        required: true\n      head_sha:\n        required: false\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\n", "name: Code Mower gate\non:\n  workflow_dispatch:\n    inputs:\n      pr_number:\n        required: true\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\n", "name: Code Mower CI\non: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", upgraded_wf + "  notify:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", [{"path": f".github/workflows/ci-{i}.yml", "name": f"CI {i}", "state": "active"} for i in range(50)]
                for target_repo, remote_wfs, direct_wfs, contents, expected_wf in (("owner/repo", None, {}, {}, "code-mower.yml"), ("owner/repo", [], {}, {}, ""), ("owner/repo", [{"path": ".github/workflows/code-mower.yml", "name": "Code Mower", "state": "active"}], {}, None, "code-mower.yml"), ("owner/other", [{"path": ".github/workflows/code-mower.yml", "name": "Code Mower", "state": "active"}], {}, None, ""), ("owner/repo", [{"path": ".github/workflows/code-mower.yml", "name": "Code Mower", "state": "active"}, {"path": ".github/workflows/code-mower-gate.yml", "name": "Code Mower gate", "state": "active"}], {}, {".github/workflows/code-mower.yml": fake_ci}, ""), ("owner/repo", [{"path": ".github/workflows/code-mower.yml", "name": "Code Mower", "state": "disabled_manually"}], {}, {".github/workflows/code-mower.yml": upgraded_wf}, ""), ("owner/repo", [{"path": ".github/workflows/code-mower.yml", "name": "Code Mower", "state": "disabled_manually"}], {}, None, ""), ("owner/repo", [{"path": ".github/workflows/code-mower-gate.yml", "name": "Code Mower gate", "state": "active"}], {}, {".github/workflows/code-mower-gate.yml": std_no_sha}, ""), ("owner/repo", [{"path": ".github/workflows/code-mower-gate.yml", "name": "Code Mower gate", "state": "active"}], {}, {".github/workflows/code-mower-gate.yml": std_ok}, "code-mower-gate.yml"), ("owner/remote-thin", [{"path": ".github/workflows/code-mower-gate.yml", "name": "Code Mower gate", "state": "active"}, {"path": ".github/workflows/code-mower.yml", "name": "Code Mower", "state": "active"}], {}, {".github/workflows/code-mower-gate.yml": std_no_sha, ".github/workflows/code-mower.yml": thin_extra}, "code-mower.yml"), ("owner/many-wfs", page50, {"code-mower.yml": {"path": ".github/workflows/code-mower.yml", "state": "active"}}, {".github/workflows/code-mower.yml": thin_extra}, "code-mower.yml"), ("owner/repo", page50, {"_paged": [{"workflows": page50}]}, {}, ""), ("owner/other", [{"path": ".github/workflows/code-mower.yml", "name": "Code Mower", "state": "active"}], {}, {".github/workflows/code-mower.yml": fake_ci}, ""), ("owner/other", None, {}, {}, "code-mower-gate.yml")):
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        self.assertEqual(lane_status.main(["status", "--repo", target_repo, "--json"], gh_json_runner=lambda a, w=remote_wfs, d=direct_wfs, c=contents: pr_stub if a[:2] == ["pr", "list"] else (((_ for _ in ()).throw(lane_status.LaneStatusUnavailable("500")) if w is None else w) if a[:2] == ["workflow", "list"] else (d["_paged"] if a[:1] == ["api"] and "actions/workflows?per_page=100" in a[-1] and "_paged" in d else (d[a[1].rsplit("/", 1)[1]] if a[:1] == ["api"] and "/actions/workflows/" in a[1] and a[1].rsplit("/", 1)[1] in d else ((_ for _ in ()).throw(lane_status.LaneStatusUnavailable("403")) if a[:1] == ["api"] and "/contents/" in a[1] and c is None else ({"encoding": "base64", "content": base64.b64encode(c[a[1].split("/contents/", 1)[1]].encode()).decode()} if a[:1] == ["api"] and "/contents/" in a[1] and a[1].split("/contents/", 1)[1] in c else []))))), command_runner=lambda c: subprocess.CompletedProcess(c, 1, "", "")), 0)
                    cmd = json.loads(buf.getvalue())["remote"]["pull_requests"][0]["gate_rerun_command"]
                    self.assertTrue(cmd == "" if expected_wf == "" else f"gh workflow run {expected_wf} " in cmd)
            finally:
                os.chdir(prev_cwd)
            repo_cfg, std_wf, yaml_gate = load_config(repo / "code-mower.yml"), repo / ".github/workflows/code-mower-gate.yml", repo / ".github/workflows/code-mower-gate.yaml"
            for pth, txt, prof in ((None, None, "recommended"), (wf_path, upgraded_wf.replace("cancel-in-progress: false", "cancel-in-progress: true"), "thin"), (wf_path, upgraded_wf.replace('policy_profile: "team"', 'policy_profile: "regulated"'), "thin"), (wf_path, upgraded_wf, None), (std_wf, "name: Old Gate\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\n", "thin")):
                pth and pth.write_text(txt, encoding="utf-8")
                prof and self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id=prof, package_mode=True, repo_root=repo)
            self.assertTrue((self.assertRaises(code_mower_upgrade.UpgradeError, code_mower_upgrade.run_upgrade, repo=repo, check=True, no_actionlint=True) or True) and std_wf.unlink() is None and os.symlink(repo / "code-mower.yml", std_wf) is None and code_mower_upgrade._resolve_profile(repo.resolve(), repo_cfg, None) == "thin" and std_wf.unlink() is None and std_wf.write_text(fake_ci, encoding="utf-8") > 0)
            self.assertEqual((code_mower_upgrade._resolve_profile(repo.resolve(), repo_cfg, None), code_mower_init.render_init_plan(repo_cfg, profile_id="thin", package_mode=True, repo_root=repo).data["profile"]["id"], agent_rules.installed_gate_workflow_filename(repo), wf_path.write_text(fake_ci, encoding="utf-8") > 0, std_wf.write_text(upgraded_wf.replace('lane_profile: "thin"', 'lane_profile: "recommended"'), encoding="utf-8") > 0), ("thin", "thin", "code-mower.yml", True, True))
            self.assertEqual((code_mower_upgrade._resolve_profile(repo.resolve(), repo_cfg, None), std_wf.unlink()), ("recommended", None))
            self.assertTrue((self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id="thin", package_mode=True, repo_root=repo) or True) and wf_path.unlink() is None and yaml_gate.write_text(fake_ci, encoding="utf-8") > 0 and code_mower_init.render_init_plan(repo_cfg, profile_id="recommended", package_mode=True, repo_root=repo).data["profile"]["id"] == "recommended" and yaml_gate.write_text("name: Old Gate\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\n", encoding="utf-8") > 0)
            self.assertTrue(all(self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id=p, package_mode=True, repo_root=repo) or True for p in ("thin", "recommended")) and yaml_gate.unlink() is None and (repo / ".github/workflows/code-mower.yaml").write_text(upgraded_wf, encoding="utf-8") > 0 and (self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id="recommended", package_mode=True, repo_root=repo) or True) and (repo / ".github/workflows/code-mower.yaml").unlink() is None and wf_path.write_text("name: Standalone Gate\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\n", encoding="utf-8") > 0 and (self.assertRaises(ConfigError, code_mower_init.render_init_plan, repo_cfg, profile_id="recommended", package_mode=True, repo_root=repo) or True))

    def test_doctor_flags_competing_standalone_and_thin_gate_workflows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, stage = Path(tmp) / "dual-gate", Path(tmp) / "stage"
            repo.mkdir()
            self.assertEqual(self._run_cli(repo, ["init", "--profile", "thin", "--apply", "--output-dir", str(stage), "--skip-actionlint", "--json"])[0], 0)
            for rel in ("code-mower.yml", ".github/workflows/code-mower.yml", ".code-mower/AGENT_RULES.md"):
                (repo / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(stage / rel, repo / rel)
            cfg = load_config(repo / "code-mower.yml")
            std_wf = repo / ".github/workflows/code-mower-gate.yml"
            std_wf.write_text("# comment mentioning code-mower/gate\nname: Code Mower CI\non: push\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\njobs:\n  disabled_pub:\n    if: false\n    runs-on: ubuntu-latest\n    steps:\n      - run: gh api -X POST repos/o/r/statuses/abc -f state=success -f context=code-mower/gate\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - if: ${{ false }}\n        run: gh api -X POST repos/o/r/statuses/abc -f state=success -f context=code-mower/gate\n      - run: |\n          # gh api -X POST repos/o/r/statuses/abc -f state=success -f context=code-mower/gate\n          gh api repos/o/r/commits/abc/statuses/check --jq 'select(.context == \"code-mower/gate\")'\n          gh api -X POST repos/o/r/statuses/abc -f state=success -f context=code-mower/gate-preview\n", encoding="utf-8")
            self.assertEqual(doctor_checks.check_review_hygiene("codex", {"merge_authority": True}, repo_root=repo, profile_id="thin").status, "pass")
            std_wf.write_bytes(b"\xff\xfe\x00invalid-utf8")
            self.assertEqual(doctor_checks.check_review_hygiene("codex", {"merge_authority": True}, repo_root=repo, profile_id="recommended").status, "fail")
            unreadable_chk = doctor_checks.check_review_hygiene("codex", {"merge_authority": True}, repo_root=repo, profile_id="thin")
            self.assertEqual((unreadable_chk.status, unreadable_chk.detail["unreadable_gate_workflows"]), ("warn", [".github/workflows/code-mower-gate.yml"]))
            std_wf.write_text("name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: gh api repos/o/r/statuses/abc -f state=success -f context=\"${CODE_MOWER_GATE_CONTEXT}\"\n", encoding="utf-8")
            for pid in ("thin", "recommended", None):
                chk = doctor_checks.check_review_hygiene("codex", {"merge_authority": True, "review_hygiene": {"workflow": ".github/workflows/code-mower-gate.yml", "token_env": "GITHUB_TOKEN"}}, repo_root=repo, profile_id=pid, config=cfg)
                self.assertEqual(chk.status, "fail")
                self.assertEqual(chk.detail["competing_gate_workflows"], [".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower.yml"])
            self.assertEqual(doctor_checks.check_review_hygiene("info", {"merge_authority": False}, repo_root=repo, profile_id="thin").status, "skip")

    def test_thin_upgrade_v110_to_v111_adds_default_checks_secret_and_guards_custom(self) -> None:
        cfg = load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "v110-thin"
            plan_v110 = code_mower_init.render_init_plan(cfg, profile_id="thin", package_mode=True, repo_root=None, reusable_gate_ref="v1.10.0")
            code_mower_init.apply_init_plan(plan_v110, repo, source_root=ROOT)
            (repo / ".github/workflows/ci.yml").write_text("name: Repo CI\non:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")
            wf_path = repo / ".github/workflows/code-mower.yml"
            wf_path.write_text(wf_path.read_text(encoding="utf-8").replace("secrets.CODE_MOWER_APP_ID", "secrets.CUSTOM_APP_ID"), encoding="utf-8")
            self.assertNotIn("CODE_MOWER_GATE_CHECKS_TOKEN", wf_path.read_text(encoding="utf-8"))
            self.assertNotIn("Repo CI", wf_path.read_text(encoding="utf-8"))
            _, rc = code_mower_upgrade.run_upgrade(repo=repo, pin="v1.11.0", no_actionlint=True)
            upgraded = wf_path.read_text(encoding="utf-8")
            self.assertEqual(rc, 0)
            self.assertIn(f"{agent_rules.REUSABLE_GATE_WORKFLOW}@v1.11.0", upgraded)
            self.assertIn("CODE_MOWER_APP_ID: ${{ secrets.CUSTOM_APP_ID }}", upgraded)
            self.assertIn("CODE_MOWER_GATE_CHECKS_TOKEN: ${{ secrets.CODE_MOWER_GATE_CHECKS_TOKEN }}", upgraded)
            parsed_on = yaml.safe_load(upgraded).get("on") or yaml.safe_load(upgraded).get(True)
            self.assertEqual(parsed_on["workflow_run"]["workflows"], ["Code Mower Local CLI Audits", "Repo CI"])
            # Unrelated on: trigger customization still fails closed.
            wf_path.write_text(upgraded.replace("  workflow_dispatch:\n", "  push:\n    branches: [main]\n  workflow_dispatch:\n"), encoding="utf-8")
            self.assertRaises(code_mower_upgrade.UpgradeError, code_mower_upgrade.run_upgrade, repo=repo, pin="v1.11.0", no_actionlint=True)
            # Custom checks secret is never silently dropped on downgrade to pre-v1.11.0 pin.
            wf_path.write_text(upgraded.replace("secrets.CODE_MOWER_GATE_CHECKS_TOKEN", "secrets.CUSTOM_CHECKS"), encoding="utf-8")
            self.assertRaises(code_mower_upgrade.UpgradeError, code_mower_upgrade.run_upgrade, repo=repo, pin="v1.10.0", no_actionlint=True)

    def test_thin_checks_read_baseline_upgrade_and_trigger_reconciliation(self) -> None:
        cfg = load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        with tempfile.TemporaryDirectory() as tmp:
            repo, stage = Path(tmp) / "thin-reconcile", Path(tmp) / "stage"
            repo.mkdir()
            (repo / ".github/workflows").mkdir(parents=True)
            (repo / ".github/workflows/ci.yml").write_text("name: Repo CI\non:\n  pull_request:\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")
            plan = code_mower_init.render_init_plan(cfg, profile_id="thin", package_mode=True, repo_root=repo)
            code_mower_init.apply_init_plan(plan, repo, source_root=ROOT)
            wf_path = repo / ".github/workflows/code-mower.yml"
            head_wf = wf_path.read_text(encoding="utf-8")
            self.assertIn("checks: read", head_wf)
            self.assertIn('"Repo CI"', head_wf)
            # v1.11.2 thin caller (without checks: read) reconstructs cleanly and upgrades with zero preserved overrides.
            thin_priors = dict(
                code_mower_upgrade._reconstruct_prior_workflow_templates(
                    "code-mower-thin.yml.j2",
                    (ROOT / "src/code_mower/templates/workflows/code-mower-thin.yml.j2").read_text("utf-8"),
                    code_mower_upgrade._load_workflow_baselines(ROOT, Path(code_mower_upgrade.__file__).resolve().parent),
                )
            )
            self.assertIn("v1.11.2", thin_priors)
            self.assertNotIn("checks: read", thin_priors["v1.11.2"])
            repo_no_app = Path(tmp) / "thin-no-app"
            repo_no_app.mkdir()
            (repo_no_app / ".github/workflows").mkdir(parents=True)
            (repo_no_app / ".github/workflows/ci.yml").write_text("name: Repo CI\non:\n  pull_request:\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n", encoding="utf-8")
            plan_na = code_mower_init.render_init_plan(cfg, profile_id="thin", package_mode=True, repo_root=repo_no_app, use_github_app_token=False)
            code_mower_init.apply_init_plan(plan_na, repo_no_app, source_root=ROOT)
            wf_na = repo_no_app / ".github/workflows/code-mower.yml"
            head_na = wf_na.read_text(encoding="utf-8")
            wf_na.write_text(head_na.replace("reopened, edited, synchronize", "reopened, synchronize").replace("actions: read, checks: read, ", "actions: read, "), encoding="utf-8")
            res, rc = code_mower_upgrade.run_upgrade(repo=repo_no_app, profile="thin", no_actionlint=True)
            self.assertEqual((rc, res.get("preserved_overrides")), (0, []))
            self.assertEqual(wf_na.read_text(encoding="utf-8"), head_na)
            # #1268: disabling p2_round_limit drops obsolete generated Repo CI trigger on re-init,
            # while custom triggers are preserved.
            disabled_cfg = {**cfg, "audit": {**cfg["audit"], "p2_round_limit": None}}
            plan_off = code_mower_init.render_init_plan(disabled_cfg, profile_id="thin", package_mode=True, repo_root=repo)
            code_mower_init.apply_init_plan(plan_off, stage, source_root=ROOT)
            off_on = yaml.safe_load((stage / ".github/workflows/code-mower.yml").read_text("utf-8"))
            self.assertEqual((off_on.get("on") or off_on[True])["workflow_run"]["workflows"], ["Code Mower Local CLI Audits"])
            wf_path.write_text(head_wf.replace('"Repo CI"]', '"Repo CI", "Custom Gate Trigger"]'), encoding="utf-8")
            plan_custom = code_mower_init.render_init_plan(disabled_cfg, profile_id="thin", package_mode=True, repo_root=repo)
            code_mower_init.apply_init_plan(plan_custom, stage, source_root=ROOT)
            cust_on = yaml.safe_load((stage / ".github/workflows/code-mower.yml").read_text("utf-8"))
            self.assertEqual((cust_on.get("on") or cust_on[True])["workflow_run"]["workflows"], ["Code Mower Local CLI Audits", "Repo CI", "Custom Gate Trigger"])
