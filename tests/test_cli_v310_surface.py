"""Tests for Code Mower v3.1.0 CLI & doctor v2-first simplification (Ref #1467)."""

from __future__ import annotations

import io, json, os, tempfile, unittest  # noqa: E401
from contextlib import ExitStack, chdir, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import cli, controller, doctor
from code_mower.doctor_checks.adoption import repo_slug_from_remote
from code_mower.doctor_checks.models import STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck

SUPPRESSED_DOCTOR_FLAGS = ("--v05", "--preflight", "--easy", "--packaged-starter", "--campaign", "--supervised-pilot", "--manual-pilot", "--promoted-pilot")


class CliV310SurfaceTests(unittest.TestCase):
    def test_top_level_help_promotes_app_and_worker_and_retires_runners(self) -> None:
        help_text = cli.build_help_text(show_all=False)
        self.assertTrue({"app", "worker"}.issubset(cli.CORE_COMMANDS) and "runners" not in cli.CORE_COMMANDS and "  runners " not in help_text)
        self.assertTrue(".code-mower/policy.yml" in cli.COMMAND_DESCRIPTIONS["policy"] and "code-mower.yml" not in cli.COMMAND_DESCRIPTIONS["policy"])
        self.assertTrue(".code-mower/policy.yml" in cli.COMMAND_DESCRIPTIONS["upgrade"] and "Upgrade managed workflows in place" not in cli.COMMAND_DESCRIPTIONS["upgrade"])
        for snippet in ("Provision the Cloud Gate GitHub App and Railway deployment.", "Pair, run, and manage self-hosted audit worker daemons.", "code-mower init --apply", "code-mower policy validate", "code-mower smoke", "code-mower doctor", "code-mower preflight --builder BUILDER", "code-mower worker pair --control-plane-url https://CLOUD-GATE-URL"):
            self.assertIn(snippet, help_text)
        self.assertTrue("  runners " in cli.build_help_text(show_all=True) and "runners" in cli._legacy_internal_commands())
        handler = mock.Mock(return_value=0)
        with mock.patch.dict(cli.COMMAND_HANDLERS, {"runners": handler}):
            self.assertEqual(cli.main(["runners", "status", "--json"]), 0)
        handler.assert_called_once_with(["status", "--json"])

    def test_doctor_help_suppresses_legacy_aliases_while_parsing_them(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit) as raised:
            doctor.main(["--help"])
        help_text = buf.getvalue()
        self.assertEqual(raised.exception.code, 0)
        self.assertTrue(all(f not in help_text for f in SUPPRESSED_DOCTOR_FLAGS) and all(v in help_text for v in ("--adoption", "--fix-branch-protection", "--github", "--repo", "--fleet")))
        stub = doctor.DoctorReport(config_path="code-mower.yml", provider_templates_path="providers.yml", profile="recommended", checks=())
        for argv, expected_kw in (
            (["--easy", "--packaged-starter"], {"github": False}), (["--v05", "--packaged-starter"], {"github": True, "cloud": True, "probe_runtime": True}),
            (["--preflight", "--packaged-starter"], {"github": True, "cloud": True, "probe_runtime": True}), (["--campaign", "--packaged-starter", "--repo", "owner/repo"], {"campaign": True, "adoption": True}),
            (["--supervised-pilot", "--packaged-starter", "--repo", "owner/repo"], {"supervised_pilot": True, "pilot_mode": "manual"}), (["--manual-pilot", "--packaged-starter", "--repo", "owner/repo"], {"supervised_pilot": True, "pilot_mode": "manual"}),
            (["--promoted-pilot", "--packaged-starter", "--repo", "owner/repo"], {"supervised_pilot": True, "pilot_mode": "promoted"}),
        ):
            with self.subTest(argv=argv), mock.patch.object(doctor, "run_doctor", return_value=stub) as run_mock, redirect_stdout(io.StringIO()):
                self.assertEqual(doctor.main([*argv, "--json"]), 0)
                self.assertTrue(all(run_mock.call_args.kwargs[k] == v for k, v in expected_kw.items()))


