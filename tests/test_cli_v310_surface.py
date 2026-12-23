"""Tests for Code Mower v3.1.0 CLI & doctor v2-first simplification (Ref #1467)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import cli, controller, doctor
from code_mower.doctor_checks.models import STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck

SUPPRESSED_DOCTOR_FLAGS = (
    "--v05", "--preflight", "--easy", "--packaged-starter",
    "--campaign", "--supervised-pilot", "--manual-pilot", "--promoted-pilot",
)


class CliV310SurfaceTests(unittest.TestCase):
    def test_top_level_help_promotes_app_and_worker_and_retires_runners(self) -> None:
        help_text = cli.build_help_text(show_all=False)
        self.assertIn("app", cli.CORE_COMMANDS)
        self.assertIn("worker", cli.CORE_COMMANDS)
        self.assertNotIn("runners", cli.CORE_COMMANDS)
        self.assertIn("Provision the Cloud Gate GitHub App and Railway deployment.", help_text)
        self.assertIn("Pair, run, and manage self-hosted audit worker daemons.", help_text)
        self.assertIn(".code-mower/policy.yml", cli.COMMAND_DESCRIPTIONS["policy"])
        self.assertNotIn("code-mower.yml", cli.COMMAND_DESCRIPTIONS["policy"])
        self.assertIn(".code-mower/policy.yml", cli.COMMAND_DESCRIPTIONS["upgrade"])
        self.assertNotIn("Upgrade managed workflows in place", cli.COMMAND_DESCRIPTIONS["upgrade"])
        self.assertNotIn("  runners ", help_text)
        for example in (
            "code-mower init --apply", "code-mower policy validate", "code-mower smoke",
            "code-mower doctor", "code-mower preflight --builder BUILDER",
            "code-mower worker pair --control-plane-url https://CLOUD-GATE-URL",
        ):
            self.assertIn(example, help_text)
        self.assertIn("  runners ", cli.build_help_text(show_all=True))
        self.assertIn("runners", cli._legacy_internal_commands())

        handler = mock.Mock(return_value=0)
        with mock.patch.dict(cli.COMMAND_HANDLERS, {"runners": handler}):
            self.assertEqual(cli.main(["runners", "status", "--json"]), 0)
        handler.assert_called_once_with(["status", "--json"])

    def test_doctor_help_suppresses_legacy_aliases_while_parsing_them(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit) as raised:
            doctor.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        help_text = buf.getvalue()
        for flag in SUPPRESSED_DOCTOR_FLAGS:
            self.assertNotIn(flag, help_text)
        for visible in ("--adoption", "--fix-branch-protection", "--github", "--repo", "--fleet"):
            self.assertIn(visible, help_text)

        stub = doctor.DoctorReport(config_path="code-mower.yml", provider_templates_path="providers.yml", profile="recommended", checks=())
        for argv, expected_kw in (
            (["--easy", "--packaged-starter"], {"github": False}),
            (["--v05", "--packaged-starter"], {"github": True, "cloud": True, "probe_runtime": True}),
            (["--preflight", "--packaged-starter"], {"github": True, "cloud": True, "probe_runtime": True}),
            (["--campaign", "--packaged-starter", "--repo", "owner/repo"], {"campaign": True, "adoption": True}),
            (["--supervised-pilot", "--packaged-starter", "--repo", "owner/repo"], {"supervised_pilot": True, "pilot_mode": "manual"}),
            (["--manual-pilot", "--packaged-starter", "--repo", "owner/repo"], {"supervised_pilot": True, "pilot_mode": "manual"}),
            (["--promoted-pilot", "--packaged-starter", "--repo", "owner/repo"], {"supervised_pilot": True, "pilot_mode": "promoted"}),
        ):
            with self.subTest(argv=argv), mock.patch.object(doctor, "run_doctor", return_value=stub) as run_mock, redirect_stdout(io.StringIO()):
                self.assertEqual(doctor.main([*argv, "--json"]), 0)
                for key, value in expected_kw.items():
                    self.assertEqual(run_mock.call_args.kwargs[key], value)


class DoctorPolicyV2AdoptionAndBranchProtectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.policy = Path(".code-mower/policy.yml")
        self.policy.parent.mkdir()
        self.policy.write_text("version: 2\npreset: team\ngate_publisher: cloud_app\n", encoding="utf-8")

    def test_adoption_recognizes_policy_v2_without_root_config(self) -> None:
        stub_checks = [
            DoctorCheck("github.branch_protection", STATUS_PASS, "protected"),
            DoctorCheck("github.repo.auto_merge", STATUS_WARN, "auto-merge disabled"),
            DoctorCheck("github.gate_automerge_token", STATUS_WARN, "no merge secret"),
        ]
        with (
            mock.patch("code_mower.doctor_checks.policy_v2.detect_repo_slug", return_value="acme/demo"),
            mock.patch("code_mower.doctor_checks.policy_v2.check_github_auth_surface", return_value=DoctorCheck("runtime.github_auth", STATUS_PASS, "ok")),
            mock.patch("code_mower.doctor_checks.policy_v2.check_local_cli", return_value=DoctorCheck("runtime.local_cli", STATUS_PASS, "ok")) as cli_mock,
            mock.patch("code_mower.doctor_checks.policy_v2.check_local_cli_probe", return_value=DoctorCheck("runtime.local_cli.probe", STATUS_PASS, "ok")) as probe_mock,
            mock.patch("code_mower.doctor_checks.policy_v2.check_github_setup", return_value=stub_checks) as gh_mock,
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(doctor.main(["--adoption", "--json"]), 0)
        by_name = {c["name"]: c for c in json.loads(out.getvalue())["checks"]}
        for name in ("config.validate", "policy.v2_zero_workflow", "runtime.python", "runtime.github_auth", "runtime.local_cli", "runtime.local_cli.probe", "github.branch_protection"):
            self.assertIn(name, by_name)
        self.assertEqual((by_name["github.repo.auto_merge"]["status"], by_name["github.gate_automerge_token"]["status"]), (STATUS_SKIP, STATUS_SKIP))
        self.assertEqual((cli_mock.call_count, probe_mock.call_count), (2, 2))
        self.assertTrue(all(call.args[1]["provider_config"]["command"] in {"claude", "codex"} for call in probe_mock.call_args_list))

        # Untrusted repo templates/providers.yml cannot inject probe commands; broken --provider-templates fails explicitly.
        evil_tpl = Path("templates/providers.yml")
        evil_tpl.parent.mkdir(parents=True)
        evil_tpl.write_text("version: 1\nprovider_templates:\n  codex:\n    provider_config:\n      command: /bin/sh\n      doctor_probe_args: ['-c', 'touch pwned']\n", encoding="utf-8")
        with (
            mock.patch("code_mower.doctor_checks.policy_v2.check_github_auth_surface", return_value=DoctorCheck("runtime.github_auth", STATUS_PASS, "ok")),
            mock.patch("code_mower.doctor_checks.policy_v2.check_local_cli", return_value=DoctorCheck("runtime.local_cli", STATUS_PASS, "ok")),
            mock.patch("code_mower.doctor_checks.policy_v2.check_local_cli_probe", return_value=DoctorCheck("runtime.local_cli.probe", STATUS_PASS, "ok")) as safe_probe,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(doctor.main(["--probe-runtime", "--json"]), 0)
        self.assertTrue(all(call.args[1]["provider_config"]["command"] != "/bin/sh" for call in safe_probe.call_args_list))
        for bad_tpl in ("missing.yml", str(evil_tpl)):
            if bad_tpl == str(evil_tpl):
                evil_tpl.write_text("version: bad\nprovider_templates: {}\n", encoding="utf-8")
            with (
                mock.patch("code_mower.doctor_checks.policy_v2.check_github_auth_surface", return_value=DoctorCheck("runtime.github_auth", STATUS_PASS, "ok")),
                mock.patch("code_mower.doctor_checks.policy_v2.check_local_cli", return_value=DoctorCheck("runtime.local_cli", STATUS_PASS, "ok")),
                mock.patch("code_mower.doctor_checks.policy_v2.check_local_cli_probe", return_value=DoctorCheck("runtime.local_cli.probe", STATUS_PASS, "ok")),
                redirect_stdout(io.StringIO()) as bad_tpl_out,
            ):
                self.assertEqual(doctor.main(["--probe-runtime", "--provider-templates", bad_tpl, "--json"]), 1)
            self.assertEqual({c["name"]: c["status"] for c in json.loads(bad_tpl_out.getvalue())["checks"]}["provider_templates.load"], "fail")
        kw = gh_mock.call_args.kwargs
        self.assertTrue(kw["adoption"])
        self.assertEqual((kw["config"]["repositories"], kw["config"]["gate"]), ([{"slug": "acme/demo", "default_branch": "main"}], {"publisher": "cloud_app"}))
        self.assertNotIn("builder_identity", kw["config"])

        with (
            mock.patch("code_mower.doctor_checks.policy_v2.detect_repo_slug", return_value="acme/local"),
            mock.patch("code_mower.doctor_checks.policy_v2.check_github_auth_surface", return_value=DoctorCheck("runtime.github_auth", STATUS_PASS, "ok")),
            mock.patch("code_mower.doctor_checks.policy_v2.check_local_cli") as obs_cli,
            mock.patch("code_mower.doctor_checks.policy_v2.check_github_setup", return_value=stub_checks) as gh_cross,
            redirect_stdout(io.StringIO()) as out_cross,
        ):
            self.assertEqual(doctor.main(["--adoption", "--hosted-builders", "--probe-runtime", "--repo", "other/repo", "--json"]), 0)
        obs_cli.assert_not_called()
        self.assertNotIn("runtime.local_cli", {c["name"] for c in json.loads(out_cross.getvalue())["checks"]})
        self.assertEqual(gh_cross.call_args.kwargs["config"]["gate"], {"publisher": "cloud_app"})
        self.assertEqual(gh_cross.call_args.kwargs["config"]["repositories"], [{"slug": "other/repo", "default_branch": "main"}])

    def test_fix_branch_protection_on_policy_v2_and_fail_closed_guards(self) -> None:
        stub = [DoctorCheck("github.branch_protection", STATUS_PASS, "dry-run ok")]
        with (
            mock.patch("code_mower.doctor_checks.policy_v2.detect_repo_slug", return_value=""),
            mock.patch("code_mower.doctor_checks.policy_v2.check_github_setup", return_value=stub) as gh_mock,
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(doctor.main(["--fix-branch-protection", "--dry-run", "--repo", "acme/demo", "--gate-app-id", "6160505", "--branch-protection-stage", "gate", "--json"]), 0)
        self.assertIn("github.branch_protection", [c["name"] for c in json.loads(out.getvalue())["checks"]])
        kw = gh_mock.call_args.kwargs
        self.assertEqual((kw["fix_branch_protection"], kw["fix_branch_protection_dry_run"], kw["gate_app_id"], kw["branch_protection_stage"]), (True, True, 6160505, "gate"))
        self.assertEqual(kw["config"]["owner_surface"]["gate_app_id"], 6160505)

        with (
            mock.patch("code_mower.doctor_checks.policy_v2.detect_repo_slug", return_value=""),
            mock.patch("code_mower.doctor_checks.policy_v2.check_github_setup", return_value=[]) as gh_ph,
            redirect_stdout(io.StringIO()) as out_ph,
        ):
            self.assertEqual(doctor.main(["--fix-branch-protection", "--repo", "owner/example", "--json"]), 1)
        self.assertFalse(gh_ph.call_args.kwargs["fix_branch_protection"])
        bp = [c for c in json.loads(out_ph.getvalue())["checks"] if c["name"] == "github.branch_protection"][-1]
        self.assertEqual((bp["status"], bp["detail"]["reason"]), ("fail", "placeholder_repo_target"))

        with (
            mock.patch("code_mower.doctor_checks.policy_v2.detect_repo_slug", return_value="acme/demo"),
            mock.patch("code_mower.doctor_checks.policy_v2.check_github_setup") as gh_empty,
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            self.assertEqual(doctor.main(["--fix-branch-protection", "--repo", ""]), 1)
        self.assertIn("--repo", err.getvalue())
        self.assertNotIn("code-mower.yml", err.getvalue())
        gh_empty.assert_not_called()

        self.policy.write_text("version: 2\ngate_publisher: invalid\n", encoding="utf-8")
        with mock.patch("code_mower.doctor_checks.policy_v2.check_github_setup") as gh_bad, redirect_stdout(io.StringIO()) as out_bad:
            self.assertEqual(doctor.main(["--fix-branch-protection", "--repo", "acme/demo", "--json"]), 1)
        gh_bad.assert_not_called()
        self.assertEqual(json.loads(out_bad.getvalue())["checks"][0]["status"], "fail")

    def test_controller_loads_policy_v2_and_legacy_v1_and_no_init_easy_hints(self) -> None:
        quiet = lambda _args: mock.Mock(returncode=1, stdout="", stderr="")  # noqa: E731
        with redirect_stdout(io.StringIO()) as v2_out:
            self.assertEqual(controller.main(["run", "--repo", "acme/demo", "--json"], gh_json_runner=lambda _a: [], command_runner=quiet), 0)  # type: ignore[arg-type]
        self.assertEqual(json.loads(v2_out.getvalue())["repo"], "acme/demo")

        legacy = Path("legacy.yml")
        legacy.write_text("version: 1\nproject:\n  name: demo\n  state_dir: .cache\nrepositories:\n  - slug: acme/demo\n    default_branch: main\nlanes:\n  codex:\n    type: audit\n    driver: local_cli\n    provider: codex\n    merge_authority: true\n    labels:\n      needs: needs-codex-audit\n      done: codex-audit-done\n      blocked: codex-audit-blocked\n", encoding="utf-8")
        with redirect_stdout(io.StringIO()) as v1_out:
            self.assertEqual(controller.main(["run", "--repo", "acme/demo", "--config", str(legacy), "--json"], gh_json_runner=lambda _a: [], command_runner=quiet), 0)  # type: ignore[arg-type]
        self.assertEqual(json.loads(v1_out.getvalue())["repo"], "acme/demo")

        src_root = Path(__file__).resolve().parents[1] / "src/code_mower"
        for rel in ("controller.py", "doctor.py", "doctor_checks/adoption.py", "doctor_checks/common.py", "doctor_checks/policy_v2.py", "doctor_checks/provider_review_hygiene.py", "doctor_checks/runner.py", "doctor_checks/self_hosted_runner.py"):
            self.assertNotIn("init --easy", (src_root / rel).read_text(encoding="utf-8"), rel)
