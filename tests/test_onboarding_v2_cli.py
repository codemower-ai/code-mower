import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import __version__, agent_rules, cli, init, package, policy_spec

_THIN_PR_OPS_CALLER = (
    "# Code Mower thin reusable PR ops caller workflow.\n"
    "name: Code Mower PR ops\n"
    "on:\n"
    "  pull_request_target:\n"
    "    types: [opened, reopened, synchronize, labeled, unlabeled, closed]\n"
    "jobs:\n"
    "  pr-ops:\n"
    f"    uses: codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml@v{__version__}\n"
    "    with:\n"
    f"      runtime_ref: v{__version__}\n"
)

_LEGACY_GATE_WF = (
    "name: Code Mower gate\n"
    "on:\n  pull_request_target:\n    types: [opened, synchronize]\n"
    "env:\n  CODE_MOWER_GATE_CONTEXT: code-mower/gate\n"
    "jobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo code-mower\n"
)

_LEGACY_WEEKLY_WF = (
    "name: Code Mower weekly status\n"
    "on:\n  schedule:\n    - cron: '0 14 * * 1'\n"
    "jobs:\n  report:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python3 tools/status_report.py\n"
)

_LEGACY_LOCAL_REQ_WF = (
    "name: Local audit request\n"
    "on:\n  pull_request_target:\n    types: [opened, synchronize, labeled]\n"
    "jobs:\n  request:\n    runs-on: ubuntu-latest\n"
    "    steps:\n      - env:\n          LOCAL_AUDIT_LANE_LABELS_JSON: '{\"needs-codex-audit\":\"codex\",\"needs-claude-audit\":\"claude\"}'\n"
    "        run: echo code-mower-local-review\n"
)

_LEGACY_LOCAL_AUDIT_WF = (
    "name: Local CLI audit\n"
    "on:\n  repository_dispatch:\n    types: [code-mower-local-review]\n"
    "jobs:\n  audit:\n    runs-on: [self-hosted, code-mower-audit]\n"
    "    steps:\n      - run: echo code-mower\n"
    "  recompute_gate:\n    runs-on: ubuntu-latest\n"
    "    steps:\n      - run: gh workflow run code-mower-gate.yml -f pr_number=1\n"
)

_LEGACY_LOCAL_PUB_WF = (
    "name: Local audit publication\n"
    "on:\n  repository_dispatch:\n    types: [code-mower-local-audit-publication]\n"
    "jobs:\n  publish:\n    runs-on: ubuntu-latest\n"
    "    steps:\n      - run: python3 -m code_mower.audit_publication publish\n"
)


