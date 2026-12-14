import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from code_mower import doctor
from code_mower.doctor_checks.adoption import config_with_repository_target
from code_mower.doctor_checks.github import check_github_setup
from code_mower.doctor_checks.github_api import _github_api_patch_json, _github_api_payload
from code_mower.doctor_checks.github_branch import (
    ANY_SOURCE_PATCH_APP_ID,
    GITHUB_ACTIONS_APP_ID,
    build_required_status_checks_patch,
    check_branch_protection,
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
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"strict": True, "contexts": ["ci"]}}, {})):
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
        # --repo override for an undeclared repo must not inherit owner_surface.gate_app_id or owner_login from another repo's config.
        scoped_cfg = {"repositories": [{"slug": "alice/repo", "default_branch": "main"}], "owner_surface": {"gate_app_id": 999, "owner_login": "alice", "dispatch_token_env": "DISPATCH_TOKEN"}}
        retargeted = config_with_repository_target(scoped_cfg, "other/repo")
        self.assertNotIn("gate_app_id", retargeted["owner_surface"])
        self.assertNotIn("owner_login", retargeted["owner_surface"])
        self.assertEqual(retargeted["owner_surface"]["dispatch_token_env"], "DISPATCH_TOKEN")
        declared = config_with_repository_target(scoped_cfg, "alice/repo")
        self.assertEqual((declared["owner_surface"]["gate_app_id"], declared["owner_surface"]["owner_login"]), (999, "alice"))

    def test_check_gate_dual_writer_adoption_failures_and_passes(self) -> None:
        sha1, sha2 = "a" * 40, "b" * 40
        def _st(login: str, *, ctx: str = "code-mower/gate", target_url: str = "", created_at: str | None = None) -> dict:
            return {"context": ctx, "target_url": target_url, "creator": {"login": login, "type": "Bot"}, **({"created_at": created_at} if created_at else {})}
        def _run(var_ret: object, list_se: object, *, cfg: dict | None = None, repo_root: Path | None = None) -> doctor.DoctorCheck:
            with mock.patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=var_ret), mock.patch("code_mower.doctor_checks.github_repo._github_api_list", side_effect=list_se):
                return check_gate_dual_writer(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", config=cfg or {}, http_timeout=1, repo_root=repo_root)
        no_var = (None, {"http_status": 404})
        # 1-2. Dual writers (distinct logins, same App mixing /actions/runs/ + non-Actions, or on a 2nd open PR) & inactive cloud_app fail red.
        for prs, sts_list in (([{"head": {"sha": sha1}}], [[_st("code-mower-actions-gate[bot]"), _st("code-mower-gate[bot]")]]), ([{"head": {"sha": sha1}}], [[_st("code-mower-gate[bot]", target_url="https://github.com/owner/repo/actions/runs/9"), _st("code-mower-gate[bot]")]]), ([{"state": "open", "head": {"sha": sha1}}, {"state": "open", "head": {"sha": sha2}}], [[_st("code-mower-gate[bot]")], [_st("code-mower-actions-gate[bot]"), _st("code-mower-gate[bot]")]]), ([{"state": "open", "head": {"sha": sha1}}, {"state": "open", "head": {"sha": sha2}}], [[_st("code-mower-gate[bot]")], [_st("code-mower-actions-gate[bot]")]])):
            d = _run(no_var, [(prs, {}), *((s, {}) for s in sts_list)], cfg={"gate": {"publisher": "cloud_app"}})
            self.assertEqual((d.status, d.detail["dual_writer_detected"]), ("fail", True))
        for sts in ([], [_st("code-mower-actions-gate[bot]")], [_st("code-mower-gate[bot]", target_url="https://github.com/owner/repo/actions/runs/99")], [_st("dependabot[bot]")]):
            x = _run(no_var, [([{"head": {"sha": sha1}}], {}), (sts, {})], cfg={"gate": {"publisher": "cloud_app"}})
            self.assertEqual((x.status, x.detail["cloud_gate_active"]), ("fail", False))
        # 3-4. Latest open PR evaluated directly; actions mismatch/invalid/unreadable/standalone (.yml/.yaml)/workflow-input (and empty/equivalent default+explicit) checks.
        ok_cloud = _run(({"value": "cloud_app"}, {}), [([{"state": "open", "head": {"sha": sha1}}, {"state": "closed", "head": {"sha": sha2}}], {}), ([_st("code-mower-gate[bot]")], {})])
        self.assertEqual((ok_cloud.status, ok_cloud.detail["cloud_gate_active"], ok_cloud.detail["publisher_source"]), ("pass", True, "repo_variable"))
        self.assertEqual((_run(no_var, [([{"state": "open", "head": {"sha": sha1}}, {"state": "closed", "head": {"sha": sha2}}], {}), ([], {}), ([_st("code-mower-gate[bot]")], {})], cfg={"gate": {"publisher": "cloud_app"}}).status, _run(no_var, [([{"state": "open", "head": {"sha": sha1}}, {"state": "closed", "head": {"sha": sha2}}], {}), (None, {"http_status": 500})], cfg={"gate": {"publisher": "cloud_app"}}).status, _run((None, {"http_status": 403}), []).status, _run(no_var, [([{"state": "open", "head": {"sha": sha1}}], {}), ([_st("code-mower-actions-gate[bot]")], {})], cfg={"gate": {"publisher": "actions"}}).status, _run(no_var, [([{"state": "open", "head": {"sha": sha1}}], {}), ([_st("code-mower-gate[bot]")], {})], cfg={"gate": {"publisher": "actions"}}).status, _run(({"value": "bogus"}, {}), []).status, _run(no_var, [(None, {"http_status": 403})]).status), ("fail", "warn", "warn", "pass", "fail", "fail", "warn"))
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
