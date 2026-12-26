from __future__ import annotations

import copy
import io
import json
import shlex
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from code_mower import cli, doctor, next_steps, package
from code_mower.provider_registry import REFERENCE_PROVIDERS


ROOT = Path(__file__).resolve().parents[1]
STARTER = ROOT / "src/code_mower/templates/code-mower.example.yml"
CATALOG = ROOT / "src/code_mower/templates/providers.yml"


class NextStepsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = package.load_provider_templates(CATALOG)

    def test_initial_profiles_agree_across_starter_and_catalogs(self) -> None:
        for path in (STARTER, CATALOG):
            payload = yaml.safe_load(path.read_text())
            for profile in ("recommended", "public_oss"):
                with self.subTest(path=path, profile=profile):
                    self.assertEqual(payload["profiles"][profile]["lanes"], ["codex", "claude_audit"])
            self.assertIn("gitar", payload["profiles"]["saas_research"]["lanes"])
        self.assertFalse(REFERENCE_PROVIDERS["gitar"].enabled_by_default)

    def test_default_steps_only_request_selected_peers_and_show_local_status(self) -> None:
        plan = next_steps.build_next_steps(self.templates, repo="team/project", pr="42")
        self.assertEqual([step["id"] for step in plan["steps"]], [
            "render-easy-config", "write-reviewable-config", "doctor-easy",
            "first-audit", "lanes-status", "productivity-report",
        ])
        first_audit = next(step for step in plan["steps"] if step["id"] == "first-audit")
        self.assertEqual(shlex.split(first_audit["command"]), [
            "gh", "pr", "edit", "42", "--repo", "team/project",
            "--add-label", "needs-codex-audit", "--add-label", "needs-claude-audit",
        ])
        self.assertIn("labels alone", first_audit["why"])
        for step in plan["steps"]:
            for unrelated in ("antigravity", "gitar", "migration", "cloud", "calibration run"):
                self.assertNotIn(unrelated, step["command"])
        self.assertIn("--repo team/project --pr 42 --advanced", plan["advanced_command"])

    def test_advanced_default_keeps_maintenance_without_inventing_calibration_commands(self) -> None:
        plan = next_steps.build_next_steps(self.templates, advanced=True)
        steps = {step["id"]: step for step in plan["steps"]}
        self.assertIn("wrapper-rehearsal", steps)
        self.assertIn("package-install-rehearsal", steps)
        self.assertIn("cloud-upload-dry-run", steps)
        self.assertNotIn("calibration-run", steps)
        self.assertNotIn("--runs", steps["value-report"]["command"])
        self.assertIn("draft-calibration-corpus.json", steps["value-report"]["command"])
        self.assertNotIn("antigravity", json.dumps(plan))

    def test_calibration_never_adds_a_provider_outside_the_explicit_profile(self) -> None:
        templates = copy.deepcopy(self.templates)
        templates["profiles"]["one_research_peer"] = {"lanes": ["muse_cli"]}
        plan = next_steps.build_next_steps(templates, profile="one_research_peer", advanced=True)
        commands = [step["command"] for step in plan["steps"] if step["id"] == "calibration-run"]
        self.assertEqual(len(commands), 1)
        argv = shlex.split(commands[0])
        self.assertEqual(argv[argv.index("--lanes") + 1], "muse-cli")
        self.assertNotIn("antigravity", json.dumps(plan))

    def test_non_executable_profile_does_not_fall_back_to_other_calibration_providers(self) -> None:
        plan = next_steps.build_next_steps(self.templates, profile="saas_research", advanced=True)
        self.assertNotIn("calibration-run", [step["id"] for step in plan["steps"]])

    def test_cli_advanced_guidance_is_explicit_in_json_and_text(self) -> None:
        for advanced in (False, True):
            argv = ["--provider-templates", str(CATALOG), "--repo", "team/project", "--pr", "42"]
            if advanced:
                argv.append("--advanced")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(next_steps.main([*argv, "--json"]), 0)
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["advanced"], advanced)
            text = next_steps.render_next_steps_text(plan)
            self.assertEqual("migration wrapper-rehearsal" in text, advanced)
            self.assertIn("needs-codex-audit", text)
            self.assertIn("needs-claude-audit", text)

    def test_cli_auto_detects_saved_repository_profile(self) -> None:
        saved = STARTER.read_text().replace(
            "      - codex\n      - claude_audit", "      - claude_audit", 1,
        )
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            Path("code-mower.yml").write_text(saved)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(next_steps.main(["--json"]), 0)
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["lanes"], ["claude_audit"])
            self.assertEqual(
                plan["steps"][0]["command"], "code-mower config plan code-mower.yml"
            )
            self.assertEqual(
                plan["steps"][1]["command"],
                "code-mower policy validate --config code-mower.yml",
            )
            self.assertIn(
                "code-mower doctor code-mower.yml --profile recommended",
                plan["steps"][2]["command"],
            )
            self.assertNotIn("--easy", plan["steps"][2]["command"])
            self.assertNotIn("needs-codex-audit", json.dumps(plan))

    def test_explicit_config_wins_over_current_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            Path("code-mower.yml").write_text("profiles: {}\nlanes: {}\n")
            path = Path("selected peers.yml")
            path.write_text(STARTER.read_text())
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(next_steps.main(["--config", str(path), "--json"]), 0)
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["lanes"], ["codex", "claude_audit"])
            self.assertEqual(shlex.split(plan["steps"][0]["command"]), ["code-mower", "config", "plan", str(path)])
            self.assertEqual(
                shlex.split(plan["steps"][1]["command"]),
                ["code-mower", "policy", "validate", "--config", str(path)],
            )
            self.assertEqual(shlex.split(plan["steps"][2]["command"])[2], str(path))
            self.assertNotIn("--easy", plan["steps"][2]["command"])

    def test_invalid_saved_profile_is_reported_without_substituting_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            Path("code-mower.yml").write_text("lanes: {}\n")
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(next_steps.main(["--json"]), 1)
            self.assertIn("profiles must be a mapping", error.getvalue())
            self.assertEqual(output.getvalue(), "")

    def test_empty_profile_suggests_an_available_non_mutating_command(self) -> None:
        templates = copy.deepcopy(self.templates)
        templates["profiles"]["recommended"]["lanes"] = []
        plan = next_steps.build_next_steps(templates)
        step = plan["steps"][3]
        self.assertEqual(step["id"], "choose-reviewers")
        for idx in (0, 1, 3):
            self.assertNotIn("code-mower init", plan["steps"][idx]["command"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(shlex.split(step["command"])[1:]), 0)
        self.assertNotIn("--interactive", step["command"])

    def test_emitted_init_and_doctor_commands_use_current_cli_flags(self) -> None:
        for profile in ("recommended", "public_oss"):
            with self.subTest(profile=profile):
                plan = next_steps.build_next_steps(
                    self.templates, profile=profile, repo="team/project"
                )
                init_plan, init_apply, doctor_step = plan["steps"][:3]
                for step in (init_plan, init_apply):
                    for removed in ("--easy", "--profile", "--set-transport"):
                        self.assertNotIn(removed, step["command"])
                    self.assertIn("--output-dir .code-mower.generated", step["command"])
                self.assertNotIn("--easy", doctor_step["command"])
                with tempfile.TemporaryDirectory() as tmp, chdir(tmp), redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(shlex.split(init_plan["command"])[1:]), 0)
                    self.assertEqual(cli.main(shlex.split(init_apply["command"])[1:]), 0)
                    self.assertTrue((Path(tmp) / ".code-mower.generated/.code-mower/policy.yml").is_file())
        builtin_plan = next_steps.build_next_steps(
            self.templates, profile="saas_research", repo="team/project"
        )
        self.assertIn("--profile saas_research", builtin_plan["steps"][2]["command"])
        with tempfile.TemporaryDirectory() as tmp:
            custom_catalog = Path(tmp) / "custom-providers.yml"
            custom_catalog.write_text(
                CATALOG.read_text(encoding="utf-8")
                + "\n  custom_lab_profile:\n    lanes:\n      - gitar\n      - devin_cli\n",
                encoding="utf-8",
            )
            custom_templates = package.load_provider_templates(custom_catalog)
            custom_plan = next_steps.build_next_steps(
                custom_templates,
                profile="custom_lab_profile",
                repo="team/project",
                provider_templates_path=str(custom_catalog),
            )
            self.assertEqual(
                shlex.split(custom_plan["steps"][0]["command"]),
                ["code-mower", "providers", "--provider-templates", str(custom_catalog), "list"],
            )
            self.assertEqual(
                shlex.split(custom_plan["steps"][1]["command"]),
                ["code-mower", "providers", "--provider-templates", str(custom_catalog), "show", "gitar"],
            )
            self.assertIn(f"--provider-templates {shlex.quote(str(custom_catalog))}", custom_plan["steps"][2]["command"])
            self.assertNotIn("--profile", custom_plan["steps"][2]["command"])
            self.assertIn("custom_lab_profile", custom_plan["steps"][2]["why"])
            devin_step = next(s for s in custom_plan["steps"] if s["id"] == "devin-readiness")
            self.assertIn("--adoption", devin_step["command"])
            self.assertNotIn("--profile", devin_step["command"])
            self.assertIn("custom_lab_profile", devin_step["why"])
            self.assertIn(f"--provider-templates {shlex.quote(str(custom_catalog))}", custom_plan["advanced_command"])
            self.assertNotIn("code-mower init", custom_plan["steps"][0]["command"])
            self.assertNotIn("code-mower init", custom_plan["steps"][1]["command"])
            self.assertNotIn("--easy", custom_plan["steps"][2]["command"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(shlex.split(custom_plan["steps"][0]["command"])[1:]), 0)
                self.assertEqual(cli.main(shlex.split(custom_plan["steps"][1]["command"])[1:]), 0)
            stub = doctor.DoctorReport("code-mower.yml", str(custom_catalog), None, ())
            with chdir(tmp), mock.patch.object(doctor, "run_doctor", return_value=stub) as run_mock, redirect_stdout(io.StringIO()):
                self.assertEqual(doctor.main(shlex.split(custom_plan["steps"][2]["command"])[2:]), 0)
                self.assertEqual(doctor.main(shlex.split(devin_step["command"])[2:]), 0)
            self.assertEqual(run_mock.call_args.kwargs["profile"], "recommended")
            self.assertEqual(str(run_mock.call_args.kwargs["provider_templates_path"]), str(custom_catalog))
        plan = next_steps.build_next_steps(
            self.templates, repo="team/project", config_path=str(STARTER)
        )
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(shlex.split(plan["steps"][0]["command"])[1:]), 0)
            self.assertEqual(cli.main(shlex.split(plan["steps"][1]["command"])[1:]), 0)

    def test_custom_catalog_reusing_starter_profile_name_omits_profile_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_catalog = Path(tmp) / "custom-providers.yml"
            prefix = CATALOG.read_text(encoding="utf-8").split("\nprofiles:\n", 1)[0]
            custom_catalog.write_text(
                prefix
                + "\nprofiles:\n"
                + "  recommended:\n"
                + "    lanes:\n"
                + "      - gitar\n"
                + "      - devin_cli\n"
                + "  saas_research:\n"
                + "    lanes:\n"
                + "      - gitar\n"
                + "      - devin_cli\n",
                encoding="utf-8",
            )
            custom_templates = package.load_provider_templates(custom_catalog)
            for profile in ("recommended", "saas_research"):
                with self.subTest(profile=profile):
                    plan = next_steps.build_next_steps(
                        custom_templates,
                        profile=profile,
                        repo="team/project",
                        provider_templates_path=str(custom_catalog),
                    )
                    doctor_step = next(s for s in plan["steps"] if s["id"] == "doctor-easy")
                    devin_step = next(s for s in plan["steps"] if s["id"] == "devin-readiness")
                    self.assertNotIn("--profile", doctor_step["command"])
                    self.assertIn("--packaged-starter", doctor_step["command"])
                    self.assertIn(profile, doctor_step["why"])
                    self.assertNotIn("--profile", devin_step["command"])
                    self.assertIn("--packaged-starter", devin_step["command"])
                    self.assertIn("--adoption", devin_step["command"])
                    self.assertIn(profile, devin_step["why"])
            matching_plan = next_steps.build_next_steps(
                self.templates,
                profile="saas_research",
                repo="team/project",
                provider_templates_path=str(CATALOG),
            )
            matching_doctor = next(s for s in matching_plan["steps"] if s["id"] == "doctor-easy")
            self.assertNotIn("--profile", matching_doctor["command"])
            minimal_catalog = Path(tmp) / package.DEFAULT_PROVIDER_TEMPLATES
            minimal_catalog.write_text(
                "version: 1\nprovider_templates:\n"
                "  devin_cli:\n    provider: devin_cli\n    product: devin\n    transport: devin_cli\n    driver: local_cli\n"
                "profiles:\n  recommended:\n    lanes:\n      - devin_cli\n",
                encoding="utf-8",
            )
            minimal_plan = next_steps.build_next_steps(
                package.load_provider_templates(minimal_catalog),
                profile="recommended",
                repo="team/project",
                provider_templates_path=str(minimal_catalog),
            )
            for step_id in ("doctor-easy", "devin-readiness"):
                cmd = next(s for s in minimal_plan["steps"] if s["id"] == step_id)["command"]
                self.assertNotIn("--profile", cmd)
                self.assertNotIn("--provider-templates", cmd)
                self.assertIn("--packaged-starter", cmd)
                stub = doctor.DoctorReport("code-mower.example.yml", str(CATALOG), "recommended", ())
                with chdir(tmp), mock.patch.object(doctor, "run_doctor", return_value=stub) as run_mock, redirect_stdout(io.StringIO()):
                    self.assertEqual(doctor.main(shlex.split(cmd)[2:]), 0)
                self.assertNotEqual(run_mock.call_args.kwargs["provider_templates_path"].resolve(), minimal_catalog.resolve())
            devin_cmd = next(s for s in minimal_plan["steps"] if s["id"] == "devin-readiness")["command"]
            with chdir(tmp), \
                 mock.patch("code_mower.doctor_checks.runner.check_github_setup", return_value=[]), \
                 mock.patch("code_mower.doctor_checks.runner.check_adoption_campaign_readiness", return_value=[]), \
                 mock.patch("code_mower.doctor_checks.runner.check_jira_tracker_readiness", return_value=[]), \
                 mock.patch("code_mower.doctor_checks.runner._global_runtime_checks", return_value=[]), \
                 mock.patch("code_mower.doctor_checks.runner.check_lane_runtime", return_value=[]), \
                 redirect_stdout(io.StringIO()) as devin_out:
                doctor.main(shlex.split(devin_cmd)[2:])
            devin_checks = {c["name"]: c for c in json.loads(devin_out.getvalue())["checks"]}
            for name in ("provider.devin.selection", "provider.devin.postures"):
                self.assertNotIn("--set-transport", devin_checks[name]["remediation"])
                self.assertNotIn("code-mower init", devin_checks[name]["remediation"])

    def test_generated_devin_readiness_command_succeeds_in_policy_v2_repo(self) -> None:
        devin_templates = copy.deepcopy(self.templates)
        devin_templates["profiles"]["recommended"]["lanes"].append("devin_cli")
        plan = next_steps.build_next_steps(devin_templates, repo="team/project")
        devin_step = next(s for s in plan["steps"] if s["id"] == "devin-readiness")
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            policy = Path(".code-mower/policy.yml")
            policy.parent.mkdir()
            policy.write_text("version: 2\npreset: team\ngate_publisher: cloud_app\n", encoding="utf-8")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = doctor.main(shlex.split(devin_step["command"])[2:])
            self.assertEqual(rc, 0)
            checks = {c["name"]: c for c in json.loads(out.getvalue())["checks"]}
            self.assertEqual(checks["config.validate"]["status"], "pass")
            self.assertEqual(checks["provider.devin.selection"]["status"], "skip")
            self.assertIn("provider.devin.postures", checks)


if __name__ == "__main__":
    unittest.main()