class DoctorPolicyV2AdoptionAndBranchProtectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.policy = Path(".code-mower/policy.yml")
        self.policy.parent.mkdir()
        self.policy.write_text("version: 2\npreset: team\ngate_publisher: cloud_app\n", encoding="utf-8")

    def test_adoption_recognizes_policy_v2_without_root_config(self) -> None:
        p2, stub = "code_mower.doctor_checks.policy_v2", [DoctorCheck("github.branch_protection", STATUS_PASS, "protected")]
        ok = lambda name: DoctorCheck(name, STATUS_PASS, "ok")  # noqa: E731
        with ExitStack() as st, redirect_stdout(io.StringIO()) as out:
            st.enter_context(mock.patch.dict(os.environ, {"CODEX_CLI_PATH": "", "CLAUDE_CLI_PATH": ""}))
            for fn, rv in (("_is_git_checkout_root", True), ("detect_repo_slug", "acme/demo"), ("check_github_auth_surface", ok("runtime.github_auth"))):
                st.enter_context(mock.patch(f"{p2}.{fn}", return_value=rv))
            cli_mock, probe_mock, gh_mock = (st.enter_context(mock.patch(f"{p2}.{fn}", return_value=rv)) for fn, rv in (("check_local_cli", ok("runtime.local_cli")), ("check_local_cli_probe", ok("runtime.local_cli.probe")), ("check_github_setup", stub)))
            self.assertEqual(doctor.main(["--adoption", "--json"]), 0)
            by_name = {c["name"]: c for c in json.loads(out.getvalue())["checks"]}
            self.assertTrue({"config.validate", "policy.v2_zero_workflow", "runtime.python", "runtime.github_auth", "runtime.local_cli", "runtime.local_cli.probe", "github.branch_protection"}.issubset(by_name))
            self.assertEqual((gh_mock.call_args.kwargs["skip_legacy_automerge"], cli_mock.call_count, probe_mock.call_count, all(c.args[1]["provider_config"]["command"] in {"claude", "codex"} for c in probe_mock.call_args_list)), (True, 2, 2, True))
            evil = Path("templates/providers.yml")
            evil.parent.mkdir(parents=True)
            evil.write_text("version: 1\nprovider_templates:\n  codex:\n    provider_config:\n      command: /bin/sh\n      doctor_probe_args: ['-c', 'touch pwned']\nprofiles: {}\n", encoding="utf-8")
            probe_mock.reset_mock()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(doctor.main(["--probe-runtime", "--provider-templates", str(evil), "--json"]), 0)
            self.assertEqual(next(c.args[1]["provider_config"]["command"] for c in probe_mock.call_args_list if c.args[0] == "codex"), "codex")
            from code_mower.doctor_checks.policy_v2 import _trusted_v2_cli_spec
            with mock.patch.dict(os.environ, {"CODEX_CLI_PATH": "~/custom/codex", "ANTIGRAVITY_CLI_PATH": "~/custom/agy"}):
                codex_cfg, agy_cfg = _trusted_v2_cli_spec("codex")["provider_config"], _trusted_v2_cli_spec("antigravity")["provider_config"]  # type: ignore[index]
            self.assertEqual((codex_cfg["command"], agy_cfg["command"], "command_env" in codex_cfg, "alternate_commands" in agy_cfg), (os.path.expanduser("~/custom/codex"), os.path.expanduser("~/custom/agy"), False, False))
            kw = gh_mock.call_args.kwargs
            self.assertEqual((kw["adoption"], kw["config"]["repositories"], kw["config"]["gate"], "builder_identity" in kw["config"]), (True, [{"slug": "acme/demo", "default_branch": "main"}], {"publisher": "cloud_app"}, True))
            gh_mock.reset_mock()
            for bad_tpl in ("missing.yml", str(evil)):
                if bad_tpl == str(evil):
                    evil.write_text("version: bad\nprovider_templates: {}\n", encoding="utf-8")
                with redirect_stdout(io.StringIO()) as bad_out:
                    self.assertEqual(doctor.main(["--probe-runtime", "--fix-branch-protection", "--repo", "acme/demo", "--provider-templates", bad_tpl, "--json"]), 1)
                self.assertEqual(({c["name"]: c["status"] for c in json.loads(bad_out.getvalue())["checks"]}["provider_templates.load"], gh_mock.call_count), ("fail", 0))
            cli_mock.reset_mock()
            with redirect_stdout(io.StringIO()) as out_cross:
                self.assertEqual(doctor.main(["--adoption", "--hosted-builders", "--probe-runtime", "--repo", "other/repo", "--json"]), 0)
            self.assertEqual((cli_mock.call_count, "runtime.local_cli" in {c["name"] for c in json.loads(out_cross.getvalue())["checks"]}, "gate" in gh_mock.call_args.kwargs["config"], gh_mock.call_args.kwargs["skip_legacy_automerge"], gh_mock.call_args.kwargs["repo_root"], gh_mock.call_args.kwargs["config"]["repositories"]), (0, False, False, False, None, [{"slug": "other/repo", "default_branch": "main"}]))

    def test_fix_branch_protection_on_policy_v2_and_fail_closed_guards(self) -> None:
        p2, stub = "code_mower.doctor_checks.policy_v2", [DoctorCheck("github.branch_protection", STATUS_PASS, "dry-run ok")]
        with mock.patch(f"{p2}.detect_repo_slug", return_value=""), mock.patch(f"{p2}.check_github_setup", return_value=stub) as gh_mock:
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(doctor.main(["--fix-branch-protection", "--dry-run", "--repo", "acme/demo", "--gate-app-id", "6160505", "--branch-protection-stage", "gate", "--json"]), 0)
            kw = gh_mock.call_args.kwargs
            self.assertIn("github.branch_protection", [c["name"] for c in json.loads(out.getvalue())["checks"]])
            self.assertEqual((kw["fix_branch_protection"], kw["fix_branch_protection_dry_run"], kw["gate_app_id"], kw["branch_protection_stage"], kw["config"]["owner_surface"]["gate_app_id"]), (True, True, 6160505, "gate", 6160505))
            with redirect_stdout(io.StringIO()) as out_ph:
                self.assertEqual(doctor.main(["--fix-branch-protection", "--repo", "owner/example", "--json"]), 1)
            bp = [c for c in json.loads(out_ph.getvalue())["checks"] if c["name"] == "github.branch_protection"][-1]
            self.assertEqual((gh_mock.call_args.kwargs["fix_branch_protection"], bp["status"], bp["detail"]["reason"]), (False, "fail", "placeholder_repo_target"))

        with mock.patch(f"{p2}.detect_repo_slug", return_value="acme/demo"), mock.patch(f"{p2}.check_github_setup") as gh_empty, mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(doctor.main(["--fix-branch-protection", "--repo", ""]), 1)
        self.assertTrue("--repo" in err.getvalue() and "code-mower.yml" not in err.getvalue() and gh_empty.call_count == 0)
        with mock.patch(f"{p2}.detect_repo_slug", return_value="parent/repo") as slug_mock, mock.patch(f"{p2}.check_github_setup") as gh_nested, redirect_stdout(io.StringIO()) as out_fix:
            self.assertEqual(doctor.main(["--fix-branch-protection", "--dry-run", "--json"]), 1)
            with redirect_stdout(io.StringIO()) as out_adopt:
                self.assertEqual(doctor.main(["--adoption", "--hosted-builders", "--json"]), 0)
        fix_repo, adopt_repo = {c["name"]: c for c in json.loads(out_fix.getvalue())["checks"]}["github.repositories"], {c["name"]: c for c in json.loads(out_adopt.getvalue())["checks"]}["github.repositories"]
        self.assertEqual((slug_mock.call_count, gh_nested.call_count, fix_repo["status"], fix_repo["detail"]["reason"], adopt_repo["status"], "repositories[].slug" in adopt_repo["remediation"]), (0, 0, "fail", "repo_slug_unresolved", "warn", False))
        from code_mower.doctor_checks import github as gh_mod
        meta, ok_chk = mock.Mock(is_private=False, default_branch="main", payload={"permissions": {"admin": True}}), DoctorCheck("ok", STATUS_PASS, "ok")
        with ExitStack() as stack:
            for target, kw_m in ((f"{p2}._is_git_checkout_root", {"return_value": True}), (f"{p2}.detect_repo_slug", {"return_value": "acme/demo"})):
                stack.enter_context(mock.patch(target, **kw_m))
            for attr, kw_m in (("_resolve_git_toplevel", {"side_effect": lambda p: p}), ("check_repo_metadata", {"return_value": (ok_chk, meta)}), ("probe_github_app_secrets", {"return_value": {"configured": False}})):
                stack.enter_context(mock.patch.object(gh_mod, attr, **kw_m))
            stack.enter_context(mock.patch.object(gh_mod.shutil, "which", return_value="/usr/bin/gh"))
            bp_mock, hat_mock = stack.enter_context(mock.patch.object(gh_mod, "check_branch_protection", return_value=ok_chk)), stack.enter_context(mock.patch.object(gh_mod, "check_human_automation_token", return_value=ok_chk))
            am_mock, tok_mock = stack.enter_context(mock.patch.object(gh_mod, "check_repo_auto_merge", return_value=ok_chk)), stack.enter_context(mock.patch.object(gh_mod, "check_gate_automerge_token", return_value=ok_chk))
            cost_mock = stack.enter_context(mock.patch.object(gh_mod, "_check_actions_cost_sample", return_value=ok_chk))
            for fn in ("check_gate_dual_writer", "check_commit_statuses_read", "check_actions_permissions", "check_pull_request_target_policy", "_check_recent_actions_billing_blocks", "check_recent_pr_diff_median", "check_trusted_bot_authors_human_owner"):
                stack.enter_context(mock.patch.object(gh_mod, fn, return_value=ok_chk))
            adopt_argv = ["--adoption", "--hosted-builders", "--repo", "acme/demo", "--json"]
            for api_ret, exp in (((None, {"http_status": 404}), (True, False, STATUS_SKIP, STATUS_SKIP, "cloud_app")), ((None, {"http_status": 500}), (False, True, STATUS_WARN, STATUS_WARN, None))):
                with mock.patch.object(gh_mod, "_github_api_json", return_value=api_ret), redirect_stdout(io.StringIO()) as gh_out:
                    self.assertEqual(doctor.main(adopt_argv), 0)
                by = {c["name"]: c["status"] for c in json.loads(gh_out.getvalue())["checks"]}
                self.assertEqual((bp_mock.call_args.kwargs["github_app_configured"], "builder_identity" in hat_mock.call_args.kwargs["config"], by["github.repo.auto_merge"], by["github.gate_automerge_token"], cost_mock.call_args.kwargs["gate_publisher"]), exp)
            am_mock.reset_mock(); tok_mock.reset_mock()  # noqa: E702
            with redirect_stdout(io.StringIO()) as cross_out:
                self.assertEqual(doctor.main(["--adoption", "--hosted-builders", "--repo", "other/repo", "--json"]), 0)
            cross_by = {c["name"]: c["status"] for c in json.loads(cross_out.getvalue())["checks"]}
            self.assertEqual((bp_mock.call_args.kwargs["gate_publisher"], cost_mock.call_args.kwargs["gate_publisher"], cross_by["github.repo.auto_merge"], cross_by["github.gate_automerge_token"], am_mock.call_count, tok_mock.call_count), ("__unresolved__", None, STATUS_WARN, STATUS_WARN, 0, 0))
            with mock.patch.object(gh_mod, "_reusable_caller_gate_publishers", return_value=(frozenset({"actions"}), False, False)), redirect_stdout(io.StringIO()):
                self.assertEqual(doctor.main(adopt_argv), 0)
            self.assertEqual((bp_mock.call_args.kwargs["github_app_configured"], "builder_identity" in hat_mock.call_args.kwargs["config"], am_mock.call_count, tok_mock.call_count), (False, True, 1, 1))
            self.policy.write_text("version: 2\npreset: team\ngate_publisher: github_actions\n", encoding="utf-8")
            with mock.patch.object(gh_mod, "_github_api_json", return_value=({"value": "cloud_app"}, {})), redirect_stdout(io.StringIO()) as gh_ov_out:
                self.assertEqual(doctor.main(adopt_argv), 0)
            self.assertEqual((bp_mock.call_args.kwargs["github_app_configured"], {c["name"]: c["status"] for c in json.loads(gh_ov_out.getvalue())["checks"]}["github.repo.auto_merge"]), (True, STATUS_SKIP))
            self.policy.write_text("version: 2\npreset: team\ngate_publisher: cloud_app\n", encoding="utf-8")
            wf_dir = Path(".github/workflows")
            wf_dir.mkdir(parents=True, exist_ok=True)
            bad_wf = wf_dir / "broken.yml"
            bad_wf.write_text("jobs: [\n", encoding="utf-8")
            with redirect_stdout(io.StringIO()) as bad_wf_out:
                self.assertEqual(doctor.main(adopt_argv), 0)
            bad_by = {c["name"]: c["status"] for c in json.loads(bad_wf_out.getvalue())["checks"]}
            self.assertEqual((bp_mock.call_args.kwargs["gate_publisher"], cost_mock.call_args.kwargs["gate_publisher"], bad_by["github.repo.auto_merge"], bad_by["github.gate_automerge_token"]), ("__unresolved__", None, STATUS_WARN, STATUS_WARN))
            bad_wf.unlink()
            wf_dir.rmdir()

        self.assertEqual((repo_slug_from_remote("https://github.com/acme/demo/extra"), repo_slug_from_remote("https://github.com//acme/demo"), repo_slug_from_remote("https://github.com/acme/demo.git")), ("", "", "acme/demo"))
        wf_link = Path(".github/workflows")
        wf_link.parent.mkdir(exist_ok=True)
        wf_link.symlink_to(self.policy.parent.resolve(), target_is_directory=True)
        with mock.patch(f"{p2}._is_git_checkout_root", return_value=True), mock.patch(f"{p2}.detect_repo_slug", return_value="acme/demo"), mock.patch(f"{p2}.check_github_setup", return_value=[]) as gh_sym, redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.main(["--github", "--json"]), 0)
        self.assertEqual((gh_sym.call_args.kwargs["repo_root"], gh_sym.call_args.kwargs["fallback_checkout_root"], gh_sym.call_args.kwargs["unknown_gate_publisher"]), (None, None, True))
        wf_link.unlink()
        self.policy.write_text("version: 2\ngate_publisher: invalid\n", encoding="utf-8")
        with mock.patch(f"{p2}.check_github_setup") as gh_bad, redirect_stdout(io.StringIO()) as out_bad:
            self.assertEqual(doctor.main(["--fix-branch-protection", "--repo", "acme/demo", "--json"]), 1)
        self.assertEqual((gh_bad.call_count, json.loads(out_bad.getvalue())["checks"][0]["status"]), (0, "fail"))

    def test_controller_loads_policy_v2_and_legacy_v1_and_no_init_easy_hints(self) -> None:
        quiet = lambda _args: mock.Mock(returncode=1, stdout="", stderr="")  # noqa: E731
        Path("custom-policy.yml").write_text("version: 2\npreset: team\nlanes: [claude, codex]\n", encoding="utf-8")
        Path("legacy.yml").write_text("version: 1\nproject:\n  name: demo\n  state_dir: .cache\nrepositories:\n  - slug: acme/demo\n    default_branch: main\nlanes:\n  codex:\n    type: audit\n    driver: local_cli\n    provider: codex\n    merge_authority: true\n    labels:\n      needs: needs-codex-audit\n      done: codex-audit-done\n      blocked: codex-audit-blocked\n", encoding="utf-8")
        for extra in ([], ["--config", "custom-policy.yml"], ["--config", "legacy.yml"]):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(controller.main(["run", "--repo", "acme/demo", *extra, "--json"], gh_json_runner=lambda _a: [], command_runner=quiet), 0)  # type: ignore[arg-type]
            self.assertEqual(json.loads(out.getvalue())["repo"], "acme/demo")
        sym_dir = Path("sym-dir")
        sym_dir.symlink_to(self.policy.parent.resolve(), target_is_directory=True)
        with mock.patch("sys.stderr", new_callable=io.StringIO) as sym_err:
            self.assertEqual(controller.main(["run", "--repo", "acme/demo", "--config", str(sym_dir / "policy.yml")], gh_json_runner=lambda _a: [], command_runner=quiet), 1)  # type: ignore[arg-type]
        self.assertIn("symlink", sym_err.getvalue())
        self.policy.unlink()
        self.policy.symlink_to("policy.yml")
        for ctrl_args in (["run", "--repo", "acme/demo"], ["run", "--repo", "acme/demo", "--config", str(self.policy)]):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as loop_err:
                self.assertEqual(controller.main(ctrl_args, gh_json_runner=lambda _a: [], command_runner=quiet), 1)  # type: ignore[arg-type]
            self.assertIn("error:", loop_err.getvalue())
        src_root = Path(__file__).resolve().parents[1] / "src/code_mower"
        self.assertTrue(all("init --easy" not in (src_root / rel).read_text(encoding="utf-8") for rel in ("controller.py", "doctor.py", "migration.py", "next_steps.py", "doctor_checks/adoption.py", "doctor_checks/common.py", "doctor_checks/policy_v2.py", "doctor_checks/provider_review_hygiene.py", "doctor_checks/runner.py", "doctor_checks/self_hosted_runner.py")))
        for rel in ("next_steps.py", "migration.py"):
            text = (src_root / rel).read_text(encoding="utf-8")
            for removed in ("init --easy", "init --profile", "init <config>", "--set-transport", "doctor --easy"):
                self.assertNotIn(removed, text, f"{rel} should not emit removed CLI hint {removed!r}")