class OnboardingCliTests(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.outside = parent / "outside.yml"
        self.outside.write_text("untouched")
        (parent / "repo").mkdir()
        self.enterContext(chdir(parent / "repo"))
        self.policy = Path(policy_spec.POLICY_SPEC_PATH)
        self.security_md = Path("docs/SECURITY.md")
        self.workflows = Path(".github/workflows")

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main([*args, "--json"]), code, err.getvalue() or out.getvalue())
        return err.getvalue() if code and args[0] == "init" else json.loads(out.getvalue())

    def upgrade(self, *args, code=0):
        return self.invoke("upgrade", "--to-zero-workflow", *args, code=code)

    def seed_legacy(self, *names):
        templates = {
            "code-mower-gate.yml": _LEGACY_GATE_WF,
            "weekly-status.yml": _LEGACY_WEEKLY_WF,
            "local-audit-request.yml": _LEGACY_LOCAL_REQ_WF,
            "local-cli-audit.yml": _LEGACY_LOCAL_AUDIT_WF,
            "local-audit-publication.yml": _LEGACY_LOCAL_PUB_WF,
        }
        self.workflows.mkdir(parents=True, exist_ok=True)
        paths = []
        for name in names:
            path = self.workflows / name
            content = templates.get(
                name,
                f"name: Code Mower {name}\non: workflow_dispatch\njobs:\n  run:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo code-mower\n",
            )
            path.write_text(content, encoding="utf-8")
            paths.append(path)
        return paths

    def test_v2_policy_only(self):
        result = self.invoke("init", "--v2", "--preset", "team", "--apply")
        self.assertEqual(result["written_files"], [str(self.policy), str(self.security_md)])
        self.assertEqual(result["security_md_status"], "written")
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "team")
        self.assertLessEqual(len(self.policy.read_text().splitlines()), 18)
        self.assertCountEqual([p for p in Path().rglob("*") if p.is_file()], [self.policy, self.security_md])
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

    def test_refuses_symlinks_and_conflicting_modes(self):
        self.policy.parent.mkdir()
        self.policy.symlink_to(self.outside)
        Path("link").symlink_to(self.outside.parent, target_is_directory=True)
        for extra, message in (([], "symlink"), (["--dry-run"], "choose either"), (["--output-dir", "link/sub"], "symlink")):
            self.assertIn(message, self.invoke("init", "--v2", "--apply", *extra, code=1))
        self.assertTrue(self.policy.is_symlink())
        self.assertEqual(self.outside.read_text(), "untouched")

    def test_preset_defaults_to_zero_workflow_and_rejects_legacy_flags(self):
        result = self.invoke("init", "--preset", "solo", "--apply")
        self.assertEqual(result["workflow_mode"], "zero_workflow")
        self.assertEqual(result["written_files"], [str(self.policy), str(self.security_md)])
        self.assertEqual(result["security_md_status"], "written")
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "solo")
        self.assertFalse((self.workflows / "code-mower.yml").exists())
        for removed_flag in ("--legacy-v1", "--easy", "--thin", "--builders"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                cli.main(["init", removed_flag])
            self.assertEqual(raised.exception.code, 2)

    def test_init_rolls_back_new_files_and_directories(self):
        output = Path("existing/new/nested")
        Path("existing").mkdir()
        with mock.patch.object(policy_spec, "render_policy_yml", return_value="\ud800"):
            error = self.invoke("init", "--preset", "team", "--apply", "--output-dir", str(output), code=1)
        self.assertIn("encode", error)
        self.assertEqual(list(Path("existing").iterdir()), [])

    def test_init_exclusive_open_preserves_concurrent_file(self):
        real_open = os.open

        def race(dest, flags, mode=0o777, **kwargs):
            if dest == self.policy.absolute():
                self.assertEqual(mode, 0o644)
                if hasattr(os, "O_NOFOLLOW"):
                    self.assertTrue(flags & os.O_NOFOLLOW)
                self.policy.write_text("concurrent writer")
            return real_open(dest, flags, mode, **kwargs)

        with mock.patch.object(os, "open", side_effect=race):
            self.invoke("init", "--preset", "team", "--apply", code=1)
        self.assertEqual(self.policy.read_text(), "concurrent writer")

    def test_upgrade_modes_and_retained_files(self):
        obsolete = self.seed_legacy(
            "code-mower-gate.yml", "weekly-status.yml", "local-audit-request.yml",
            "code-mower-gate-health.yml", "codex-audit-labeler.yml",
        )
        self.invoke("init", "--preset", "team", "--apply")
        thin_gate = self.workflows / "code-mower.yml"
        thin_gate.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref=f"v{__version__}"))
        ops = self.workflows / "code-mower-pr-ops.yaml"
        ops.write_text(_THIN_PR_OPS_CALLER)
        obsolete.extend([thin_gate, ops])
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

    def test_upgrade_retains_custom_and_unreadable_workflows(self):
        self.invoke("init", "--zero-workflow", "--apply")
        self.workflows.mkdir(parents=True, exist_ok=True)
        weekly = self.workflows / "weekly-status.yml"
        weekly.write_text("name: My report\non: workflow_dispatch\njobs: {report: {runs-on: ubuntu-latest, steps: [{run: date}]}}\n")
        ops = self.workflows / "code-mower-pr-ops.yml"
        ops.write_text(_THIN_PR_OPS_CALLER + "  custom:\n    runs-on: ubuntu-latest\n    steps: [{run: date}]\n")
        binary = self.workflows / "hosted-bridge.yml"
        binary.write_bytes(b"\xff")
        before = {p: p.read_bytes() for p in (weekly, ops, binary)}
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
            ("upgrade", "--pin-only", "--keep-local-cli-audits"),
        ):
            self.assertIn("--to-zero-workflow", self.invoke(*argv, code=2)["error"])
        starter = package.packaged_starter_config_path().read_text()
        Path("code-mower.yml").write_text(starter)
        self.assertIn("gate.publisher", self.upgrade("--keep-local-cli-audits", code=2)["error"])

    def test_upgrade_zero_workflow_keep_local_cli_audits(self):
        starter = package.packaged_starter_config_path().read_text()
        Path("code-mower.yml").write_text(starter + "\ngate:\n  publisher: cloud_app\n")
        obsolete = self.seed_legacy(
            "code-mower-gate.yml", "code-mower-agent-pr-labeler.yml", "codex-clear-stale.yml",
            "claude-clear-stale.yml", "codex-audit-labeler.yml", "weekly-status.yml", "code-mower-gate-health.yml",
        )
        ops = self.workflows / "code-mower-pr-ops.yml"
        ops.write_text(_THIN_PR_OPS_CALLER)
        obsolete.append(ops)
        kept_local = self.seed_legacy("local-cli-audit.yml", "local-audit-request.yml", "local-audit-publication.yml")
        custom_notify = self.workflows / "needs-owner-notify.yml"
        custom_notify.write_text("name: Custom notify\non: workflow_dispatch\njobs: {n: {runs-on: ubuntu-latest, steps: [{run: date}]}}\n")
        ci = self.workflows / "ci.yml"
        ci.write_text("name: CI\n")

        self.assertIn("local_cli", self.upgrade("--dry-run", code=2)["error"])

        for flags, code in (([], 0), (["--dry-run"], 0), (["--check"], 1)):
            report = self.upgrade("--keep-local-cli-audits", *flags, code=code)
            self.assertTrue(report["keep_local_cli_audits"])
            self.assertEqual(report["files_removed"], sorted(map(str, obsolete)))
            self.assertTrue(all(p.exists() for p in obsolete))
            self.assertTrue(all(p.exists() for p in kept_local))

        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["upgrade", "--to-zero-workflow", "--keep-local-cli-audits", "--dry-run"]), 0, err.getvalue())
        self.assertIn("to-zero-workflow, keep-local-cli-audits", out.getvalue())

        report = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(report["files_removed"], sorted(map(str, obsolete)))
        self.assertFalse(any(p.exists() for p in obsolete))
        self.assertCountEqual(report["files_retained"], [*(map(str, kept_local)), str(custom_notify), str(ci)])
        self.assertTrue(any(str(kept_local[0]) in warning and "recompute_gate" in warning for warning in report["warnings"]))

        kept_local[0].write_text(kept_local[0].read_text().split("\n  recompute_gate:\n", 1)[0] + "\n")
        after = self.upgrade("--keep-local-cli-audits", "--check", code=0)
        self.assertEqual(after["files_removed"], [])
        self.assertEqual(after["status"], "ok")

    def test_keep_local_cli_audits_retains_pr_ops_when_local_audit_request_absent(self):
        starter = package.packaged_starter_config_path().read_text()
        Path("code-mower.yml").write_text(starter + "\ngate:\n  publisher: cloud_app\n")
        gate = self.workflows / "code-mower-gate.yml"
        ops = self.workflows / "code-mower-pr-ops.yml"
        local_audit, local_pub = self.seed_legacy("local-cli-audit.yml", "local-audit-publication.yml")
        local_audit.write_text(local_audit.read_text().split("\n  recompute_gate:\n", 1)[0] + "\n")
        gate.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref=f"v{__version__}"))
        ops.write_text(_THIN_PR_OPS_CALLER)
        req_link = self.workflows / "local-audit-request.yml"
        req_link.symlink_to(self.outside)

        report = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(report["files_removed"], [str(gate)])
        self.assertFalse(gate.exists())
        self.assertTrue(ops.exists())
        self.assertIn(str(ops), report["files_retained"])
        self.assertTrue(any(str(ops) in warning and "local-audit-request.yml is absent" in warning for warning in report["warnings"]))

        req_link.unlink()
        (full_req,) = self.seed_legacy("local-audit-request.yml")
        full_req_text = full_req.read_text()
        full_req.write_text(full_req_text.replace(',"needs-claude-audit":"claude"', ""))
        partial = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(partial["files_removed"], [])
        self.assertTrue(ops.exists())

        full_req.write_text(full_req_text)
        complete = self.upgrade("--keep-local-cli-audits", "--apply")
        self.assertEqual(complete["files_removed"], [str(ops)])
        self.assertFalse(ops.exists())

    def test_bare_init_defaults_to_v2_policy_in_clean_repo(self):
        with mock.patch("sys.stdin.isatty", return_value=False), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["init"]), 0, err.getvalue())
        self.assertIn("Code Mower init (dry-run)  preset=team  workflow_mode=zero_workflow", out.getvalue())
        self.assertIn("code-mower replay --last 5", out.getvalue())
        self.assertIn("code-mower smoke", out.getvalue())
        self.assertEqual(list(Path().iterdir()), [])

        bare = self.invoke("init")
        self.assertEqual(bare["schema"], "code_mower.initV2.v1")
        self.assertEqual((bare["mode"], bare["preset"], bare["workflow_mode"]), ("dry-run", "team", "zero_workflow"))
        self.assertEqual(bare["written_files"], [])
        self.assertEqual(self.invoke("init", "--dry-run"), bare)
        self.assertEqual(self.invoke("init", "--v2"), bare)
        self.assertEqual(self.invoke("init", "--zero-workflow"), bare)

        with redirect_stdout(io.StringIO()) as direct_out, redirect_stderr(io.StringIO()) as direct_err:
            self.assertEqual(init.main(["--json"]), 0, direct_err.getvalue())
        self.assertEqual(json.loads(direct_out.getvalue()), bare)

        applied = self.invoke("init", "--apply")
        self.assertEqual((applied["mode"], applied["workflow_mode"]), ("apply", "zero_workflow"))
        self.assertEqual(applied["written_files"], [str(self.policy), str(self.security_md)])
        self.assertEqual(applied["security_md_status"], "written")
        self.assertCountEqual([p for p in Path().rglob("*") if p.is_file()], [self.policy, self.security_md])
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "team")
        self.assertIn("Run code-mower smoke", applied["next_steps"])
        self.assertIn("choose either", self.invoke("init", "--dry-run", "--apply", code=1))

    def test_help_text_leads_with_cold_adopter_flow(self):
        with redirect_stdout(io.StringIO()) as top_help:
            self.assertEqual(cli.main(["--help"]), 0)
        for snippet in (
            "code-mower replay --last 5",
            "sends local commit diffs to configured reviewer CLIs",
            "code-mower init --apply",
            "code-mower smoke",
        ):
            self.assertIn(snippet, top_help.getvalue())

        with redirect_stdout(io.StringIO()) as init_help, self.assertRaises(SystemExit) as raised:
            cli.main(["init", "--help"])
        self.assertEqual(raised.exception.code, 0)
        normalized_init_help = " ".join(init_help.getvalue().split())
        for snippet in (
            "code-mower replay --last 5",
            "sends local commit diffs to configured reviewer CLIs",
            "code-mower init --apply",
            "code-mower smoke",
        ):
            self.assertIn(snippet, normalized_init_help)
        self.assertNotIn("--legacy-v1", normalized_init_help)
