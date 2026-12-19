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

    def test_preset_defaults_to_zero_workflow_and_thin_opt_in_writes_caller(self):
        result = self.invoke("init", "--preset", "solo", "--apply")
        self.assertEqual(result["workflow_mode"], "zero_workflow")
        self.assertEqual(result["written_files"], [str(self.policy)])
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "solo")
        caller = self.workflows / "code-mower.yml"
        self.assertFalse(caller.exists())
        self.policy.unlink()
        thin = self.invoke("init", "--preset", "solo", "--thin", "--apply")
        self.assertEqual(thin["workflow_mode"], "thin")
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "solo")
        original = caller.read_text()
        self.policy.unlink()
        self.assertIn(str(caller), self.invoke("init", "--preset", "team", "--thin", "--apply", code=1))
        self.assertFalse(self.policy.exists())
        self.assertEqual(caller.read_text(), original)
        self.assertIn("incompatible", self.invoke("init", "--thin", "--zero-workflow", code=1))

    def test_init_rolls_back_new_files_and_directories(self):
        output = Path("existing/new/nested")
        Path("existing").mkdir()
        # Fail UTF-8 encoding after both the policy and the caller have been created.
        with mock.patch.object(agent_rules, "render_thin_gate_caller_workflow", return_value="\ud800"):
            error = self.invoke("init", "--preset", "team", "--thin", "--apply", "--output-dir", str(output), code=1)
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
            self.invoke("init", "--preset", "team", "--thin", "--apply", code=1)
        self.assertEqual(caller.read_text(), "concurrent writer")
        self.assertFalse(self.policy.parent.exists())

    def test_upgrade_modes_and_retained_files(self):
        obsolete = self.seed_standard("code-mower-gate.yml", "weekly-status.yml", "local-audit-request.yml",
                                      "code-mower-gate-health.yml", "codex-audit-labeler.yml")
        self.invoke("init", "--preset", "team", "--thin", "--apply")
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
            self.assertFalse(report["keep_local_cli_audits"])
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

    def test_keep_local_cli_audits_flag_validation_and_cloud_gate_required(self):
        for argv in (
            ("upgrade", "--keep-local-cli-audits"),
            ("upgrade", "--to-thin-reusable", "--keep-local-cli-audits"),
            ("upgrade", "--pin-only", "--keep-local-cli-audits"),
        ):
            self.assertIn("--to-zero-workflow", self.invoke(*argv, code=2)["error"])
        starter = package.packaged_starter_config_path().read_text()
        Path("code-mower.yml").write_text(starter)
        self.assertIn("gate.publisher", self.upgrade("--keep-local-cli-audits", code=2)["error"])

    def test_upgrade_zero_workflow_keep_local_cli_audits(self):
        starter = package.packaged_starter_config_path().read_text()
        Path("code-mower.yml").write_text(starter + "\ngate:\n  publisher: cloud_app\n")
        obsolete = self.seed_standard(
            "code-mower-gate.yml", "code-mower-agent-pr-labeler.yml", "codex-clear-stale.yml",
            "claude-clear-stale.yml", "codex-audit-labeler.yml", "weekly-status.yml", "code-mower-gate-health.yml",
        )
        ops = self.workflows / "code-mower-pr-ops.yml"
        ops.write_text(pr_ops.render_pr_ops_caller_workflow(reusable_ref=f"v{__version__}"))
        obsolete.append(ops)
        kept_local = self.seed_standard("local-cli-audit.yml", "local-audit-request.yml", "local-audit-publication.yml")
        custom_notify = self.workflows / "needs-owner-notify.yml"
        custom_notify.write_text("name: Custom notify\non: workflow_dispatch\njobs: {n: {runs-on: ubuntu-latest, steps: [{run: date}]}}\n")
        ci = self.workflows / "ci.yml"
        ci.write_text("name: CI\n")

        # Without --keep-local-cli-audits, active local_cli lanes still fail closed.
        self.assertIn("local_cli", self.upgrade("--dry-run", code=2)["error"])

        # With --keep-local-cli-audits: dry-run previews, --check returns drift (1).
        for flags, code in (([], 0), (["--dry-run"], 0), (["--check"], 1)):
            report = self.upgrade("--keep-local-cli-audits", *flags, code=code)
            self.assertTrue(report["keep_local_cli_audits"])
            self.assertEqual(report["files_removed"], sorted(map(str, obsolete)))
            self.assertTrue(all(p.exists() for p in obsolete))
            self.assertTrue(all(p.exists() for p in kept_local))

        # Text output reflects keep-local-cli-audits mode.
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["upgrade", "--to-zero-workflow", "--keep-local-cli-audits", "--dry-run"]), 0, err.getvalue())
        self.assertIn("to-zero-workflow, keep-local-cli-audits", out.getvalue())

        # Apply removes obsolete control-plane workflows while retaining local_cli audits cleanly.
        # Legacy local-cli-audit.yml containing recompute_gate warns about dispatching deleted code-mower-gate.yml.
        report = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(report["files_removed"], sorted(map(str, obsolete)))
        self.assertFalse(any(p.exists() for p in obsolete))
        self.assertCountEqual(report["files_retained"], [*(map(str, kept_local)), str(custom_notify), str(ci)])
        reasons = {entry["path"]: entry["reason"] for entry in report["files"]}
        for path in kept_local:
            self.assertTrue(path.exists())
            self.assertEqual(reasons[str(path)], "retained self-hosted local_cli audit workflow (--keep-local-cli-audits)")
        self.assertTrue(any(str(kept_local[0]) in warning and "recompute_gate" in warning for warning in report["warnings"]))
        for path in kept_local[1:]:
            self.assertFalse(any(str(path) in warning for warning in report["warnings"]))
        self.assertTrue(custom_notify.exists())
        self.assertTrue(any(str(custom_notify) in warning for warning in report["warnings"]))
        self.assertTrue(ci.exists())
        self.assertFalse(any(str(ci) in warning for warning in report["warnings"]))

        # Once recompute_gate is removed from local-cli-audit.yml, all 3 local_cli workflows retain with zero warnings.
        kept_local[0].write_text(kept_local[0].read_text().split("\n  recompute_gate:\n", 1)[0] + "\n")
        after = self.upgrade("--keep-local-cli-audits", "--check", code=0)
        self.assertEqual(after["files_removed"], [])
        self.assertEqual(after["status"], "ok")
        for path in kept_local:
            self.assertFalse(any(str(path) in warning for warning in after["warnings"]))

    def test_keep_local_cli_audits_retains_pr_ops_when_local_audit_request_absent(self):
        starter = package.packaged_starter_config_path().read_text()
        Path("code-mower.yml").write_text(starter + "\ngate:\n  publisher: cloud_app\n")
        gate = self.workflows / "code-mower-gate.yml"
        ops = self.workflows / "code-mower-pr-ops.yml"
        local_audit, local_pub = self.seed_standard("local-cli-audit.yml", "local-audit-publication.yml")
        local_audit.write_text(local_audit.read_text().split("\n  recompute_gate:\n", 1)[0] + "\n")
        gate.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref=f"v{__version__}"))
        ops.write_text(pr_ops.render_pr_ops_caller_workflow(reusable_ref=f"v{__version__}"))
        # Symlinked local-audit-request.yml must not satisfy the regular-file dispatcher check.
        req_link = self.workflows / "local-audit-request.yml"
        req_link.symlink_to(self.outside)

        report = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(report["files_removed"], [str(gate)])
        self.assertFalse(gate.exists())
        self.assertTrue(ops.exists())
        self.assertTrue(local_audit.exists() and local_pub.exists())
        self.assertIn(str(ops), report["files_retained"])
        self.assertTrue(any(str(ops) in warning and "local-audit-request.yml is absent" in warning for warning in report["warnings"]))
        self.assertTrue(any(str(req_link) in warning and "symlink" in warning for warning in report["warnings"]))

        # Partial local-audit-request.yml (covers codex only, omits claude) must still retain code-mower-pr-ops.yml.
        req_link.unlink()
        (full_req,) = self.seed_standard("local-audit-request.yml")
        full_req_text = full_req.read_text()
        full_req.write_text(full_req_text.replace('\\"needs-claude-audit\\":\\"claude\\",', ""))
        partial = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(partial["files_removed"], [])
        self.assertTrue(ops.exists())
        self.assertTrue(any(str(ops) in warning and "does not cover all active local_cli lanes" in warning for warning in partial["warnings"]))

        # Misrouted lane or missing pull_request_target labeled event must retain PR ops.
        for bad_text in (
            full_req_text.replace('\\"needs-claude-audit\\":\\"claude\\"', '\\"needs-claude-audit\\":\\"codex\\"'),
            full_req_text.replace(", labeled]", "]"),
        ):
            full_req.write_text(bad_text)
            bad_res = self.upgrade("--keep-local-cli-audits", "--apply")
            self.assertEqual(bad_res["files_removed"], [])
            self.assertTrue(ops.exists())

        # Restoring full coverage allows code-mower-pr-ops.yml to be removed cleanly.
        full_req.write_text(full_req_text)
        complete = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(complete["files_removed"], [str(ops)])
        self.assertFalse(ops.exists())

    def test_keep_local_cli_audits_exact_gate_filename_warning(self):
        starter = package.packaged_starter_config_path().read_text()
        Path("code-mower.yml").write_text(starter + "\ngate:\n  publisher: cloud_app\n")
        gate_yml, local_audit = self.seed_standard("code-mower-gate.yml", "local-cli-audit.yml")
        custom_yaml = self.workflows / "code-mower-gate.yaml"
        custom_yaml.write_text("name: Custom Gate\non: workflow_dispatch\njobs: {g: {runs-on: ubuntu-latest, steps: [{run: date}]}}\n")

        # Deleting code-mower-gate.yml while retaining code-mower-gate.yaml must still warn for gh workflow run code-mower-gate.yml.
        report = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(report["files_removed"], [str(gate_yml)])
        self.assertTrue(custom_yaml.exists())
        self.assertTrue(any(str(local_audit) in w and "code-mower-gate.yml" in w for w in report["warnings"]))

        # Referencing the exact retained filename (code-mower-gate.yaml) must not warn falsely.
        local_audit.write_text(local_audit.read_text().replace("code-mower-gate.yml", "code-mower-gate.yaml"))
        after = self.upgrade("--keep-local-cli-audits", "--check", code=0)
        self.assertFalse(any(str(local_audit) in w and "recompute_gate" in w for w in after["warnings"]))

    def test_keep_local_cli_audits_yaml_variant_and_symlink_safety(self):
        starter = package.packaged_starter_config_path().read_text()
        Path("code-mower.yml").write_text(starter + "\ngate:\n  publisher: cloud_app\n")
        self.workflows.mkdir(parents=True)
        yaml_variant = self.workflows / "LOCAL-AUDIT-REQUEST.YAML"
        yaml_variant.write_text("name: local audit request\n")
        link = self.workflows / "local-audit-publication.yaml"
        link.symlink_to(self.outside)
        report = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(report["files_removed"], [])
        self.assertCountEqual(report["files_retained"], [str(yaml_variant), str(link)])
        reasons = {entry["path"]: entry["reason"] for entry in report["files"]}
        self.assertEqual(reasons[str(yaml_variant)], "retained self-hosted local_cli audit workflow (--keep-local-cli-audits)")
        self.assertFalse(any(str(yaml_variant) in warning for warning in report["warnings"]))
        self.assertEqual(reasons[str(link)], "symlink or non-regular workflow")
        self.assertTrue(any(str(link) in warning for warning in report["warnings"]))
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.outside.read_text(), "untouched")

    def test_bare_init_defaults_to_v2_policy_in_clean_repo(self):
        # Plain text preview does not write any files and leads with the <5 min cold-adopter flow.
        with mock.patch("sys.stdin.isatty", return_value=False), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["init"]), 0, err.getvalue())
        self.assertIn("Code Mower init (dry-run)  preset=team  workflow_mode=zero_workflow", out.getvalue())
        self.assertIn("code-mower replay --last 5", out.getvalue())
        self.assertIn("code-mower smoke", out.getvalue())
        self.assertEqual(list(Path().iterdir()), [])

        # Bare --json and --dry-run match --v2 / --zero-workflow identically.
        bare = self.invoke("init")
        self.assertEqual(bare["schema"], "code_mower.initV2.v1")
        self.assertEqual((bare["mode"], bare["preset"], bare["workflow_mode"]), ("dry-run", "team", "zero_workflow"))
        self.assertEqual(bare["written_files"], [])
        self.assertEqual(self.invoke("init", "--dry-run"), bare)
        self.assertEqual(self.invoke("init", "--v2"), bare)
        self.assertEqual(self.invoke("init", "--zero-workflow"), bare)
        self.assertEqual(list(Path().iterdir()), [])

        # Direct init.main([]) also defaults to v2 dry-run.
        with redirect_stdout(io.StringIO()) as direct_out, redirect_stderr(io.StringIO()) as direct_err:
            self.assertEqual(init.main(["--json"]), 0, direct_err.getvalue())
        self.assertEqual(json.loads(direct_out.getvalue()), bare)

        # Bare --apply writes only .code-mower/policy.yml.
        applied = self.invoke("init", "--apply")
        self.assertEqual((applied["mode"], applied["workflow_mode"]), ("apply", "zero_workflow"))
        self.assertEqual(applied["written_files"], [str(self.policy)])
        self.assertEqual([p for p in Path().rglob("*") if p.is_file()], [self.policy])
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "team")
        self.assertIn("Run code-mower smoke", applied["next_steps"])

        # Choosing both --dry-run and --apply fails closed.
        self.assertIn("choose either", self.invoke("init", "--dry-run", "--apply", code=1))

    def test_legacy_v1_flag_routes_to_legacy_scaffolding(self):
        dry = self.invoke("init", "--legacy-v1", "--dry-run")
        self.assertEqual(dry["mode"], "dry-run")
        self.assertEqual(dry["config_source"]["kind"], "packaged_starter")
        self.assertIn("code-mower.yml", {entry["path"] for entry in dry["generated_files"]})
        self.assertEqual(list(Path().iterdir()), [])
        # Bare --legacy-v1 defaults to dry-run preview without mutating the workspace.
        self.assertEqual(self.invoke("init", "--legacy-v1"), dry)
        self.assertEqual(list(Path().iterdir()), [])

        # --legacy-v1 --apply stages legacy v1 tree under --output-dir without touching repo root.
        staged = Path(".code-mower.legacy-out")
        applied = self.invoke(
            "init", "--legacy-v1", "--apply", "--output-dir", str(staged),
            "--skip-actionlint", "--skip-github-labels",
        )
        self.assertTrue((staged / "code-mower.yml").is_file())
        self.assertTrue(any((staged / ".github/workflows").glob("*.yml")))
        self.assertTrue(any(".github/workflows/" in p for p in applied["written_files"]))
        self.assertFalse(self.policy.exists())

    def test_existing_root_config_preserves_legacy_v1_without_overwriting(self):
        starter = package.packaged_starter_config_path().read_text(encoding="utf-8")
        custom = starter.replace("owner/example", "acme/existing-v1")
        root_cfg = Path("code-mower.yml")
        root_cfg.write_text(custom, encoding="utf-8")

        # --dry-run and --legacy-v1 --dry-run inspect tracked code-mower.yml and never create policy.yml.
        for extra in (["--dry-run"], ["--legacy-v1", "--dry-run"], ["--legacy-v1"]):
            payload = self.invoke("init", *extra)
            self.assertEqual(payload["config_source"]["kind"], "explicit_repository_config")
            self.assertEqual(payload["config_source"]["requested_path"], "code-mower.yml")
            self.assertEqual(payload["repositories"][0]["slug"], "acme/existing-v1")
            self.assertEqual(root_cfg.read_text(encoding="utf-8"), custom)
            self.assertFalse(self.policy.exists())

        # Bare init beside tracked code-mower.yml stays on legacy v1 and never silently overwrites.
        self.assertIn("choose --dry-run or --apply", self.invoke("init", code=1))
        self.assertEqual(root_cfg.read_text(encoding="utf-8"), custom)
        self.assertFalse(self.policy.exists())

        # Explicit --v2 --apply opts into v2 policy.yml without modifying existing code-mower.yml.
        v2_res = self.invoke("init", "--v2", "--apply")
        self.assertEqual(v2_res["written_files"], [str(self.policy)])
        self.assertTrue(v2_res["environment"]["has_legacy_config"])
        self.assertEqual(root_cfg.read_text(encoding="utf-8"), custom)

    def test_legacy_v1_and_positional_config_fail_closed_with_v2_flags(self):
        for flag in ("--v2", "--zero-workflow", "--thin", "--preset=team"):
            err = self.invoke("init", "--legacy-v1", flag, code=1)
            self.assertIn("--legacy-v1", err)
            self.assertIn("incompatible", err)
        # Also fail closed when a root code-mower.yml exists.
        Path("code-mower.yml").write_text(
            package.packaged_starter_config_path().read_text(encoding="utf-8"), encoding="utf-8",
        )
        for argv in (
            ("init", "--legacy-v1", "--v2"),
            ("init", "--legacy-v1", "--zero-workflow"),
            ("init", "--legacy-v1", "--thin"),
            ("init", "--thin", "--zero-workflow"),
            ("init", "code-mower.yml", "--v2"),
        ):
            self.assertIn("incompatible", self.invoke(*argv, code=1))
        self.assertFalse(self.policy.exists())
        # --preset and --thin route to v2 even alongside tracked code-mower.yml without touching it.
        preset_dry = self.invoke("init", "--preset", "solo")
        self.assertEqual((preset_dry["preset"], preset_dry["workflow_mode"], preset_dry["workflows_to_write"]), ("solo", "zero_workflow", []))
        thin_dry = self.invoke("init", "--thin")
        self.assertEqual((thin_dry["preset"], thin_dry["workflow_mode"], thin_dry["workflows_to_write"]), ("team", "thin", [".github/workflows/code-mower.yml"]))

    def test_help_text_leads_with_cold_adopter_flow(self):
        with redirect_stdout(io.StringIO()) as top_help:
            self.assertEqual(cli.main(["--help"]), 0)
        for snippet in (
            "code-mower replay --last 5",
            "sends local commit diffs to configured reviewer CLIs",
            "code-mower init --apply",
            "code-mower smoke",
            "--legacy-v1",
        ):
            self.assertIn(snippet, top_help.getvalue())

        with redirect_stdout(io.StringIO()) as init_help, self.assertRaises(SystemExit) as raised:
            cli.main(["init", "--help"])
        self.assertEqual(raised.exception.code, 0)
        normalized_init_help = " ".join(init_help.getvalue().split())
        for snippet in (
            "--legacy-v1",
            "deprecated in v2.2.0",
            "code-mower replay --last 5",
            "sends local commit diffs to configured reviewer CLIs",
            "code-mower init --apply",
            "code-mower smoke",
        ):
            self.assertIn(snippet, normalized_init_help)

    def test_legacy_v1_scaffolding_emits_v220_deprecation_warning(self):
        def run_init(*argv):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdin.isatty", return_value=False), redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["init", *argv])
            return code, out.getvalue(), err.getvalue()

        # Default v2 onboarding emits no legacy deprecation warning.
        code, _, err = run_init("--dry-run", "--json")
        self.assertEqual(code, 0, err)
        self.assertNotIn("deprecated", err.lower())

        # Explicit --legacy-v1 dry-run and --json emit the deprecation notice on stderr while keeping stdout valid JSON.
        code, out, err = run_init("--legacy-v1", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["mode"], "dry-run")
        self.assertIn(init.LEGACY_V1_DEPRECATION_WARNING, err)
        for token in (
            "v2.2.0",
            ".code-mower/policy.yml",
            "code-mower init --v2 --apply",
            "preview workflow removal with `code-mower upgrade --to-zero-workflow`",
            "before applying with `--apply`",
            "docs/v2-zero-workflow-onboarding.md",
        ):
            self.assertIn(token, err)

        # --legacy-v1 --apply also emits the deprecation warning without breaking staged writes.
        staged = Path(".code-mower.deprecated-out")
        code, _, err = run_init(
            "--legacy-v1", "--apply", "--output-dir", str(staged),
            "--skip-actionlint", "--skip-github-labels",
        )
        self.assertEqual(code, 0, err)
        self.assertIn(init.LEGACY_V1_DEPRECATION_WARNING, err)
        self.assertTrue((staged / "code-mower.yml").is_file())

        # Legacy root code-mower.yml scaffolding (without --legacy-v1) also emits the deprecation warning.
        Path("code-mower.yml").write_text(
            package.packaged_starter_config_path().read_text(encoding="utf-8"), encoding="utf-8",
        )
        code, out, err = run_init("--dry-run", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["config_source"]["kind"], "explicit_repository_config")
        self.assertIn(init.LEGACY_V1_DEPRECATION_WARNING, err)
