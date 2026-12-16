import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import __version__, agent_rules, cli, config, init, package, policy_spec, pr_ops


class OnboardingCliTests(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.outside = parent / "outside.yml"
        self.outside.write_text("untouched")
        (parent / "repo").mkdir()
        self.enterContext(chdir(parent / "repo"))
        self.policy = Path(policy_spec.POLICY_SPEC_PATH)
        self.workflows = Path(".github/workflows")

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main([*args, "--json"]), code, err.getvalue() or out.getvalue())
        return err.getvalue() if code and args[0] == "init" else json.loads(out.getvalue())

    def upgrade(self, *args, code=0):
        return self.invoke("upgrade", "--to-zero-workflow", *args, code=code)

    def seed_standard(self, *names, cfg=None):
        plan = init.render_init_plan(
            cfg or config.load_config(package.packaged_starter_config_path()),
            profile_id="recommended", config_path="code-mower.yml", repo_root=Path.cwd(),
            source_kind="explicit_repository_config",
        )
        stage = self.outside.parent / "stage"
        init.apply_init_plan(plan, stage, source_root=Path(init.__file__).resolve().parents[2])
        self.workflows.mkdir(parents=True, exist_ok=True)
        paths = [self.workflows / name for name in names]
        for path in paths:
            (stage / path).replace(path)
        return paths

    def test_v2_policy_only(self):
        result = self.invoke("init", "--v2", "--preset", "team", "--apply")
        self.assertEqual(result["written_files"], [str(self.policy)])
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "team")
        self.assertLessEqual(len(self.policy.read_text().splitlines()), 18)
        self.assertEqual([p for p in Path().rglob("*") if p.is_file()], [self.policy])
        self.policy.write_text("custom policy")
        self.assertIn("refusing to overwrite", self.invoke("init", "--v2", "--apply", code=1))
        self.invoke("init", "--v2", "--apply", "--output-dir", ".code-mower.generated")
        self.assertTrue((Path(".code-mower.generated") / self.policy).is_file())
        self.assertEqual(self.policy.read_text(), "custom policy")

    def test_preview_without_config(self):
        result = self.invoke("init", "--v2", "--dry-run")
        self.assertEqual((result["preset"], result["workflow_mode"]), ("team", "zero_workflow"))
        for key in ("workflows_to_write", "workflows_to_prune", "written_files"):
            self.assertEqual(result[key], [])
        self.assertTrue(result["next_steps"])
        self.assertEqual(self.invoke("init", "--zero-workflow"), result)
        self.assertEqual(list(Path().iterdir()), [])

    def test_refuses_symlinks_and_incompatible_flags(self):
        self.policy.parent.mkdir()
        self.policy.symlink_to(self.outside)
        Path("link").symlink_to(self.outside.parent, target_is_directory=True)
        for extra, message in (([], "symlink"), (["--dry-run"], "choose either"),
                               (["--profile", "recommended"], "incompatible"), (["--output-dir", "link/sub"], "symlink")):
            self.assertIn(message, self.invoke("init", "--v2", "--apply", *extra, code=1))
        self.assertTrue(self.policy.is_symlink())
        self.assertEqual(self.outside.read_text(), "untouched")

    def test_preset_alone_writes_thin_caller(self):
        result = self.invoke("init", "--preset", "solo", "--apply")
        self.assertEqual(result["workflow_mode"], "thin")
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "solo")
        caller = self.workflows / "code-mower.yml"
        original = caller.read_text()
        self.policy.unlink()
        self.assertIn(str(caller), self.invoke("init", "--preset", "team", "--apply", code=1))
        self.assertFalse(self.policy.exists())
        self.assertEqual(caller.read_text(), original)

    def test_init_rolls_back_new_files_and_directories(self):
        output = Path("existing/new/nested")
        Path("existing").mkdir()
        # Fail UTF-8 encoding after both the policy and the caller have been created.
        with mock.patch.object(agent_rules, "render_thin_gate_caller_workflow", return_value="\ud800"):
            error = self.invoke("init", "--preset", "team", "--apply", "--output-dir", str(output), code=1)
        self.assertIn("encode", error)
        self.assertEqual(list(Path("existing").iterdir()), [])

    def test_init_exclusive_open_preserves_concurrent_file(self):
        real_open = os.open
        caller = Path(agent_rules.THIN_WORKFLOW_RELPATH)

        def race(dest, flags, mode=0o777, **kwargs):
            if dest == caller.absolute():
                self.assertEqual(mode, 0o644)
                if hasattr(os, "O_NOFOLLOW"):
                    self.assertTrue(flags & os.O_NOFOLLOW)
                caller.write_text("concurrent writer")
            return real_open(dest, flags, mode, **kwargs)

        with mock.patch.object(os, "open", side_effect=race):
            self.invoke("init", "--preset", "team", "--apply", code=1)
        self.assertEqual(caller.read_text(), "concurrent writer")
        self.assertFalse(self.policy.parent.exists())

    def test_upgrade_modes_and_retained_files(self):
        obsolete = self.seed_standard("code-mower-gate.yml", "weekly-status.yml", "local-audit-request.yml",
                                      "code-mower-gate-health.yml", "codex-audit-labeler.yml")
        self.invoke("init", "--preset", "team", "--apply")
        ops = self.workflows / "code-mower-pr-ops.yaml"
        ops.write_text(pr_ops.render_pr_ops_caller_workflow(reusable_ref=f"v{__version__}"))
        obsolete.extend([Path(agent_rules.THIN_WORKFLOW_RELPATH), ops])
        link = self.workflows / "WEEKLY-STATUS.YAML"
        link.symlink_to(self.outside)
        ci = self.workflows / "ci.yml"
        ci.write_text("name: custom\n")
        for flags, code in (([], 0), (["--dry-run"], 0), (["--check"], 1)):
            report = self.upgrade(*flags, code=code)
            self.assertEqual(report["mode"], "check" if code else "dry-run")
            self.assertEqual(report["files_removed"], sorted(map(str, obsolete)))
            self.assertTrue(all(p.exists() for p in obsolete))
        report = self.upgrade("--apply")
        self.assertCountEqual(report["files_retained"], [str(link), str(ci)])
        self.assertTrue(any(str(link) in warning for warning in report["warnings"]))
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.readlink(), self.outside)
        self.assertEqual(self.outside.read_text(), "untouched")
        self.assertEqual(ci.read_text(), "name: custom\n")
        self.assertFalse(any(p.exists() for p in obsolete))
        self.assertEqual(self.upgrade("--apply")["files_removed"], [])

    def test_upgrade_recognizes_repo_specific_workflows_after_lane_migration(self):
        legacy = Path("code-mower.yml")
        starter = package.packaged_starter_config_path().read_text()
        local = starter.replace("CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED", "CUSTOM_RUNNER_ENABLED")
        local = local.replace('weekly_cron: "0 14 * * 1"', 'weekly_cron: "0 17 * * 2"')
        paths = self.seed_standard("weekly-status.yml", "local-audit-request.yml", cfg=config.load_config_text(local))
        self.assertIn("CUSTOM_RUNNER_ENABLED", paths[1].read_text())
        legacy.write_text(local.replace("driver: local_cli", "driver: hosted_bridge", 2) + "\ngate:\n  publisher: cloud_app\n")
        report = self.upgrade("--apply", "--profile", "recommended")
        self.assertCountEqual(report["files_removed"], map(str, paths))
        self.assertFalse(any(p.exists() for p in paths))

    def test_upgrade_retains_custom_and_unreadable_workflows(self):
        gate, weekly = self.seed_standard("code-mower-gate.yml", "weekly-status.yml")
        self.invoke("init", "--zero-workflow", "--apply")
        original = gate.read_text()
        gate.write_text(original.replace("    steps:\n", "    steps:\n      - run: echo custom\n", 1))
        self.assertNotEqual(gate.read_text(), original)
        weekly.write_text("name: My report\non: workflow_dispatch\njobs: {report: {runs-on: ubuntu-latest, steps: [{run: date}]}}\n")
        ops = self.workflows / "code-mower-pr-ops.yml"
        ops.write_text(pr_ops.render_pr_ops_caller_workflow(reusable_ref=f"v{__version__}") +
                       "  custom:\n    runs-on: ubuntu-latest\n    steps: [{run: date}]\n")
        binary = self.workflows / "hosted-bridge.yml"
        binary.write_bytes(b"\xff")
        before = {p: p.read_bytes() for p in (gate, weekly, ops, binary)}
        report = self.upgrade("--apply")
        self.assertEqual(report["files_removed"], [])
        self.assertCountEqual(report["files_retained"], map(str, before))
        reasons = {entry["path"]: entry["reason"] for entry in report["files"]}
        for path, raw in before.items():
            self.assertEqual(path.read_bytes(), raw)
            self.assertTrue(any(str(path) in warning for warning in report["warnings"]))
            if path != binary:
                self.assertEqual(reasons[str(path)], "customized or non-Code-Mower workflow; retained for manual review")

    def test_cloud_readiness(self):
        self.workflows.mkdir(parents=True)
        gate = self.workflows / "code-mower-gate.yaml"
        gate.touch()
        self.assertIn("missing", self.upgrade("--apply", code=2)["error"])
        self.policy.parent.mkdir()
        self.policy.write_text(policy_spec.render_policy_yml(gate_publisher="github_actions"))
        self.assertIn("github_actions", self.upgrade("--apply", code=2)["error"])
        legacy = Path("code-mower.yml")
        starter = package.packaged_starter_config_path().read_text()
        hosted = starter.replace("driver: local_cli", "driver: hosted_bridge", 2)
        cloud = "\ngate:\n  publisher: cloud_app\n"
        legacy.write_text(hosted + cloud)
        gate.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref=f"v{__version__}"))
        self.assertIn("github_actions", self.upgrade("--apply", "--config", str(legacy), code=2)["error"])
        self.assertTrue(gate.exists())
        self.policy.unlink()
        for text, reason in ((hosted, "gate.publisher"), (starter + cloud, "local_cli")):
            legacy.write_text(text)
            self.assertIn(reason, self.upgrade("--apply", code=2)["error"])
        legacy.write_text(hosted + cloud)
        self.assertIn("unknown profile", self.upgrade("--profile", "missing", code=2)["error"])
        self.assertIn("local_cli", self.upgrade("--profile", "cli_research", code=2)["error"])
        gate.write_text("env:\n  CODE_MOWER_PROFILE: missing\n")
        self.assertIn("unknown profile", self.upgrade("--apply", code=2)["error"])
        for setting in ("CODE_MOWER_PROFILE: cli_research", """CODE_MOWER_GATE_LANES_JSON: '[{"id":"muse_cli"}]'"""):
            gate.write_text(f"env:\n  {setting}\n")
            self.assertIn("local_cli", self.upgrade("--apply", code=2)["error"])
            self.assertTrue(gate.exists())
        gate.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref=f"v{__version__}"))
        self.assertEqual(self.upgrade("--apply")["files_removed"], [str(gate)])
        self.assertFalse(gate.exists())
