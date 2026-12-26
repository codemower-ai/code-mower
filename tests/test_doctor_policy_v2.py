import io
import json
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from code_mower import doctor, doctor_checks

CHECK = "policy.v2_zero_workflow"


class DoctorPolicyV2Tests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.policy = Path(".code-mower/policy.yml")
        self.policy.parent.mkdir()
        self.policy.write_text("version: 2\npreset: team\ngate_publisher: cloud_app\n")
        self.workflows = Path(".github/workflows")
        self.workflows.parent.mkdir()

    def checks(self, *args, expected=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(doctor.main([*args, "--json"]), expected)
        return {check["name"]: check for check in json.loads(out.getvalue())["checks"]}

    def test_unsupported_flags_fail_closed(self):
        for flags, expected_names in (
            (["--cloud"], ["--cloud"]),
            (["--github", "--cloud"], ["--cloud"]),
            (["--runner"], ["--runner"]),
            (["--campaign"], ["--campaign"]),
            (["--provider-profile", ""], ["--provider-profile"]),
        ):
            check = self.checks(*flags, expected=1)[CHECK]
            self.assertEqual(check["status"], "fail")
            self.assertEqual(check["detail"], {"config_format": "policy_v2", "unsupported_flags": expected_names})

    def test_policy_outside_repo_fails_closed(self):
        report = doctor_checks.run_policy_v2_doctor(
            policy_path=self.policy.absolute(), repo_root=self.workflows.parent, provider_templates_path=Path("providers.yml"),
        )
        self.assertEqual(report.status, "fail")
        self.assertIn("policy path escapes repository root", report.checks[0].message)

    def test_auto_discovery_without_workflows(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(doctor.main([]), 0)
        self.assertIn(f"PASS {CHECK}", out.getvalue())
        checks = self.checks("--easy", "--strict")
        self.assertEqual(list(checks), ["config.validate", CHECK, "config.audit_limits"])
        detail = checks[CHECK]["detail"]
        self.assertEqual((checks[CHECK]["status"], detail["gate_publisher"], detail["preset"]), ("pass", "cloud_app", "team"))
        self.assertEqual(detail["obsolete_workflows"], [])
        self.assertIs(detail["zero_workflow_clean"], True)
        self.assertNotIn("budget_usd", detail["budgets"])

    def test_only_cloud_warns_for_obsolete_workflows(self):
        (self.workflows / "weekly-status.yml").mkdir(parents=True)
        (self.workflows / "ci.yml").touch()
        (self.workflows / "code-mower-gate.yml").touch()
        (self.workflows / "Claude-clear-stale.YAML").symlink_to("missing")
        check = self.checks()[CHECK]
        self.assertEqual(check["status"], "warn")
        self.assertIn("Remove", check["remediation"])
        self.assertIs(check["detail"]["zero_workflow_clean"], False)
        obsolete = [".github/workflows/Claude-clear-stale.YAML", ".github/workflows/code-mower-gate.yml"]
        self.assertEqual(check["detail"]["obsolete_workflows"], obsolete)
        self.assertEqual(self.checks("--strict", expected=1)[CHECK], check)
        self.policy.write_text('version: 2\ngate_publisher: github_actions\nbudgets: {max_budget_usd: "1.25"}\n')
        check = self.checks("--strict")[CHECK]
        self.assertEqual((check["status"], check["detail"]["gate_publisher"]), ("pass", "github_actions"))
        self.assertIsNone(check["detail"]["zero_workflow_clean"])
        self.assertEqual(check["detail"]["budgets"]["budget_usd"], "1.25")

    def test_symlinked_workflows_warn_even_for_explicit_policy_outside_cwd(self):
        self.workflows.symlink_to(self.policy.parent.absolute(), target_is_directory=True)
        with chdir(self.policy.parent):
            check = self.checks("--config", "../.code-mower/policy.yml")[CHECK]
        self.assertEqual(check["status"], "warn")
        self.assertIs(check["detail"]["zero_workflow_clean"], False)
        self.assertIn("symlinked", check["detail"]["scan_error"])

    def test_invalid_policy_is_a_structured_failure(self):
        self.policy.write_text("version: 2\ngate_publisher: unsupported\n")
        check, = self.checks(expected=1).values()
        self.assertEqual((check["name"], check["status"]), (CHECK, "fail"))
        self.assertEqual(check["detail"], {"config_format": "policy_v2", "valid": False})

    def test_policy_symlinks_fail_closed(self):
        self.policy.parent.rename("real")
        self.policy.parent.symlink_to("real", target_is_directory=True)
        self.assertEqual(self.checks("--config", str(self.policy), expected=1)[CHECK]["status"], "fail")
        self.policy.parent.unlink()
        self.policy.parent.mkdir()
        for target in ("../real/policy.yml", "policy.yml"):
            self.policy.symlink_to(target)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(doctor.main(["--easy"]), 1)
            self.assertEqual(self.checks(str(self.policy), expected=1)[CHECK]["status"], "fail")
            self.policy.unlink()

    def test_ambiguity_and_explicit_config_selection(self):
        legacy = "code-mower.yml"
        Path(legacy).write_text("version: 1\nproject:\n  name: sample\n  state_dir: .cache\nrepositories: []\nlanes: {}\n")
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(doctor.main([]), 1)
        self.assertIn("ambiguous", err.getvalue())
        with patch("code_mower.doctor_checks.runner._global_runtime_checks", return_value=[]):
            checks = self.checks("--config", legacy)
            self.assertIn("doctor.plan", checks)
            self.assertEqual(checks, self.checks(legacy))
        self.assertEqual(self.checks("--config", str(self.policy))[CHECK]["status"], "pass")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            doctor.main([legacy, "--config", str(self.policy)])
        self.assertEqual(error.exception.code, 2)

    def test_unreadable_workflows_and_cross_repo_publisher_fail_closed(self):
        from code_mower.doctor_checks import github as gh_mod, github_repo

        self.workflows.mkdir(exist_ok=True)
        with patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            self.assertEqual(github_repo._reusable_caller_gate_publishers(Path.cwd()), (frozenset({"__unresolved__"}), False, False))
            self.assertEqual(gh_mod._resolve_effective_gate_publisher("/usr/bin/gh", "acme/demo", {"gate": {"publisher": "cloud_app"}}, Path.cwd(), 1), "__unresolved__")
            with patch("code_mower.doctor_checks.github_repo._github_api_list", side_effect=[([], {}), ([], {})]):
                chk = github_repo.check_gate_dual_writer(gh_path="/usr/bin/gh", slug="acme/demo", default_branch="main", config={"gate": {"publisher": "cloud_app"}}, http_timeout=1, repo_root=Path.cwd())
            self.assertEqual(chk.status, "warn")
        (self.workflows / "bad-utf8.yml").write_bytes(b"\xff\xfe")
        self.assertEqual(github_repo._reusable_caller_gate_publishers(Path.cwd()), (frozenset({"__unresolved__"}), False, False))
        (self.workflows / "bad-utf8.yml").unlink()
        (self.workflows / "link.yml").symlink_to("missing.yml")
        self.assertEqual(github_repo._reusable_caller_gate_publishers(Path.cwd()), (frozenset({"__unresolved__"}), False, False))
        (self.workflows / "gate-a.yml").write_text("jobs:\n  g:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14.0\n    with:\n      gate_publisher: cloud_app\n")
        (self.workflows / "gate-b.yml").write_text("jobs:\n  g:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14.0\n    with:\n      gate_publisher: actions\n")
        self.assertEqual(github_repo.check_gate_dual_writer(gh_path="/usr/bin/gh", slug="acme/demo", default_branch="main", config={}, http_timeout=1, repo_root=Path.cwd()).status, "fail")
        (self.workflows / "gate-a.yml").unlink(); (self.workflows / "gate-b.yml").unlink()  # noqa: E702
        (self.workflows / "code-mower-gate.yml").write_text("name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n")
        with patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=(None, {"http_status": 404})):
            self.assertEqual(github_repo.check_gate_dual_writer(gh_path="/usr/bin/gh", slug="acme/demo", default_branch="main", config={"gate": {"publisher": "cloud_app"}}, http_timeout=1, repo_root=Path.cwd()).status, "fail")
        (self.workflows / "code-mower-gate.yml").unlink()
        (self.workflows / "gate-cloud.yml").write_text("jobs:\n  g:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14.0\n    with:\n      gate_publisher: cloud_app\n")
        sha1 = "a" * 40
        act_status = [{"context": "code-mower/gate", "creator": {"login": "code-mower-actions-gate[bot]", "type": "Bot"}}]
        with patch("code_mower.doctor_checks.github_repo._github_api_list", side_effect=[([{"state": "open", "head": {"sha": sha1}}], {}), (act_status, {})]):
            mm = github_repo.check_gate_dual_writer(gh_path="/usr/bin/gh", slug="acme/demo", default_branch="main", config={}, http_timeout=1, repo_root=Path.cwd())
        self.assertEqual((mm.status, mm.detail["publisher_mismatch"]), ("fail", True))
        with patch("code_mower.doctor_checks.github_repo._github_api_list", side_effect=[([{"state": "open", "head": {"sha": sha1}}], {}), ([], {})]):
            inact = github_repo.check_gate_dual_writer(gh_path="/usr/bin/gh", slug="acme/demo", default_branch="main", config={}, http_timeout=1, repo_root=Path.cwd())
        self.assertEqual((inact.status, inact.detail["cloud_gate_active"]), ("fail", False))
        (self.workflows / "gate-cloud.yml").write_text("jobs:\n  g:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14.0\n    with:\n      gate_publisher: __unresolved__\n")
        (self.workflows / "link.yml").unlink()
        self.assertEqual(github_repo.check_gate_dual_writer(gh_path="/usr/bin/gh", slug="acme/demo", default_branch="main", config={}, http_timeout=1, repo_root=Path.cwd()).status, "fail")
        (self.workflows / "gate-cloud.yml").unlink()
        with patch("code_mower.doctor_checks.github_repo._github_api_list", side_effect=[([], {}), ([], {})]):
            cross_chk = github_repo.check_gate_dual_writer(gh_path="/usr/bin/gh", slug="other/repo", default_branch="main", config={}, http_timeout=1, repo_root=None, unknown_gate_publisher=True)
        self.assertEqual(cross_chk.status, "warn")

    def test_devin_flag_supported_in_policy_v2(self):
        for flags in (
            ("--devin", "--repo", "acme/demo"),
            ("--profile", "recommended", "--devin", "--repo", "acme/demo", "--strict"),
        ):
            checks = self.checks(*flags)
            self.assertEqual(checks["config.validate"]["status"], "pass")
            self.assertEqual(checks[CHECK]["status"], "pass")
            self.assertEqual(checks["provider.devin.selection"]["status"], "skip")
            self.assertEqual(checks["provider.devin.selection"]["detail"]["posture"], "unavailable")
            self.assertEqual(checks["provider.devin.postures"]["status"], "skip")
            for name in ("provider.devin.selection", "provider.devin.postures"):
                rem = checks[name]["remediation"]
                self.assertNotIn("--set-transport", rem)
                self.assertNotIn("code-mower init", rem)
                self.assertIn(".code-mower/policy.yml", rem)
            postures = checks["provider.devin.postures"]
            self.assertIn(".code-mower/policy.yml", postures["message"])
            self.assertEqual(postures["detail"]["schema"], "code_mower.devinReadiness.v1")
            self.assertEqual(postures["detail"]["postures"], ["local_cli", "hosted_api", "unavailable"])
            self.assertEqual(len(postures["detail"]["next_actions"]), 3)
            self.assertNotIn("select devin-cli for this configuration", json.dumps(postures["detail"]))
        with chdir(self.policy.parent):
            sub_checks = self.checks("--config", "../.code-mower/policy.yml", "--devin", "--repo", "acme/demo")
        self.assertEqual(sub_checks["provider.devin.selection"]["status"], "skip")
