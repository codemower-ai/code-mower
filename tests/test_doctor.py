import base64
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from code_mower import config as code_mower_config, doctor
from code_mower.doctor_checks.adoption import config_with_repository_target
from code_mower.doctor_checks.github import check_github_setup
from code_mower.doctor_checks.github_api import _github_api_patch_json, _github_api_payload, _github_api_put_json
from code_mower.doctor_checks.github_branch import (
    ANY_SOURCE_PATCH_APP_ID,
    GITHUB_ACTIONS_APP_ID,
    build_required_status_checks_patch,
    build_stage1_branch_protection_put,
    check_branch_protection,
    discover_passing_ci_checks,
    validate_gate_app_id,
)
from code_mower.doctor_checks.github_human_token import (
    check_human_automation_token,
    probe_github_app_secrets,
)
from code_mower.doctor_checks.github_repo import GitHubRepoMetadata, check_commit_statuses_read, check_gate_dual_writer
from code_mower.doctor_checks.github_trusted_authors import check_trusted_bot_authors_human_owner
from code_mower.doctor_checks.output import render_doctor_summary, render_doctor_text
from code_mower.doctor_checks.share_safe import doctor_report_payload, share_safe_doctor_report


class DoctorBranchProtectionOnboardingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.args = dict(gh_path="gh", slug="owner/repo", default_branch="main", http_timeout=1, repo_root=self.root)
        branch = "code_mower.doctor_checks.github_branch."
        self.get = self.enterContext(mock.patch(branch + "_github_api_json", return_value=(None, {"http_status": 404})))
        self.listing = self.enterContext(mock.patch(branch + "_github_api_list", return_value=([], {})))
        self.put = self.enterContext(mock.patch(branch + "_github_api_put_json"))
        self.patch = self.enterContext(mock.patch(branch + "_github_api_patch_json"))

    def test_fix_infers_origin_without_retargeting_scoped_policy(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin", "https://github.com/owner/repo.git"], check=True)
        self.enterContext(mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="gh"))
        self.enterContext(mock.patch("code_mower.doctor_checks.runner._global_runtime_checks", return_value=[]))
        self.enterContext(mock.patch("code_mower.doctor_checks.github_api._github_api_payload", return_value=({}, {})))
        path = self.root / "code-mower.yml"
        base = "version: 1\nproject:\n  name: sample\n  state_dir: .cache\nlanes: {}\n"
        for policy in ("", "branch_protection:\n  enabled: true\n  strict: true\n"):
            path.write_text(base + policy, encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out:
                doctor.main([str(path), "--fix-branch-protection", "--dry-run", "--json"])
            checks = {c["name"]: c for c in json.loads(out.getvalue())["checks"]}
            self.assertEqual(checks["config.validate"]["status"], "pass")
            if not policy:
                self.assertEqual(checks["doctor.repo"]["detail"], {"repo": "owner/repo", "source": "git_remote"})
            detail = checks["github.branch_protection"]["detail"]
            self.assertEqual((detail["repo"], detail["discovery_source"]), ("owner/repo", "zero_ci_workflows"))
            self.assertEqual(detail["planned_put"]["required_status_checks"]["strict"], bool(policy))
            self.assertEqual(path.read_text(encoding="utf-8"), base + policy)
        self.put.assert_not_called()

    def test_unresolved_origin_aborts_before_metadata(self) -> None:
        self.enterContext(mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="gh"))
        with mock.patch("code_mower.doctor_checks.github.check_repo_metadata") as metadata:
            for slug in ("", "Owner/Example", "owner/TODO_repo"):
                result = check_github_setup(config={}, lanes=[], http_timeout=1, checkout_repo_slug=slug, fix_branch_protection=True)[-1]
                self.assertEqual((result.name, result.status), ("github.repositories", "fail"))
                self.assertEqual(result.detail, {"fix_aborted": True, "reason": "repo_slug_unresolved"})
                self.assertIn("--repo OWNER/REPO", result.remediation)
            metadata.assert_not_called()

    def test_insufficient_history_uses_only_unconditional_local_checks(self) -> None:
        workflows = self.root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        job = "jobs:\n  test:\n    steps:\n      - run: pytest\n"
        (workflows / "dispatch-lanes.yaml").write_text("on: pull_request\n" + job)
        (workflows / "docs.yml").write_text("on:\n  pull_request:\n    paths: [docs/**]\n" + job)
        (workflows / "matrix.yml").write_text("on: pull_request\n" + job.replace("  test:", "  test:\n    strategy: {matrix: {os: [linux, mac]}}"))
        ci = workflows / "ci.yml"
        ci.write_text("on: [pull_request]\n" + job.replace("  test:", "  test:\n    name: Unit tests"))
        preview = check_branch_protection(**self.args, fix_branch_protection=True, dry_run=True)
        self.assertEqual(preview.detail["discovery_source"], "local_workflows")
        self.assertEqual(preview.detail["planned_put"]["required_status_checks"]["checks"],
                         [{"context": "Unit tests", "app_id": GITHUB_ACTIONS_APP_ID}])
        (workflows / "docs.yml").unlink()
        (workflows / "matrix.yml").unlink()
        for content in ("on: pull_request\n" + job.replace("  test:", "  test:\n    if: false"), "jobs: ["):
            ci.write_text(content)
            blocked = check_branch_protection(**self.args, fix_branch_protection=True)
            self.assertEqual((blocked.status, blocked.detail["reason"]), ("fail", "no_passing_ci_checks_discovered"))
        ci.unlink()
        ci.symlink_to(workflows / "dispatch-lanes.yaml")
        self.assertTrue(discover_passing_ci_checks(**self.args)[1]["local_pr_workflows_present"])
        self.put.assert_not_called()

    def test_zero_ci_baseline_and_gate_promotion(self) -> None:
        gate = "code-mower/gate"
        args = dict(self.args, required_status_context=gate, branch_protection_config=code_mower_config.BranchProtectionConfig(
            enabled=True, strict=True, required_approvals=1))
        baseline = {"required_status_checks": {"strict": True, "checks": []}, "allow_force_pushes": {"enabled": False},
                    "allow_deletions": {"enabled": False}, "required_pull_request_reviews": {"required_approving_review_count": 1}}
        self.put.return_value = (baseline, {})
        applied = check_branch_protection(**args, fix_branch_protection=True)
        self.assertIn("baseline protection (0 CI checks)", applied.message)
        payload = self.put.call_args.kwargs["payload"]
        self.assertEqual(payload["required_status_checks"], {"strict": True, "checks": []})
        self.assertEqual(payload["required_pull_request_reviews"]["required_approving_review_count"], 1)
        self.assertEqual((payload["allow_force_pushes"], payload["allow_deletions"]), (False, False))
        self.get.return_value = (baseline, {})
        active = check_branch_protection(**args, fix_branch_protection=True, branch_protection_stage="ci")
        waiting = check_branch_protection(**args, fix_branch_protection=True)
        readonly = check_branch_protection(**args)
        self.assertEqual((waiting.status, waiting.detail["reason"]), ("fail", "gate_not_yet_passed"))
        for check in (applied, active, waiting, readonly):
            self.assertEqual((check.detail["next_stage"], check.detail["stage2_ready"]), ("gate", False))
            for hint in ("code-mower smoke", "open a PR", gate, "code-mower doctor --fix-branch-protection", "lock Stage 2"):
                self.assertIn(hint, check.remediation)
        self.patch.assert_not_called()
        pr = {"head": {"sha": "a" * 40}, "base": {"ref": "main"}}
        status = {"context": gate, "state": "success", "creator": {"login": "github-actions[bot]"}}
        self.listing.side_effect = [([], {}), ([pr], {}), ([status], {}), ([], {})]
        self.patch.return_value = ({"strict": True, "checks": [{"context": gate, "app_id": None}]}, {})
        locked = check_branch_protection(**args, fix_branch_protection=True, gate_publisher="actions")
        self.assertEqual((locked.status, locked.detail["gate_verified_sha"]), ("pass", "a" * 40))
        self.assertEqual(self.patch.call_args.kwargs["payload"], {"strict": True, "checks": [{"context": gate, "app_id": -1}]})


class DoctorGitHubAppAndAuthorChecksTests(unittest.TestCase):
    def test_branch_protection_15368_fails_hard_when_explicit_app_configured(self) -> None:
        payload = {"required_status_checks": {"strict": True, "checks": [{"context": "ci", "app_id": 15368}, {"context": "code-mower/gate", "app_id": 15368}]}}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(payload, {})):
            fail_check = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, github_app_configured=True)
            todo_check = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, github_app_configured=False, github_app_secrets_present=True)
        self.assertEqual((fail_check.status, fail_check.detail["promotion_todo"], fail_check.detail["github_app_deadlock"]), ("fail", False, True))
        self.assertIn("--fix-branch-protection", str(fail_check.remediation))
        self.assertEqual((todo_check.status, todo_check.detail["promotion_todo"], todo_check.detail["github_app_secrets_present"]), ("warn", True, True))
        self.assertIn("--fix-branch-protection", str(todo_check.remediation))

    def test_branch_protection_passes_for_null_and_matching_gate_app_id(self) -> None:
        self.enterContext(mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=([], {})))
        for app_id, gate_app_id in ((None, None), (2990123, 2990123)):
            payload = {"required_status_checks": {"checks": [{"context": "code-mower/gate", "app_id": app_id}]}}
            with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(payload, {})):
                check = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, github_app_configured=True, gate_app_id=gate_app_id)
            self.assertEqual(check.status, "pass")
        legacy = {"required_status_checks": {"strict": True, "contexts": ["code-mower/gate"]}}
        with (
            mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(legacy, {})),
            mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json", return_value=({"strict": True, "checks": [{"context": "code-mower/gate", "app_id": 2990123}]}, {})) as patch_mock,
        ):
            mismatch = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=False, gate_app_id=2990123)
            self.assertEqual(mismatch.status, "fail")
            self.assertIn("Any source instead of GitHub App 2990123", mismatch.message)
            self.assertIn("--fix-branch-protection --gate-app-id 2990123", str(mismatch.remediation))
            fixed = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, gate_app_id=2990123, fix_branch_protection=True)
        patch_mock.assert_called_once_with("/usr/bin/gh", "repos/owner/repo/branches/main/protection/required_status_checks", payload={"strict": True, "checks": [{"context": "code-mower/gate", "app_id": 2990123}]}, http_timeout=1)
        self.assertEqual((fixed.status, fixed.detail["fixed"]), ("pass", True))

    def test_fix_branch_protection_dry_run_patch_verify_and_fail_closed_cases(self) -> None:
        self.enterContext(mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=([], {})))
        payload = {"required_status_checks": {"strict": True, "contexts": ["ci", "legacy-ctx"], "checks": [{"context": "ci", "app_id": 15368}, {"context": "ci/test", "app_id": 15368}, {"context": "ci/test", "app_id": 2990123}, {"context": "existing-any", "app_id": None}, {"context": "code-mower/gate", "app_id": 15368}]}}
        expected_patch = {"strict": True, "checks": [{"context": "ci", "app_id": 15368}, {"context": "ci/test", "app_id": 15368}, {"context": "ci/test", "app_id": 2990123}, {"context": "existing-any", "app_id": ANY_SOURCE_PATCH_APP_ID}, {"context": "code-mower/gate", "app_id": ANY_SOURCE_PATCH_APP_ID}, {"context": "legacy-ctx", "app_id": ANY_SOURCE_PATCH_APP_ID}]}
        verified_resp = {"strict": True, "checks": [{"context": "ci", "app_id": 15368}, {"context": "ci/test", "app_id": 15368}, {"context": "ci/test", "app_id": 2990123}, {"context": "existing-any", "app_id": None}, {"context": "code-mower/gate", "app_id": None}, {"context": "legacy-ctx", "app_id": None}]}
        self.assertEqual(build_required_status_checks_patch(payload["required_status_checks"], required_status_context="code-mower/gate"), expected_patch)
        with (
            mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(payload, {})),
            mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json", return_value=(verified_resp, {})) as patch_mock,
        ):
            preview = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, github_app_configured=True, fix_branch_protection=True, dry_run=True)
            patch_mock.assert_not_called()
            self.assertEqual((preview.status, preview.detail["planned_patch"]), ("fail", expected_patch))
            report = doctor.DoctorReport(config_path="code-mower.yml", provider_templates_path="providers.yml", profile="recommended", checks=(preview,))
            for rendered in (render_doctor_text(report), render_doctor_summary(report)):
                self.assertIn('"app_id": -1', rendered)
            applied = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, github_app_configured=True, fix_branch_protection=True)
        patch_mock.assert_called_once_with("/usr/bin/gh", "repos/owner/repo/branches/main/protection/required_status_checks", payload=expected_patch, http_timeout=1)
        self.assertEqual((applied.status, applied.detail["fixed"]), ("pass", True))
        # Fail closed when inspection fails, context is absent, or post-PATCH strict/checks drift.
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(None, {"http_status": 403})):
            inspect_fail = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", fix_branch_protection=True)
        self.assertEqual((inspect_fail.status, inspect_fail.detail["fix_aborted"]), ("fail", True))
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"checks": [{"context": "code-mower/gate", "app_id": 15368}]}}, {})), mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json") as strict_patch_mock:
            missing_strict = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, fix_branch_protection=True)
        strict_patch_mock.assert_not_called()
        self.assertEqual((missing_strict.status, missing_strict.detail["fix_aborted"], missing_strict.detail["reason"]), ("fail", True, "strict_mode_unknown"))
        with self.assertRaises(ValueError):
            build_required_status_checks_patch({"checks": [{"context": "code-mower/gate", "app_id": 15368}]}, required_status_context="code-mower/gate")
        # Direct public calls to check_branch_protection / build_required_status_checks_patch reject invalid gate_app_id without PATCH or echoing raw values.
        fake_secret = "not-an-app-id-sensitive-marker"
        parsed_none, secret_err = validate_gate_app_id(fake_secret, label="owner_surface.gate_app_id", allow_numeric_string=True)
        self.assertIsNone(parsed_none)
        self.assertIsNotNone(secret_err)
        self.assertNotIn(fake_secret, str(secret_err))
        for bad_app_id in (GITHUB_ACTIONS_APP_ID, 0, -1, True, fake_secret):
            with self.assertRaises(ValueError) as bad_patch_err:
                build_required_status_checks_patch({"strict": True, "checks": [{"context": "code-mower/gate", "app_id": None}]}, required_status_context="code-mower/gate", target_app_id=bad_app_id)
            self.assertNotIn(fake_secret, str(bad_patch_err.exception))
            with (
                mock.patch("code_mower.doctor_checks.github_branch._github_api_json") as bp_get_mock,
                mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json") as bp_patch_mock,
            ):
                bad_bp = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", gate_app_id=bad_app_id, fix_branch_protection=True)
            bp_get_mock.assert_not_called()
            bp_patch_mock.assert_not_called()
            self.assertEqual((bad_bp.status, bad_bp.detail["invalid_gate_app_id"], bad_bp.detail["fix_aborted"]), ("fail", True, True))
            self.assertNotIn(fake_secret, str(bad_bp.as_dict()))
        # Direct callers passing fix_branch_protection=True or gate_app_id without required_status_context default to code-mower/gate.
        default_ctx_payload = {"required_status_checks": {"strict": True, "checks": [{"context": "code-mower/gate", "app_id": 15368}]}}
        with (
            mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(default_ctx_payload, {})),
            mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json", return_value=({"strict": True, "checks": [{"context": "code-mower/gate", "app_id": None}]}, {})) as default_patch_mock,
        ):
            app_only = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context=None, adoption=True, gate_app_id=99999)
            fix_only = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context=None, fix_branch_protection=True)
        self.assertEqual((app_only.status, app_only.detail["required_status_context"], app_only.detail["github_app_configured"], app_only.detail["github_app_deadlock"]), ("fail", "code-mower/gate", True, True))
        default_patch_mock.assert_called_once()
        self.assertEqual((fix_only.status, fix_only.detail["fixed"], fix_only.detail["required_status_context"]), ("pass", True, "code-mower/gate"))
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"strict": True, "contexts": ["ci"]}}, {})), mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=([], {})):
            absent_fail = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, fix_branch_protection=True)
            absent_app = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, gate_app_id=6160505)
        self.assertEqual((absent_fail.status, absent_fail.detail["fix_aborted"]), ("fail", True))
        self.assertIn("GitHub App 6160505 (`app_id: 6160505`)", str(absent_app.remediation))
        self.assertNotIn("Any source", str(absent_app.remediation))
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"strict": True, "checks": [{"context": "code-mower/gate", "app_id": 999999}]}}, {})):
            non_actions_preview = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, gate_app_id=6160505, fix_branch_protection=True, dry_run=True)
        self.assertEqual((non_actions_preview.status, non_actions_preview.detail["owner_action"]), ("warn", True))
        concise_out = render_doctor_summary(doctor.DoctorReport(config_path="code-mower.yml", provider_templates_path="providers.yml", profile="recommended", checks=(non_actions_preview,)))
        self.assertIn('"app_id": 6160505', concise_out)
        # Share-safe CLI and JSON rendering preserve exact PATCH endpoint (even with dotted repo/branch) and multi-slash contexts like ci/linux/test while still redacting explicit, hidden-dir, and filename-shaped local paths.
        multi_slash = {"required_status_checks": {"strict": True, "checks": [{"context": "ci/linux/test", "app_id": 15368}, {"context": "leak /home/runner/work/secret file:///tmp/x .venv/bin/python src/internal/settings.py", "app_id": 15368}, {"context": "code-mower/gate", "app_id": 15368}]}}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(multi_slash, {})):
            dry_multi = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo.js", default_branch="release-1.0", http_timeout=1, required_status_context="code-mower/gate", adoption=True, fix_branch_protection=True, dry_run=True)
        dry_report = doctor.DoctorReport(config_path="/private/checkout/code-mower.yml", provider_templates_path="/private/providers.yml", profile="recommended", checks=(dry_multi,))
        safe_report = share_safe_doctor_report(dry_report)
        safe_payload = doctor_report_payload(dry_report, include_local_paths=False)
        endpoint = "repos/owner/repo.js/branches/release-1.0/protection/required_status_checks"
        self.assertEqual(safe_payload["config_path"], "[local path hidden]")
        self.assertEqual(safe_payload["checks"][0]["detail"]["patch_endpoint"], endpoint)
        self.assertEqual(safe_payload["checks"][0]["detail"]["planned_patch"]["checks"][0]["context"], "ci/linux/test")
        for leaked in ("/home/runner/work/secret", "file:///tmp/x", ".venv/bin/python", "src/internal/settings.py"):
            self.assertNotIn(leaked, str(safe_payload))
        for rendered in (render_doctor_summary(safe_report), render_doctor_text(safe_report)):
            self.assertIn(endpoint, rendered)
            self.assertIn('"context": "ci/linux/test"', rendered)
            for leaked in ("/home/runner/work/secret", "file:///tmp/x", ".venv/bin/python", "src/internal/settings.py"):
                self.assertNotIn(leaked, rendered)
            self.assertNotIn("[local path hidden] to rebind", rendered)
        buf = io.StringIO()
        with mock.patch("code_mower.doctor.run_doctor", return_value=dry_report), redirect_stdout(buf):
            rc = doctor.main(["--adoption", "--packaged-starter", "--repo", "owner/repo", "--fix-branch-protection", "--dry-run"])
        self.assertEqual(rc, 0)
        cli_out = buf.getvalue()
        self.assertIn(endpoint, cli_out)
        self.assertIn('"context": "ci/linux/test"', cli_out)
        for bad_resp in (
            {"strict": True, "checks": [{"context": "code-mower/gate", "app_id": 15368}]},
            {"strict": False, "checks": verified_resp["checks"]},
            {"strict": True, "checks": [{"context": "code-mower/gate", "app_id": None}]},
        ):
            with (
                mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(payload, {})),
                mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json", return_value=(bad_resp, {})),
            ):
                unverified = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, github_app_configured=True, fix_branch_protection=True)
            self.assertEqual((unverified.status, unverified.detail["verified"]), ("fail", False))

    def test_github_api_patch_json_uses_shell_false_and_stdin_json(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout='{"strict": true}', stderr="")
        with mock.patch("code_mower.doctor_checks.github_api.subprocess.run", return_value=completed) as run_mock:
            parsed, detail = _github_api_patch_json("/usr/bin/gh", "repos/owner/repo/branches/main/protection/required_status_checks", payload={"strict": True, "checks": [{"context": "code-mower/gate", "app_id": -1}]}, http_timeout=5)
        self.assertEqual((parsed, detail["method"]), ({"strict": True}, "PATCH"))
        self.assertEqual(run_mock.call_args.args[0], ["/usr/bin/gh", "api", "-X", "PATCH", "repos/owner/repo/branches/main/protection/required_status_checks", "--input", "-"])
        self.assertNotIn("shell", run_mock.call_args.kwargs)
        self.assertEqual(json.loads(run_mock.call_args.kwargs["input"])["checks"][0]["app_id"], -1)

    def test_github_app_secrets_preserve_required_token_checks_and_suppress_unrequired_nag(self) -> None:
        with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[({"name": "CODE_MOWER_APP_ID"}, {}), ({"name": "CODE_MOWER_APP_PRIVATE_KEY"}, {})]):
            self.assertEqual(probe_github_app_secrets(gh_path="/usr/bin/gh", slug="owner/repo", http_timeout=1), {"app_id_present": True, "private_key_present": True, "configured": True})
        req_lanes = [("codex", {"type": "audit", "driver": "local_cli", "trigger_policy": "label", "token_env": ["DISPATCH_TOKEN"]})]
        cfg = {"owner_surface": {"dispatch_token_env": "DISPATCH_TOKEN"}}
        with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
            strict_req = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=req_lanes, http_timeout=1, adoption=False, github_app_secrets_present=True)
            adopt_req = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=req_lanes, http_timeout=1, adoption=True, github_app_secrets_present=True)
        self.assertEqual((strict_req.status, strict_req.detail["owner_action"], strict_req.detail["github_app_configured"]), ("fail", False, True))
        self.assertEqual((adopt_req.status, adopt_req.detail["owner_action"], adopt_req.detail["github_app_configured"]), ("warn", True, True))
        self.assertIn("still required", strict_req.message)
        adopt_unreq = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=[], http_timeout=1, adoption=True, github_app_secrets_present=True)
        strict_unreq = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=[], http_timeout=1, adoption=False, github_app_secrets_present=True)
        self.assertEqual((adopt_unreq.status, adopt_unreq.detail["owner_action"], adopt_unreq.detail["auth_mode"], adopt_unreq.detail["github_app_configured"]), ("skip", False, "github_app_detected", True))
        self.assertEqual((strict_unreq.status, strict_unreq.detail["owner_action"], strict_unreq.detail["auth_mode"], strict_unreq.detail["github_app_configured"]), ("skip", False, "github_app_detected", True))
        strict_report = doctor.DoctorReport(config_path="code-mower.yml", provider_templates_path="providers.yml", profile="recommended", checks=(adopt_unreq,))
        self.assertEqual((strict_report.status, strict_report.warnings, strict_report.failures), ("pass", 0, 0))

    def test_commit_statuses_read_probe_distinguishes_token_scope_403_from_other_403s(self) -> None:
        with mock.patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=({"state": "success", "total_count": 2}, {})):
            self.assertEqual(check_commit_statuses_read(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1).status, "pass")
        for stderr, expected_reason in (
            ("gh: Resource not accessible by personal access token (HTTP 403)", "token_scope"),
            ("gh: API rate limit exceeded (HTTP 403)", "rate_limit"),
            ("gh: Resource protected by organization SAML enforcement (HTTP 403)", "saml_sso"),
            ("gh: Forbidden (HTTP 403)", None),
        ):
            proc = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=stderr)
            with mock.patch("code_mower.doctor_checks.github_api.subprocess.run", return_value=proc):
                _payload, detail = _github_api_payload("/usr/bin/gh", "repos/owner/repo/commits/main/status", http_timeout=1)
            self.assertEqual(detail.get("http_403_reason"), expected_reason)
            self.assertNotIn("Resource not accessible", str(detail))
            with mock.patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=(None, detail)):
                check = check_commit_statuses_read(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1)
            self.assertEqual(check.status, "warn")
            if expected_reason == "token_scope":
                self.assertTrue(check.detail["owner_action"])
                self.assertIn("Commit statuses: Read-only", str(check.remediation))
            else:
                self.assertFalse(check.detail.get("owner_action"))
                self.assertNotIn("Commit statuses: Read-only", str(check.remediation))

    def test_human_owner_in_bot_authors_checks_user_org_unreadable_and_csv_parity(self) -> None:
        user_fail = check_trusted_bot_authors_human_owner(
            gh_path="/usr/bin/gh", slug="alice/repo", repo_payload={"owner": {"login": "alice", "type": "User"}},
            config={}, http_timeout=1, variable_values={"CODEX_BOT_AUTHORS": "Alice, github-actions[bot]", "CLAUDE_AUDIT_BOT_AUTHORS": "github-actions[bot]"},
        )
        self.assertEqual((user_fail.status, user_fail.detail["conflicting_variables"]), ("fail", ["CODEX_BOT_AUTHORS"]))
        self.assertIn("local-audit-publication.yml", str(user_fail.remediation))
        self.assertNotIn("Alice", str(user_fail.as_dict()))
        disabled_fail = check_trusted_bot_authors_human_owner(
            gh_path="/usr/bin/gh", slug="alice/repo", repo_payload={"owner": {"login": "alice", "type": "User"}},
            config={"merge_authority_excludes_author": False}, http_timeout=1, variable_values={"CODEX_BOT_AUTHORS": "Alice, github-actions[bot]", "CLAUDE_AUDIT_BOT_AUTHORS": "github-actions[bot]"},
        )
        self.assertEqual((disabled_fail.status, disabled_fail.detail["owner_action"], disabled_fail.detail["author_exclusion_enabled"], disabled_fail.detail["reviewer_floor_enforced"]), ("fail", True, False, True))
        self.assertIn("reviewer-floor", disabled_fail.message)
        org_fail = check_trusted_bot_authors_human_owner(
            gh_path="/usr/bin/gh", slug="acme-org/repo", repo_payload={"owner": {"login": "acme-org", "type": "Organization"}},
            config={"owner_surface": {"owner_login": "bob"}}, http_timeout=1, variable_values={"CLAUDE_AUDIT_BOT_AUTHORS": "Bob", "CODEX_BOT_AUTHORS": "github-actions[bot]"},
        )
        self.assertEqual((org_fail.status, org_fail.detail["conflicting_variables"]), ("fail", ["CLAUDE_AUDIT_BOT_AUTHORS"]))
        csv_parity = check_trusted_bot_authors_human_owner(
            gh_path="/usr/bin/gh", slug="acme-org/repo", repo_payload={"owner": {"login": "acme-org", "type": "Organization"}},
            config={"owner_surface": {"owner_login": "bob"}}, http_timeout=1, variable_values={"CLAUDE_AUDIT_BOT_AUTHORS": "@Bob, alice bob", "CODEX_BOT_AUTHORS": "github-actions[bot]"},
        )
        self.assertEqual(csv_parity.status, "pass")
        org_unknown = check_trusted_bot_authors_human_owner(
            gh_path="/usr/bin/gh", slug="acme-org/repo", repo_payload={"owner": {"login": "acme-org", "type": "Organization"}},
            config={"owner_surface": {"owner_login": "TODO_OWNER_LOGIN"}}, http_timeout=1, variable_values={"CODEX_BOT_AUTHORS": "acme-org, github-actions[bot]", "CLAUDE_AUDIT_BOT_AUTHORS": "github-actions[bot]"},
        )
        self.assertEqual((org_unknown.status, org_unknown.detail["reason"]), ("skip", "human_owner_unknown"))
        with mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[({"value": "github-actions[bot]"}, {}), (None, {"http_status": 403}), (None, {"http_status": 404})]):
            unreadable = check_trusted_bot_authors_human_owner(
                gh_path="/usr/bin/gh", slug="alice/repo", repo_payload={"owner": {"login": "alice", "type": "User"}}, config={}, http_timeout=1
            )
        self.assertEqual((unreadable.status, unreadable.detail["unreadable_variables"]), ("warn", ["CODEX_BOT_AUTHORS"]))
        with mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[({"value": "github-actions[bot]"}, {}), ({"value": "github-actions[bot]"}, {}), (None, {"http_status": 403})]):
            unreadable_owner = check_trusted_bot_authors_human_owner(
                gh_path="/usr/bin/gh", slug="alice/repo", repo_payload={"owner": {"login": "alice", "type": "User"}}, config={}, http_timeout=1
            )
        self.assertEqual((unreadable_owner.status, unreadable_owner.detail["unreadable_variables"]), ("warn", ["CODE_MOWER_OWNER_LOGIN"]))
        with mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[(None, {"http_status": 404}), (None, {"http_status": 404}), (None, {"http_status": 404}), (None, {"http_status": 404})]):
            unconfirmed_404 = check_trusted_bot_authors_human_owner(
                gh_path="/usr/bin/gh", slug="alice/repo", repo_payload={"owner": {"login": "alice", "type": "User"}}, config={}, http_timeout=1
            )
        self.assertEqual((unconfirmed_404.status, unconfirmed_404.detail["unreadable_variables"]), ("warn", ["CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS", "CODE_MOWER_OWNER_LOGIN"]))
        with mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[(None, {"http_status": 404}), (None, {"http_status": 404}), (None, {"http_status": 404}), ({"total_count": 0, "variables": []}, {})]):
            confirmed_absent = check_trusted_bot_authors_human_owner(
                gh_path="/usr/bin/gh", slug="alice/repo", repo_payload={"owner": {"login": "alice", "type": "User"}}, config={}, http_timeout=1
            )
        self.assertEqual(confirmed_absent.status, "skip")
        # Org repos resolve inherited organization-variables on repo-level 404 and warn if unreadable.
        with mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[({"value": "github-actions[bot]"}, {}), (None, {"http_status": 404}), (None, {"http_status": 404}), ({"total_count": 1, "variables": [{"name": "CODEX_BOT_AUTHORS", "value": "bob, github-actions[bot]"}]}, {})]):
            org_inherited_fail = check_trusted_bot_authors_human_owner(
                gh_path="/usr/bin/gh", slug="acme-org/repo", repo_payload={"owner": {"login": "acme-org", "type": "Organization"}}, config={"owner_surface": {"owner_login": "bob"}}, http_timeout=1
            )
        self.assertEqual((org_inherited_fail.status, org_inherited_fail.detail["conflicting_variables"]), ("fail", ["CODEX_BOT_AUTHORS"]))
        with mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[({"value": "github-actions[bot]"}, {}), (None, {"http_status": 404}), (None, {"http_status": 404}), (None, {"http_status": 403})]):
            org_unreadable = check_trusted_bot_authors_human_owner(
                gh_path="/usr/bin/gh", slug="acme-org/repo", repo_payload={"owner": {"login": "acme-org", "type": "Organization"}}, config={"owner_surface": {"owner_login": "bob"}}, http_timeout=1
            )
        self.assertEqual((org_unreadable.status, org_unreadable.detail["unreadable_variables"]), ("warn", ["CODEX_BOT_AUTHORS", "CODE_MOWER_OWNER_LOGIN"]))

    def test_check_github_setup_wires_app_checks_and_invalid_config_guards(self) -> None:
        metadata = GitHubRepoMetadata(slug="alice/repo", is_private=False, default_branch="main", payload={"owner": {"login": "alice", "type": "User"}, "permissions": {"admin": True}, "allow_auto_merge": True})
        dummy = doctor.DoctorCheck(name="github.dummy", status="pass", message="ok")
        with (
            mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
            mock.patch.multiple("code_mower.doctor_checks.github", check_repo_metadata=mock.Mock(return_value=(dummy, metadata)), check_actions_permissions=mock.Mock(return_value=dummy), check_pull_request_target_policy=mock.Mock(return_value=dummy), _check_recent_actions_billing_blocks=mock.Mock(return_value=dummy), _check_actions_cost_sample=mock.Mock(return_value=dummy), check_recent_pr_diff_median=mock.Mock(return_value=dummy), check_gate_automerge_token=mock.Mock(return_value=dummy), check_gate_dual_writer=mock.Mock(return_value=doctor.DoctorCheck(name="github.gate.single_writer", status="pass", message="ok")), probe_github_app_secrets=mock.Mock(return_value={"app_id_present": True, "private_key_present": True, "configured": True})),
            mock.patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=(None, {"http_status": 403, "http_403_reason": "token_scope"})),
            mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"checks": [{"context": "code-mower/gate", "app_id": 15368}]}}, {})),
            mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})),
            mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[({"value": "alice"}, {}), ({"value": "github-actions[bot]"}, {}), (None, {"http_status": 404})]),
        ):
            checks = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "alice/repo", "default_branch": "main"}]}, lanes=[("codex", {"type": "audit", "driver": "local_cli", "trigger_policy": "label", "merge_authority": True})], http_timeout=1, adoption=True)}
        # App secrets without explicit gate_app_id warn with promotion_todo + fix hint; required token check preserves owner_action.
        self.assertEqual((checks["github.branch_protection"].status, checks["github.branch_protection"].detail["promotion_todo"]), ("warn", True))
        self.assertEqual((checks["github.human_automation_token"].status, checks["github.human_automation_token"].detail["owner_action"], checks["github.human_automation_token"].detail["github_app_configured"]), ("warn", True, True))
        self.assertTrue(checks["github.repo.commit_statuses"].detail["owner_action"])
        self.assertEqual(checks["github.trusted_authors.human_owner"].status, "fail")
        # Explicit gate_app_id elevates app_id=15368 to hard FAIL; invalid gate_app_id or missing metadata aborts repair.
        with (
            mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
            mock.patch.multiple("code_mower.doctor_checks.github", check_repo_metadata=mock.Mock(return_value=(dummy, metadata)), check_commit_statuses_read=mock.Mock(return_value=dummy), check_gate_dual_writer=mock.Mock(return_value=dummy), check_actions_permissions=mock.Mock(return_value=dummy), check_pull_request_target_policy=mock.Mock(return_value=dummy), _check_recent_actions_billing_blocks=mock.Mock(return_value=dummy), _check_actions_cost_sample=mock.Mock(return_value=dummy), check_recent_pr_diff_median=mock.Mock(return_value=dummy), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy), check_human_automation_token=mock.Mock(return_value=dummy), probe_github_app_secrets=mock.Mock(return_value={})),
            mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"checks": [{"context": "code-mower/gate", "app_id": 15368}]}}, {})),
        ):
            explicit_fail = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "alice/repo", "default_branch": "main"}], "owner_surface": {"gate_app_id": 6160505}}, lanes=[], http_timeout=1, adoption=True)}
        self.assertEqual((explicit_fail["github.branch_protection"].status, explicit_fail["github.branch_protection"].detail["github_app_deadlock"]), ("fail", True))
        # --adoption --fix-branch-protection --dry-run without App secrets or gate_app_id does not falsely claim github_app_deadlock.
        self.enterContext(mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=([], {})))
        with (
            mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
            mock.patch.multiple("code_mower.doctor_checks.github", check_repo_metadata=mock.Mock(return_value=(dummy, metadata)), check_commit_statuses_read=mock.Mock(return_value=dummy), check_gate_dual_writer=mock.Mock(return_value=dummy), check_actions_permissions=mock.Mock(return_value=dummy), check_pull_request_target_policy=mock.Mock(return_value=dummy), _check_recent_actions_billing_blocks=mock.Mock(return_value=dummy), _check_actions_cost_sample=mock.Mock(return_value=dummy), check_recent_pr_diff_median=mock.Mock(return_value=dummy), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy), check_human_automation_token=mock.Mock(return_value=dummy), probe_github_app_secrets=mock.Mock(return_value={})),
            mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"strict": True, "checks": [{"context": "code-mower/gate", "app_id": 15368}]}}, {})),
        ):
            no_app_dry = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "alice/repo", "default_branch": "main"}]}, lanes=[], http_timeout=1, adoption=True, fix_branch_protection=True, fix_branch_protection_dry_run=True)}
        bp_dry = no_app_dry["github.branch_protection"]
        self.assertEqual((bp_dry.status, bp_dry.detail["github_app_deadlock"], bp_dry.detail["owner_action"]), ("warn", False, True))
        self.assertIn('"app_id": -1', bp_dry.message)
        for bad_id in ("not-an-id", 15368, 0, True):
            with (
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch.multiple("code_mower.doctor_checks.github", check_repo_metadata=mock.Mock(return_value=(dummy, metadata)), check_commit_statuses_read=mock.Mock(return_value=dummy), check_gate_dual_writer=mock.Mock(return_value=dummy), check_actions_permissions=mock.Mock(return_value=dummy), check_pull_request_target_policy=mock.Mock(return_value=dummy), _check_recent_actions_billing_blocks=mock.Mock(return_value=dummy), _check_actions_cost_sample=mock.Mock(return_value=dummy), check_recent_pr_diff_median=mock.Mock(return_value=dummy), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy), check_human_automation_token=mock.Mock(return_value=dummy), probe_github_app_secrets=mock.Mock(return_value={})),
                mock.patch("code_mower.doctor_checks.github.check_branch_protection") as aborted_bp,
            ):
                bad = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "alice/repo", "default_branch": "main"}], "owner_surface": {"gate_app_id": bad_id}}, lanes=[], http_timeout=1, fix_branch_protection=True)}
            aborted_bp.assert_not_called()
            self.assertEqual((bad["github.branch_protection"].status, bad["github.branch_protection"].detail["fix_aborted"]), ("fail", True))
        warn_meta = doctor.DoctorCheck(name="github.repo.metadata", status="warn", message="unreadable")
        with (
            mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
            mock.patch("code_mower.doctor_checks.github.check_repo_metadata", return_value=(warn_meta, None)),
        ):
            missing_meta = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "owner/repo", "default_branch": "main"}]}, lanes=[], http_timeout=1, fix_branch_protection=True)}
        self.assertEqual((missing_meta["github.branch_protection"].status, missing_meta["github.branch_protection"].detail["fix_aborted"]), ("fail", True))

    def test_doctor_cli_branch_protection_flag_validation_and_forwarding(self) -> None:
        for bad_args in (["--dry-run"], ["--gate-app-id", str(GITHUB_ACTIONS_APP_ID)]):
            with self.assertRaises(SystemExit) as raised:
                doctor.main(bad_args)
            self.assertEqual(raised.exception.code, 2)
        fake_report = doctor.DoctorReport(config_path="code-mower.yml", provider_templates_path="providers.yml", profile="recommended", checks=())
        with mock.patch("code_mower.doctor.run_doctor", return_value=fake_report) as run_mock:
            rc = doctor.main(["--packaged-starter", "--repo", "owner/repo", "--fix-branch-protection", "--dry-run", "--gate-app-id", "2990123", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual({k: run_mock.call_args.kwargs[k] for k in ("github", "fix_branch_protection", "fix_branch_protection_dry_run", "gate_app_id")}, {"github": True, "fix_branch_protection": True, "fix_branch_protection_dry_run": True, "gate_app_id": 2990123})
        with mock.patch("code_mower.doctor.run_doctor", return_value=fake_report) as run_mock:
            rc2 = doctor.main(["--packaged-starter", "--repo", "owner/repo", "--gate-app-id", "6160505", "--json"])
        self.assertEqual((rc2, run_mock.call_args.kwargs["github"], run_mock.call_args.kwargs["gate_app_id"]), (0, True, 6160505))
        # Programmatic run_doctor() callers passing fix_branch_protection or gate_app_id also execute the GitHub stage.
        minimal_cfg = {"repositories": [{"slug": "owner/repo", "default_branch": "main"}], "lanes": {"codex": {"type": "audit", "driver": "local_cli", "provider_template": "codex"}}}
        minimal_tpl = {"provider_templates": {"codex": {}}}
        for extra_kwargs in ({"fix_branch_protection": True}, {"gate_app_id": 6160505}):
            with (
                mock.patch("code_mower.doctor_checks.runner.load_inputs", return_value=(minimal_cfg, minimal_tpl, [])),
                mock.patch("code_mower.doctor_checks.runner.shutil.which", return_value=None),
                mock.patch("code_mower.doctor_checks.runner.check_adoption_setup", return_value=[]),
                mock.patch("code_mower.doctor_checks.runner.selected_lanes", return_value=["codex"]),
                mock.patch("code_mower.doctor_checks.runner._global_runtime_checks", return_value=[]),
                mock.patch("code_mower.doctor_checks.runner.check_lane_runtime", return_value=[]),
                mock.patch("code_mower.doctor_checks.runner.check_github_setup", return_value=[]) as gh_mock,
            ):
                doctor.run_doctor(config_path=Path("code-mower.yml"), provider_templates_path=Path("providers.yml"), profile=None, github=False, checkout_present=False, **extra_kwargs)
            gh_mock.assert_called_once()
            for key, value in extra_kwargs.items():
                self.assertEqual(gh_mock.call_args.kwargs[key], value)
        # Invalid config.validate aborts --fix-branch-protection without mutating GitHub while keeping read-only checks.
        invalid_check = doctor.DoctorCheck(name="config.validate", status="fail", message="invalid config")
        with (
            mock.patch("code_mower.doctor_checks.runner.load_inputs", return_value=(minimal_cfg, minimal_tpl, [invalid_check])),
            mock.patch("code_mower.doctor_checks.runner.shutil.which", return_value=None),
            mock.patch("code_mower.doctor_checks.runner.check_adoption_setup", return_value=[]),
            mock.patch("code_mower.doctor_checks.runner.selected_lanes", return_value=["codex"]),
            mock.patch("code_mower.doctor_checks.runner._global_runtime_checks", return_value=[]),
            mock.patch("code_mower.doctor_checks.runner.check_lane_runtime", return_value=[]),
            mock.patch("code_mower.doctor_checks.runner.check_github_setup", return_value=[]) as gh_mock,
            mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json") as patch_mock,
        ):
            aborted_report = doctor.run_doctor(config_path=Path("code-mower.yml"), provider_templates_path=Path("providers.yml"), profile=None, github=False, checkout_present=False, fix_branch_protection=True)
        gh_mock.assert_called_once()
        self.assertFalse(gh_mock.call_args.kwargs["fix_branch_protection"])
        patch_mock.assert_not_called()
        bp_checks = [c for c in aborted_report.checks if c.name == "github.branch_protection"]
        self.assertEqual((bp_checks[-1].status, bp_checks[-1].detail["fix_aborted"], bp_checks[-1].detail["reason"]), ("fail", True, "config_validate_failed"))
        # Packaged starter / placeholder owner/example aborts --fix-branch-protection without explicit --repo.
        starter_cfg = {"repositories": [{"slug": "owner/example", "default_branch": "main"}], "lanes": minimal_cfg["lanes"]}
        with (
            mock.patch("code_mower.doctor_checks.runner.load_inputs", return_value=(starter_cfg, minimal_tpl, [])),
            mock.patch("code_mower.doctor_checks.runner.shutil.which", return_value=None),
            mock.patch("code_mower.doctor_checks.runner.check_adoption_setup", return_value=[]),
            mock.patch("code_mower.doctor_checks.runner.selected_lanes", return_value=["codex"]),
            mock.patch("code_mower.doctor_checks.runner._global_runtime_checks", return_value=[]),
            mock.patch("code_mower.doctor_checks.runner.check_lane_runtime", return_value=[]),
            mock.patch("code_mower.doctor_checks.runner.check_github_setup", return_value=[]) as gh_mock,
            mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json") as patch_mock,
        ):
            starter_report = doctor.run_doctor(config_path=Path("code-mower.example.yml"), provider_templates_path=Path("providers.yml"), profile=None, config_source="packaged_starter", github=False, checkout_present=False, fix_branch_protection=True)
        gh_mock.assert_called_once()
        self.assertFalse(gh_mock.call_args.kwargs["fix_branch_protection"])
        patch_mock.assert_not_called()
        starter_bp = [c for c in starter_report.checks if c.name == "github.branch_protection"][-1]
        self.assertEqual((starter_bp.status, starter_bp.detail["fix_aborted"], starter_bp.detail["reason"]), ("fail", True, "placeholder_repo_target"))
        # --repo override for an undeclared repo must not inherit owner_surface.gate_app_id, owner_login, or branch_protection from another repo's config.
        scoped_cfg = {"repositories": [{"slug": "alice/repo", "default_branch": "main"}], "owner_surface": {"gate_app_id": 999, "owner_login": "alice", "dispatch_token_env": "DISPATCH_TOKEN"}, "branch_protection": {"enabled": True, "required_checks": ["repo-a-ci"]}, "gate": {"publisher": "cloud_app"}}
        retargeted = config_with_repository_target(scoped_cfg, "other/repo")
        self.assertTrue("gate_app_id" not in retargeted["owner_surface"] and "owner_login" not in retargeted["owner_surface"] and "branch_protection" not in retargeted and "gate" not in retargeted)
        self.assertEqual(retargeted["owner_surface"]["dispatch_token_env"], "DISPATCH_TOKEN")
        declared = config_with_repository_target(scoped_cfg, "alice/repo")
        self.assertEqual((declared["owner_surface"]["gate_app_id"], declared["owner_surface"]["owner_login"], declared["branch_protection"]["required_checks"]), (999, "alice", ["repo-a-ci"]))

    def test_branch_protection_two_stage_bootstrap_and_stage_cli(self) -> None:
        sha, sha2, sha3 = "a" * 40, "c" * 40, "e" * 40
        pr_list = [{"number": 1, "state": "closed", "base": {"ref": "main"}, "head": {"sha": sha}, "merge_commit_sha": "b" * 40, "merged_at": "2026-01-01T00:00:00Z"}]
        prs_two = [*pr_list, {"number": 2, "state": "closed", "base": {"ref": "main"}, "head": {"sha": sha2}, "merge_commit_sha": "d" * 40, "merged_at": "2026-01-02T00:00:00Z"}, {"number": 3, "state": "closed", "base": {"ref": "main"}, "head": {"sha": sha3}, "merged_at": None}]
        b64 = lambda s: {"encoding": "base64", "content": base64.b64encode(s.encode()).decode()}  # noqa: E731
        wfs_active = {"total_count": 2, "workflows": [{"id": 77, "state": "active", "path": ".github/workflows/ci.yml"}, {"id": 88, "state": "active", "path": ".github/workflows/docs.yml"}]}
        wf_ok, wf_ok2 = {"total_count": 2, "workflow_runs": [{"event": "pull_request", "workflow_id": 77, "check_suite_id": 101}, {"event": "pull_request", "workflow_id": 88, "check_suite_id": 188}]}, {"total_count": 2, "workflow_runs": [{"event": "pull_request", "workflow_id": 77, "check_suite_id": 202}, {"event": "pull_request", "workflow_id": 88, "check_suite_id": 288}]}
        runs = {"total_count": 13, "check_runs": [{"id": i, "name": n, "status": "completed", "conclusion": c, "completed_at": t, "pull_requests": prs, "check_suite": {"id": sid}, "app": {"id": 15368}} for i, n, c, t, prs, sid in ((1, "test", "failure", "2026-01-01T00:00:00Z", [{"number": 1}], 101), (2, "test", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 101), (3, "build", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 101), (4, "flaky", "failure", "2026-01-01T02:00:00Z", [{"number": 1}], 101), (5, "publish Code Mower gate status", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 101), (6, "code-mower/gate", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 101), (7, "audit (codex)", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 101), (8, "label", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 101), (9, "reconcile Code Mower PR ops", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 101), (10, "push-only-deploy", "success", "2026-01-01T01:00:00Z", [], 101), (11, "push-suite-job", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 999), (12, "docs-lint", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 188), (16, "obsolete-job", "success", "2026-01-01T01:00:00Z", [{"number": 1}], 101))]}
        runs2 = {"total_count": 4, "check_runs": [{"id": 13, "name": "test", "status": "completed", "conclusion": "success", "pull_requests": [{"number": 2}], "check_suite": {"id": 202}, "app": {"id": 15368}}, {"id": 14, "name": "docs-only", "status": "completed", "conclusion": "success", "pull_requests": [{"number": 2}], "check_suite": {"id": 202}, "app": {"id": 15368}}, {"id": 15, "name": "docs-lint", "status": "completed", "conclusion": "success", "pull_requests": [{"number": 2}], "check_suite": {"id": 288}, "app": {"id": 15368}}, {"id": 17, "name": "obsolete-job", "status": "completed", "conclusion": "success", "pull_requests": [{"number": 2}], "check_suite": {"id": 202}, "app": {"id": 15368}}]}
        ci_routes = (("actions/workflows", wfs_active), ("workflows/ci.yml", b64("on:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make\n  obsolete-job:\n    runs-on: ubuntu-latest\n    steps:\n      - if: false\n        run: echo skip\n")), ("workflows/docs.yml", b64("on:\n  pull_request:\n    paths:\n      - docs/**\njobs:\n  docs-lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: lint\n")), (f"head_sha={sha}&", wf_ok), (f"head_sha={sha2}&", wf_ok2), (f"commits/{sha}/check-runs", runs), (f"commits/{sha2}/check-runs", runs2))
        def _ci_json(_g: str, ep: str, **_kw: object) -> tuple[dict[str, object] | None, dict[str, object]]: return next(((v, {}) for k, v in ci_routes if k in ep), (None, {"http_status": 404}))  # noqa: E701
        def _no_rules(_g: str, ep: str, **_kw: object) -> tuple[list[dict[str, object]], dict[str, object]]: return ([], {}) if "rules/branches/" in ep else (prs_two, {})  # noqa: E701
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=(pr_list, {})): self.assertEqual(discover_passing_ci_checks(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1)[0], [])  # noqa: E701
        full_page = {"total_count": 600, "check_runs": [{"id": i, "name": f"c{i}", "status": "completed", "conclusion": "success", "pull_requests": [{"number": 1}], "check_suite": {"id": 101}} for i in range(100)]}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=(prs_two, {})), mock.patch("code_mower.doctor_checks.github_branch._github_api_json", side_effect=_ci_json): self.assertEqual(discover_passing_ci_checks(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1)[0], ["test"])  # noqa: E701
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=(prs_two, {})), mock.patch("code_mower.doctor_checks.github_branch._github_api_json", side_effect=lambda _g, ep, **_kw: (full_page, {}) if "check-runs" in ep else _ci_json(_g, ep)): self.assertEqual(discover_passing_ci_checks(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1)[1].get("truncated"), True)  # noqa: E701
        self.assertEqual([c["context"] for c in build_stage1_branch_protection_put(bp_config=code_mower_config.BranchProtectionConfig(), check_contexts=["test", "code-mower/gate"])["required_status_checks"]["checks"]], ["test"])
        put_ok_resp = {"required_status_checks": {"strict": False, "checks": [{"context": "test", "app_id": 15368}]}, "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}, "required_pull_request_reviews": {"required_approving_review_count": 0}}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_list", side_effect=_no_rules), mock.patch("code_mower.doctor_checks.github_branch._github_api_json", side_effect=_ci_json), mock.patch("code_mower.doctor_checks.github_branch._github_api_put_json", return_value=(put_ok_resp, {})) as put_mock:
            s1_dry = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, adoption=True, fix_branch_protection=True, dry_run=True); put_mock.assert_not_called()  # noqa: E702
            safe_s1 = doctor_report_payload(doctor.DoctorReport(config_path="/p/code-mower.yml", provider_templates_path="/p/p.yml", profile="recommended", checks=(s1_dry,)), include_local_paths=False)
            s1_put = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, adoption=True, fix_branch_protection=True)
        expected_put = build_stage1_branch_protection_put(bp_config=code_mower_config.BranchProtectionConfig(), check_contexts=["test"], check_app_ids={"test": 15368})
        put_mock.assert_called_once_with("/usr/bin/gh", "repos/owner/repo/branches/main/protection", payload=expected_put, http_timeout=1)
        self.assertEqual((s1_dry.status, s1_dry.detail["discovered_checks"], safe_s1["checks"][0]["detail"]["put_endpoint"], s1_put.status, s1_put.detail["fixed"]), ("warn", ["test"], "repos/owner/repo/branches/main/protection", "warn", True))
        prot_calls = [0]
        def _race_json(_g: str, ep: str, **_kw: object) -> tuple[dict[str, object] | None, dict[str, object]]:
            if ep.endswith("/protection"): prot_calls[0] += 1; return (None, {"http_status": 404}) if prot_calls[0] == 1 else (put_ok_resp, {})  # noqa: E701,E702
            return _ci_json(_g, ep)
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=([{"type": "non_fast_forward"}], {})), mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(None, {"http_status": 404})), mock.patch("code_mower.doctor_checks.github_branch._github_api_put_json") as no_put_rs: rs_abort, rs_pol = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True), check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, branch_protection_config=code_mower_config.BranchProtectionConfig(enabled=True))  # noqa: E701
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=([], {})), mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(None, {"http_status": 404})), mock.patch("code_mower.doctor_checks.github_branch._github_api_put_json") as no_put: zero_ci, gate_on_404, enabled_404 = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True), check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="gate"), check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, branch_protection_config=code_mower_config.BranchProtectionConfig(enabled=True))  # noqa: E701
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_list", side_effect=_no_rules), mock.patch("code_mower.doctor_checks.github_branch._github_api_json", side_effect=_race_json), mock.patch("code_mower.doctor_checks.github_branch._github_api_put_json") as no_put2: raced = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True)  # noqa: E701
        no_put_rs.assert_not_called(); no_put.assert_not_called(); no_put2.assert_not_called(); self.assertEqual((rs_abort.detail["reason"], rs_pol.status, bool(rs_pol.detail.get("stage1_gaps")), zero_ci.detail["reason"], gate_on_404.detail["reason"], enabled_404.status, raced.detail["reason"]), ("ruleset_protected", "fail", True, "no_passing_ci_checks_discovered", "branch_unprotected", "fail", "protection_state_changed"))  # noqa: E702
        for sc in (403, 500):
            with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(None, {"http_status": sc})), mock.patch("code_mower.doctor_checks.github_branch._github_api_put_json") as np: ab = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="ci"); np.assert_not_called(); self.assertEqual((ab.status, ab.detail["fix_aborted"]), ("fail", True))  # noqa: E701,E702
        custom_bp, custom_resp = code_mower_config.BranchProtectionConfig(enabled=True, strict=True, require_pr=False, required_approvals=0, required_checks=("pytest",)), {"required_status_checks": {"strict": True, "checks": [{"context": "pytest", "app_id": None}]}, "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}, "required_pull_request_reviews": None}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_list", return_value=([], {})), mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(None, {"http_status": 404})), mock.patch("code_mower.doctor_checks.github_branch._github_api_put_json", return_value=(custom_resp, {})) as cput: custom_ok = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_config=custom_bp)  # noqa: E701
        self.assertEqual((custom_ok.status, cput.call_args.kwargs["payload"]["required_pull_request_reviews"], cput.call_args.kwargs["payload"]["required_status_checks"]["strict"]), ("warn", None, True))
        existing_ci = {"required_status_checks": {"strict": False, "checks": [{"context": "test", "app_id": 15368}]}, "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}, "required_pull_request_reviews": {"required_approving_review_count": 0}}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", side_effect=[(existing_ci, {}), ({"required_status_checks": {"strict": False, "checks": []}, "allow_force_pushes": {"enabled": True}}, {})]): self.assertEqual((check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="ci").status, check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="ci").status), ("warn", "fail"))  # noqa: E701
        actions_st, alt_actions_st, rs_conflict = [{"context": "code-mower/gate", "state": "success", "creator": {"login": "code-mower-actions-gate[bot]"}}], [{"context": "code-mower/gate", "state": "success", "creator": {"login": "github-actions[bot]"}}], [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "code-mower/gate", "integration_id": 15368}]}}]
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(existing_ci, {})), mock.patch("code_mower.doctor_checks.github_branch._github_api_list", side_effect=[(rs_conflict, {}), ([], {}), (prs_two, {}), (actions_st, {}), (alt_actions_st, {}), ([], {}), (prs_two, {}), ([], {}), (actions_st, {})]), mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json") as no_patch: rs_s2, cross_pr_fail, stale_fail = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="gate"), check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="auto", gate_publisher="actions"), check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="auto", gate_publisher="actions")  # noqa: E701
        rb_init = {"required_status_checks": {"strict": True, "checks": [{"context": "test", "app_id": 15368}, {"context": "code-mower/gate", "app_id": 15368}]}, "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}, "required_pull_request_reviews": {"required_approving_review_count": 0}}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", side_effect=[(rb_init, {}), ({**rb_init, "allow_force_pushes": {"enabled": True}}, {}), (existing_ci, {})]), mock.patch("code_mower.doctor_checks.github_branch._github_api_list", side_effect=[([], {}), (rs_conflict, {})]), mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json") as no_patch_rb: rb_deg, ro_rs = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", fix_branch_protection=True, branch_protection_config=code_mower_config.BranchProtectionConfig(enabled=True)), check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate")  # noqa: E701
        no_patch.assert_not_called(); no_patch_rb.assert_not_called(); self.assertEqual((rs_s2.detail["reason"], cross_pr_fail.detail["reason"], stale_fail.status, rb_deg.detail["reason"], bool(rb_deg.detail.get("stage1_gaps")), ro_rs.detail["reason"]), ("conflicting_ruleset", "conflicting_gate_writers", "fail", "required_status_checks_changed", True, "conflicting_ruleset"))  # noqa: E702
        patched_s2, fresh_prot = {"strict": False, "checks": [{"context": "test", "app_id": 15368}, {"context": "lint", "app_id": 15368}, {"context": "code-mower/gate", "app_id": None}]}, {**existing_ci, "required_status_checks": {"strict": False, "checks": [{"context": "test", "app_id": 15368}, {"context": "lint", "app_id": 15368}]}}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", side_effect=[(existing_ci, {}), ({**fresh_prot, "allow_force_pushes": {"enabled": True}}, {}), (existing_ci, {}), (fresh_prot, {})]), mock.patch("code_mower.doctor_checks.github_branch._github_api_list", side_effect=[([], {}), (pr_list, {}), (actions_st, {}), ([], {}), ([], {}), (pr_list, {}), (actions_st, {}), ([], {})]), mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json", return_value=(patched_s2, {})) as s2_patch: deg, s2_auto = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="auto", gate_publisher="actions"), check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="auto", gate_publisher="actions")  # noqa: E701
        self.assertEqual((deg.status, bool(deg.detail.get("stage1_gaps")), s2_auto.status, s2_auto.detail["gate_verified_sha"], [c["context"] for c in s2_patch.call_args.kwargs["payload"]["checks"]]), ("fail", True, "pass", sha, ["test", "lint", "code-mower/gate"]))
        cloud_st, patched_app = [{"context": "code-mower/gate", "state": "success", "creator": {"login": "code-mower-gate[bot]"}}], {"strict": False, "checks": [{"context": "test", "app_id": 15368}, {"context": "code-mower/gate", "app_id": 6160505}]}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", side_effect=[(existing_ci, {}), ({"id": 6160505, "slug": "code-mower-gate"}, {}), (existing_ci, {})]), mock.patch("code_mower.doctor_checks.github_branch._github_api_list", side_effect=[([], {}), (pr_list, {}), (cloud_st, {}), ([], {})]), mock.patch("code_mower.doctor_checks.github_branch._github_api_patch_json", return_value=(patched_app, {})) as s2_app_patch: s2_app = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, gate_app_id=6160505, fix_branch_protection=True, branch_protection_stage="auto", gate_publisher="cloud_app")  # noqa: E701
        self.assertEqual((s2_app.status, s2_app_patch.call_args.kwargs["payload"]["checks"][-1]), ("pass", {"context": "code-mower/gate", "app_id": 6160505}))
        bad_stage = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, fix_branch_protection=True, branch_protection_stage="SECRET_STAGE")
        with self.assertRaises(SystemExit) as stage_err: doctor.main(["--branch-protection-stage", "ci"])  # noqa: E701
        with mock.patch("code_mower.doctor.run_doctor", return_value=doctor.DoctorReport(config_path="code-mower.yml", provider_templates_path="providers.yml", profile="recommended", checks=())) as run_mock: self.assertTrue(bad_stage.status == "fail" and bad_stage.detail["invalid_branch_protection_stage"] and "SECRET_STAGE" not in str(bad_stage.as_dict()) and (stage_err.exception.code, doctor.main(["--packaged-starter", "--repo", "owner/repo", "--fix-branch-protection", "--branch-protection-stage", "ci", "--dry-run", "--json"]), run_mock.call_args.kwargs["branch_protection_stage"]) == (2, 0, "ci"))  # noqa: E701
        with mock.patch("code_mower.doctor_checks.github_api.subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout='{"allow_force_pushes": {"enabled": false}}', stderr="")) as run_sub: self.assertEqual((_github_api_put_json("/usr/bin/gh", "repos/owner/repo/branches/main/protection", payload=expected_put, http_timeout=5)[1]["method"], run_sub.call_args.args[0][2:4]), ("PUT", ["-X", "PUT"]))  # noqa: E701

    def test_check_gate_dual_writer_adoption_failures_and_passes(self) -> None:
        sha1, sha2 = "a" * 40, "b" * 40
        def _st(login: str, *, ctx: str = "code-mower/gate", target_url: str = "", created_at: str | None = None) -> dict:
            return {"context": ctx, "target_url": target_url, "creator": {"login": login, "type": "Bot"}, **({"created_at": created_at} if created_at else {})}
        def _run(var_ret: object, list_se: object, *, cfg: dict | None = None, repo_root: Path | None = None) -> doctor.DoctorCheck:
            with mock.patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=var_ret), mock.patch("code_mower.doctor_checks.github_repo._github_api_list", side_effect=list_se):
                return check_gate_dual_writer(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", config=cfg or {}, http_timeout=1, repo_root=repo_root)
        no_var = (None, {"http_status": 404})
        for prs, sts_list, exp_dw in (([{"head": {"sha": sha1}}], [[_st("code-mower-actions-gate[bot]"), _st("code-mower-gate[bot]")]], True), ([{"head": {"sha": sha1}}], [[_st("code-mower-gate[bot]", target_url="https://github.com/owner/repo/actions/runs/9"), _st("code-mower-gate[bot]")]], True), ([{"state": "open", "head": {"sha": sha1}}, {"state": "open", "head": {"sha": sha2}}], [[_st("code-mower-gate[bot]")], [_st("code-mower-actions-gate[bot]"), _st("code-mower-gate[bot]")]], True), ([{"state": "open", "head": {"sha": sha1}}, {"state": "open", "head": {"sha": sha2}}], [[_st("code-mower-gate[bot]")], [_st("code-mower-actions-gate[bot]")]], False)):
            d = _run(no_var, [(prs, {}), *((s, {}) for s in sts_list)], cfg={"gate": {"publisher": "cloud_app"}})
            self.assertEqual((d.status, d.detail["dual_writer_detected"], bool(d.detail.get("mixed_rollout_detected"))), ("fail", exp_dw, not exp_dw))
        for sts in ([], [_st("code-mower-actions-gate[bot]")], [_st("code-mower-gate[bot]", target_url="https://github.com/owner/repo/actions/runs/99")], [_st("dependabot[bot]")]):
            self.assertEqual(((x := _run(no_var, [([{"head": {"sha": sha1}}], {}), (sts, {})], cfg={"gate": {"publisher": "cloud_app"}})).status, x.detail["cloud_gate_active"]), ("fail", False))
        ok_cloud = _run(({"value": "cloud_app"}, {}), [([{"state": "open", "head": {"sha": sha1}}, {"state": "closed", "head": {"sha": sha2}}], {}), ([_st("code-mower-gate[bot]")], {})])
        self.assertEqual((ok_cloud.status, ok_cloud.detail["cloud_gate_active"], ok_cloud.detail["publisher_source"]), ("pass", True, "repo_variable"))
        self.assertEqual((_run(no_var, [([{"state": "open", "head": {"sha": sha1}}, {"state": "closed", "head": {"sha": sha2}}], {}), ([], {}), ([_st("code-mower-gate[bot]")], {})], cfg={"gate": {"publisher": "cloud_app"}}).status, _run(no_var, [([{"state": "open", "head": {"sha": sha1}}, {"state": "closed", "head": {"sha": sha2}}], {}), (None, {"http_status": 500})], cfg={"gate": {"publisher": "cloud_app"}}).status, _run((None, {"http_status": 403}), [([], {}), ([], {})]).status, _run((None, {"http_status": 403}), [([{"head": {"sha": sha1}}], {}), ([_st("code-mower-actions-gate[bot]"), _st("code-mower-gate[bot]")], {})]).status, _run(no_var, [([{"state": "open", "head": {"sha": sha1}}], {}), ([_st("code-mower-actions-gate[bot]")], {})], cfg={"gate": {"publisher": "actions"}}).status, _run(no_var, [([{"state": "open", "head": {"sha": sha1}}], {}), ([_st("code-mower-gate[bot]")], {})], cfg={"gate": {"publisher": "actions"}}).status, _run(({"value": "bogus"}, {}), []).status, _run(no_var, [(None, {"http_status": 403})]).status), ("fail", "warn", "warn", "fail", "pass", "fail", "fail", "warn"))
        with tempfile.TemporaryDirectory() as td:
            (wf_dir := Path(td) / ".github" / "workflows").mkdir(parents=True)
            (wf_dir / "code-mower-gate.yaml").write_text("name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n", encoding="utf-8")
            sa_conflict = _run(no_var, [], cfg={"gate": {"publisher": "cloud_app"}}, repo_root=Path(td))
            (wf_dir / "code-mower-gate.yaml").unlink()
            (wf_dir / "merge-gate.yml").write_text("jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14.0\n    with:\n      gate_publisher: cloud_app\n", encoding="utf-8")
            wf_ov = _run(no_var, [([{"state": "open", "head": {"sha": sha1}}], {}), ([_st("code-mower-gate[bot]")], {})], cfg={"gate": {"publisher": "actions"}}, repo_root=Path(td))
            (wf_dir / "merge-gate2.yml").write_text('jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14.0\n    with:\n      gate_publisher: ""\n', encoding="utf-8")
            self.assertEqual((sa_conflict.status, sa_conflict.detail["standalone_actions_gate_active"], wf_ov.status, wf_ov.detail["publisher_source"], _run(no_var, [([{"state": "open", "head": {"sha": sha1}}], {}), ([_st("code-mower-gate[bot]")], {})], cfg={"gate": {"publisher": "cloud_app"}}, repo_root=Path(td)).status), ("fail", True, "pass", "workflow_input", "pass"))


if __name__ == "__main__":
    unittest.main()
