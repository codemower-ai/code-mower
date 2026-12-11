import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from code_mower import doctor
from code_mower.doctor_checks.github import check_github_setup
from code_mower.doctor_checks.github_api import _github_api_patch_json
from code_mower.doctor_checks.github_branch import (
    ANY_SOURCE_PATCH_APP_ID,
    GITHUB_ACTIONS_APP_ID,
    build_required_status_checks_patch,
    check_branch_protection,
)
from code_mower.doctor_checks.github_human_token import (
    check_gate_automerge_token,
    check_human_automation_token,
    probe_github_app_secrets,
)
from code_mower.doctor_checks.github_repo import GitHubRepoMetadata, check_commit_statuses_read
from code_mower.doctor_checks.github_trusted_authors import check_trusted_bot_authors_human_owner
from code_mower.doctor_checks.output import render_doctor_summary, render_doctor_text


class DoctorGitHubAppAndAuthorChecksTests(unittest.TestCase):
    def test_branch_protection_15368_fails_hard_when_github_app_configured(self) -> None:
        payload = {"required_status_checks": {"strict": True, "checks": [{"context": "ci", "app_id": 15368}, {"context": "code-mower/gate", "app_id": 15368}]}}
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(payload, {})):
            fail_check = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, github_app_configured=True)
            todo_check = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, github_app_configured=False)
        self.assertEqual(fail_check.status, "fail")
        self.assertFalse(fail_check.detail["promotion_todo"])
        self.assertTrue(fail_check.detail["github_app_deadlock"])
        self.assertIn("--fix-branch-protection", str(fail_check.remediation))
        self.assertEqual(todo_check.status, "warn")
        self.assertTrue(todo_check.detail["promotion_todo"])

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
            self.assertIn("GitHub App 2990123", str(mismatch.remediation))
            fixed = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, gate_app_id=2990123, fix_branch_protection=True)
        patch_mock.assert_called_once_with("/usr/bin/gh", "repos/owner/repo/branches/main/protection/required_status_checks", payload={"strict": True, "checks": [{"context": "code-mower/gate", "app_id": 2990123}]}, http_timeout=1)
        self.assertEqual((fixed.status, fixed.detail["fixed"]), ("pass", True))

    def test_fix_branch_protection_dry_run_and_patch_use_minus_one_and_verify(self) -> None:
        payload = {"required_status_checks": {"strict": True, "contexts": ["ci", "legacy-ctx"], "checks": [{"context": "ci", "app_id": 15368}, {"context": "existing-any", "app_id": None}, {"context": "code-mower/gate", "app_id": 15368}]}}
        expected_patch = {"strict": True, "checks": [{"context": "ci", "app_id": 15368}, {"context": "existing-any", "app_id": ANY_SOURCE_PATCH_APP_ID}, {"context": "code-mower/gate", "app_id": ANY_SOURCE_PATCH_APP_ID}, {"context": "legacy-ctx", "app_id": ANY_SOURCE_PATCH_APP_ID}]}
        verified_resp = {"strict": True, "checks": [{"context": "ci", "app_id": 15368}, {"context": "existing-any", "app_id": None}, {"context": "code-mower/gate", "app_id": None}, {"context": "legacy-ctx", "app_id": None}]}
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
        self.assertEqual(applied.detail["required_status_check_bindings"][2], {"context": "code-mower/gate", "app_id": None})
        with (
            mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=(None, {"http_status": 403})),
        ):
            inspect_fail = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", fix_branch_protection=True)
        self.assertEqual((inspect_fail.status, inspect_fail.detail["fix_aborted"]), ("fail", True))
        with mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"strict": True, "contexts": ["ci"]}}, {})):
            absent_fail = check_branch_protection(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1, required_status_context="code-mower/gate", adoption=True, fix_branch_protection=True)
        self.assertEqual((absent_fail.status, absent_fail.detail["fix_aborted"]), ("fail", True))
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

    def test_github_app_secrets_skip_legacy_dispatch_token_unless_workflow_requires_it(self) -> None:
        with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[({"name": "CODE_MOWER_APP_ID"}, {}), ({"name": "CODE_MOWER_APP_PRIVATE_KEY"}, {})]):
            self.assertEqual(probe_github_app_secrets(gh_path="/usr/bin/gh", slug="owner/repo", http_timeout=1), {"app_id_present": True, "private_key_present": True, "configured": True})
        lanes = [("codex", {"type": "audit", "driver": "local_cli", "trigger_policy": "label", "token_env": ["DISPATCH_TOKEN"]})]
        cfg = {"owner_surface": {"dispatch_token_env": "DISPATCH_TOKEN"}}
        # Remote / no local workflows: conservatively retain PAT check.
        with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
            uninspected = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=None)
        self.assertEqual((uninspected.status, uninspected.detail["owner_action"], uninspected.detail["workflows_inspected"]), ("warn", True, False))
        with tempfile.TemporaryDirectory() as tmp:
            wf_dir = Path(tmp) / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            # Empty .github/workflows/ directory is treated as uninspectable (retains PAT check).
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                empty_dir = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual((empty_dir.status, empty_dir.detail["workflows_inspected"]), ("warn", False))
            # Standard gate workflow with verified app-token-check producer + permission-contents: read passes PAT check, fails auto-merge.
            (wf_dir / "code-mower-gate.yml").write_text(
                "jobs:\n  gate:\n    steps:\n      - id: app-token-check\n        env:\n          HAS_APP_ID: ${{ secrets.CODE_MOWER_APP_ID != '' }}\n          HAS_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY != '' }}\n        run: echo enabled=true >> $GITHUB_OUTPUT\n      - id: App-Token\n        if: steps.app-token-check.outputs.enabled == 'true'\n        uses: actions/create-github-app-token@fee1f7d63c2ff003460e3d139729b119787bc349\n        with:\n          app-id: ${{ secrets.code_mower_app_id }}\n          private-key: ${{ secrets.code_mower_app_private_key }}\n          permission-contents: read\n          permission-issues: write\n          permission-pull-requests: write\n      - env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || secrets.dispatch_token }}\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}\n        run: 'automerge_token=\"${CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${GH_TOKEN:-}}\"'\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json") as api_mock:
                app_ok = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            api_mock.assert_not_called()
            self.assertEqual((app_ok.status, app_ok.detail["owner_action"], app_ok.detail["auth_mode"], app_ok.detail["workflows_inspected"]), ("pass", False, "github_app", True))
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[(None, {"returncode": 1}), (None, {"returncode": 1})]):
                automerge_ro = check_gate_automerge_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, http_timeout=1, promoted=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual(automerge_ro.status, "fail")
            # Write-capable App token (permission-contents: write + permission-pull-requests: write) satisfies promoted auto-merge fallback with caveat.
            (wf_dir / "code-mower-gate.yml").write_text(
                "jobs:\n  gate:\n    steps:\n      - id: App-Token\n        uses: actions/create-github-app-token@fee1f7d63c2ff003460e3d139729b119787bc349\n        with:\n          app-id: ${{ secrets.code_mower_app_id }}\n          private-key: ${{ secrets.code_mower_app_private_key }}\n          permission-contents: write\n          permission-pull-requests: write\n      - env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || secrets.dispatch_token }}\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}\n        run: 'automerge_token=\"${CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${GH_TOKEN:-}}\"'\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[(None, {"returncode": 1}), (None, {"returncode": 1})]):
                automerge_app = check_gate_automerge_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, http_timeout=1, promoted=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual((automerge_app.status, automerge_app.detail["credential_source"], automerge_app.detail["capability_verified"]), ("pass", "github_app_fallback", False))
            self.assertIn("Contents:write", automerge_app.detail["verification_note"])
            # Disabled (`if: false`), unverified `steps.<id>.outputs.enabled`, non-`actions/create-github-app-token@`, read-only `permission-issues: read`, or scoped App token omitting `permission-contents` does NOT waive DISPATCH_TOKEN.
            for bad_step in (
                "      - id: app-token\n        if: false\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
                "      - id: app-token\n        if: steps.unverified-check.outputs.enabled == 'true'\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
                "      - id: app-token\n        uses: custom/not-app-token@v1\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
                "      - id: app-token\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          permission-issues: read\n          permission-pull-requests: write\n          permission-contents: read\n",
                "      - id: app-token\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          permission-issues: write\n          permission-pull-requests: write\n",
                "      - id: app-token\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          repositories: other-repo\n",
                "      - id: app-token\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          owner: other-org\n",
            ):
                (wf_dir / "code-mower-gate.yml").write_text(f"jobs:\n  gate:\n    steps:\n{bad_step}      - env:\n          GH_TOKEN: ${{{{ steps.app-token.outputs.token || secrets.DISPATCH_TOKEN }}}}\n        run: 'automerge_token=\"${{CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${{GH_TOKEN:-}}}}\"'\n", encoding="utf-8")
                with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                    self.assertEqual(check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp)).status, "warn")
            # Compound expression mixing && with secrets.DISPATCH_TOKEN and lowercase env var `gh_token` are rejected.
            (wf_dir / "code-mower-gate.yml").write_text(
                "on: pull_request_target\njobs:\n  gate:\n    steps:\n      - id: app-token\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          permission-contents: write\n          permission-issues: write\n          permission-pull-requests: write\n      - env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || secrets.DISPATCH_TOKEN && secrets.DISPATCH_TOKEN }}\n        run: echo compound\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                self.assertEqual(check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp)).status, "warn")
            (wf_dir / "code-mower-gate.yml").write_text(
                "on: pull_request_target\njobs:\n  gate:\n    steps:\n      - id: app-token\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          permission-contents: write\n          permission-pull-requests: write\n      - env:\n          gh_token: ${{ steps.app-token.outputs.token }}\n        run: gh pr merge --auto\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[(None, {"returncode": 1}), (None, {"returncode": 1})]):
                self.assertEqual(check_gate_automerge_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, http_timeout=1, promoted=True, github_app_secrets_present=True, repo_root=Path(tmp)).status, "fail")
            # Multiline `gh pr merge \\\n  --auto` without App token is recognized as an uncovered auto-merge step.
            (wf_dir / "code-mower-gate.yml").write_text(
                "on: pull_request_target\njobs:\n  gate:\n    steps:\n      - run: |\n          gh pr merge 123 \\\n            --auto\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[(None, {"returncode": 1}), (None, {"returncode": 1})]):
                self.assertEqual(check_gate_automerge_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, http_timeout=1, promoted=True, github_app_secrets_present=True, repo_root=Path(tmp)).status, "fail")
            # Direct write-capable GH_TOKEN on multiline `gh pr merge \\\n  --auto` passes even when an unused `on: workflow_call` reusable gate exists.
            (wf_dir / "code-mower-gate.yml").write_text(
                "on: pull_request_target\njobs:\n  gate:\n    steps:\n      - id: app-token\n        uses: actions/create-github-app-token@v2\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          permission-contents: write\n          permission-pull-requests: write\n      - env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token }}\n        run: |\n          gh pr merge 123 \\\n            --auto\n",
                encoding="utf-8",
            )
            (wf_dir / "code-mower-gate-reusable.yml").write_text(
                "on:\n  workflow_call:\n    secrets:\n      DISPATCH_TOKEN:\n        required: false\njobs:\n  gate:\n    steps:\n      - env:\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.DISPATCH_TOKEN }}\n        run: echo reusable\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[(None, {"returncode": 1}), (None, {"returncode": 1})]):
                self.assertEqual(check_gate_automerge_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, http_timeout=1, promoted=True, github_app_secrets_present=True, repo_root=Path(tmp)).status, "pass")
            (wf_dir / "code-mower-gate-reusable.yml").unlink()
            # Unrelated workflow with write-capable App token does NOT satisfy gate automerge when gate workflow lacks it.
            (wf_dir / "code-mower-gate.yml").write_text(
                "jobs:\n  gate:\n    steps:\n      - id: App-Token\n        with:\n          app-id: ${{ secrets.code_mower_app_id }}\n          private-key: ${{ secrets.code_mower_app_private_key }}\n          permission-contents: read\n          permission-pull-requests: write\n      - env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || secrets.dispatch_token }}\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}\n        run: 'automerge_token=\"${CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${GH_TOKEN:-}}\"'\n",
                encoding="utf-8",
            )
            (wf_dir / "unrelated-helper.yml").write_text(
                "jobs:\n  helper:\n    steps:\n      - id: app-token\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          permission-contents: write\n          permission-pull-requests: write\n      - env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token }}\n        run: 'automerge_token=\"${CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${GH_TOKEN:-}}\"'\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[(None, {"returncode": 1}), (None, {"returncode": 1})]):
                automerge_unrelated = check_gate_automerge_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, http_timeout=1, promoted=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual(automerge_unrelated.status, "fail")
            (wf_dir / "unrelated-helper.yml").unlink()
            # Mismatched AUTO_MERGE_TOKEN env (not GH_TOKEN read by fallback) and multi-job gate where job 2 lacks App fallback both fail.
            for wf_body in (
                "jobs:\n  gate:\n    steps:\n      - id: app-token\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          permission-contents: write\n          permission-pull-requests: write\n      - env:\n          AUTO_MERGE_TOKEN: ${{ steps.app-token.outputs.token }}\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}\n        run: 'automerge_token=\"${CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${GH_TOKEN:-}}\"'\n",
                "jobs:\n  gate1:\n    steps:\n      - id: app-token\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n          permission-contents: write\n          permission-pull-requests: write\n      - env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token }}\n        run: 'automerge_token=\"${CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${GH_TOKEN:-}}\"'\n  gate2:\n    steps:\n      - run: gh pr merge --auto\n",
            ):
                (wf_dir / "code-mower-gate.yml").write_text(wf_body, encoding="utf-8")
                with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", side_effect=[(None, {"returncode": 1}), (None, {"returncode": 1})]):
                    self.assertEqual(check_gate_automerge_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, http_timeout=1, promoted=True, github_app_secrets_present=True, repo_root=Path(tmp)).status, "fail")
            # Reusable gate caller with enable_auto_merge: true (or omitted) retains PAT check; enable_auto_merge: false passes.
            (wf_dir / "code-mower-gate.yml").write_text("jobs:\n  gate:\n    steps:\n      - run: echo ok\n", encoding="utf-8")
            (wf_dir / "reusable-caller.yml").write_text(
                "jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      use_github_app_token: true\n      enable_auto_merge: true\n    secrets:\n      CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}\n      CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n      DISPATCH_TOKEN: ${{ secrets.DISPATCH_TOKEN }}\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                reusable_automerge = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual(reusable_automerge.detail["dispatch_token_workflows"], [".github/workflows/reusable-caller.yml"])
            (wf_dir / "reusable-caller.yml").write_text(
                "jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      use_github_app_token: true\n      enable_auto_merge: false\n    secrets:\n      CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}\n      CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n      DISPATCH_TOKEN: ${{ secrets.DISPATCH_TOKEN }}\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json") as api_mock:
                reusable_no_automerge = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            api_mock.assert_not_called()
            self.assertEqual(reusable_no_automerge.status, "pass")
            # Reusable gate caller with secrets: inherit and auto-merge enabled retains PAT check.
            (wf_dir / "reusable-caller.yml").write_text(
                "jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      use_github_app_token: true\n    secrets: inherit\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                reusable_inherit = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual(reusable_inherit.detail["dispatch_token_workflows"], [".github/workflows/reusable-caller.yml"])
            (wf_dir / "reusable-caller.yml").unlink()
            # Any other reusable workflow call with quoted or unquoted secrets: inherit marks workflow inspection uninspectable.
            (wf_dir / "other-reusable.yml").write_text(
                "jobs:\n  helper:\n    uses: owner/repo/.github/workflows/shared-dispatch.yml@main\n    secrets: 'inherit'\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                other_inherit = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual((other_inherit.status, other_inherit.detail["workflows_inspected"]), ("warn", False))
            (wf_dir / "other-reusable.yml").unlink()
            # Spaced bracket secret reference detected; dynamic secrets[inputs.foo] fails closed as uninspectable.
            (wf_dir / "spaced-secret.yml").write_text("on: push\njobs:\n  d:\n    steps:\n      - env:\n          GH_TOKEN: ${{ secrets[ 'DISPATCH_TOKEN' ] }}\n        run: echo hi\n", encoding="utf-8")
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                spaced = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual(spaced.detail["dispatch_token_workflows"], [".github/workflows/spaced-secret.yml"])
            (wf_dir / "spaced-secret.yml").unlink()
            (wf_dir / "dynamic-secret.yml").write_text("on: push\njobs:\n  d:\n    steps:\n      - env:\n          GH_TOKEN: ${{ secrets[inputs.token_name] }}\n        run: echo hi\n", encoding="utf-8")
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                dyn = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual((dyn.status, dyn.detail["workflows_inspected"]), ("warn", False))
            (wf_dir / "dynamic-secret.yml").unlink()
            # Non-list `steps: true` fails closed without raising TypeError.
            (wf_dir / "bad-steps.yml").write_text("on: push\njobs:\n  d:\n    steps: true\n", encoding="utf-8")
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                bad_steps = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual((bad_steps.status, bad_steps.detail["workflows_inspected"]), ("warn", False))
            (wf_dir / "bad-steps.yml").unlink()
            # Non-UTF-8 workflow file fails closed without raising.
            (wf_dir / "bad-utf8.yml").write_bytes(b"\xff\xfe\x00\x00")
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                bad_utf8 = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual((bad_utf8.status, bad_utf8.detail["workflows_inspected"]), ("warn", False))
            (wf_dir / "bad-utf8.yml").unlink()
            # Custom automerge step without GH_TOKEN/App fallback retains PAT check.
            (wf_dir / "custom-automerge.yml").write_text(
                "jobs:\n  merge:\n    steps:\n      - id: app-token\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n      - env:\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}\n        run: echo merge-only-with-pat\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                custom_pat = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual(custom_pat.detail["dispatch_token_workflows"], [".github/workflows/custom-automerge.yml"])
            (wf_dir / "custom-automerge.yml").unlink()
            # Multi-job workflow: job 1 mints App token, job 2 requires lowercase secrets.dispatch_token exclusively.
            (wf_dir / "multi-job.yml").write_text(
                "jobs:\n  app:\n    steps:\n      - id: App-Token\n        with:\n          app-id: ${{ secrets.code_mower_app_id }}\n          private-key: ${{ secrets.code_mower_app_private_key }}\n      - env:\n          GH_TOKEN: ${{ steps.app-token.outputs.token || secrets.dispatch_token }}\n        run: echo covered\n  dispatch:\n    steps:\n      - env:\n          GH_TOKEN: ${{ secrets.dispatch_token || '' }}\n        run: echo dispatch\n",
                encoding="utf-8",
            )
            with mock.patch("code_mower.doctor_checks.github_human_token._github_api_json", return_value=(None, {"returncode": 1})):
                needs_pat = check_human_automation_token(gh_path="/usr/bin/gh", slug="owner/repo", config=cfg, lanes=lanes, http_timeout=1, adoption=True, github_app_secrets_present=True, repo_root=Path(tmp))
            self.assertEqual((needs_pat.status, needs_pat.detail["owner_action"]), ("warn", True))
            self.assertEqual(needs_pat.detail["dispatch_token_workflows"], [".github/workflows/multi-job.yml"])

    def test_commit_statuses_read_probe_pass_and_403_actionable_warning(self) -> None:
        with mock.patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=({"state": "success", "total_count": 2}, {})):
            self.assertEqual(check_commit_statuses_read(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1).status, "pass")
        with mock.patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=(None, {"returncode": 1, "http_status": 403, "output_redacted": True})):
            denied = check_commit_statuses_read(gh_path="/usr/bin/gh", slug="owner/repo", default_branch="main", http_timeout=1)
        self.assertEqual((denied.status, denied.detail["owner_action"], denied.detail["missing_permission"]), ("warn", True, "Commit statuses: Read-only"))
        self.assertIn("Commit statuses: Read-only", str(denied.remediation))

    def test_human_owner_in_bot_authors_fails_without_leaking_login(self) -> None:
        user_fail = check_trusted_bot_authors_human_owner(
            gh_path="/usr/bin/gh", slug="alice/repo", repo_payload={"owner": {"login": "alice", "type": "User"}},
            config={}, http_timeout=1, variable_values={"CODEX_BOT_AUTHORS": "Alice, github-actions[bot]", "CLAUDE_AUDIT_BOT_AUTHORS": "github-actions[bot]"},
        )
        self.assertEqual((user_fail.status, user_fail.detail["conflicting_variables"]), ("fail", ["CODEX_BOT_AUTHORS"]))
        self.assertIn("local-audit-publication.yml", str(user_fail.remediation))
        self.assertNotIn("Alice", str(user_fail.as_dict()))
        org_fail = check_trusted_bot_authors_human_owner(
            gh_path="/usr/bin/gh", slug="acme-org/repo", repo_payload={"owner": {"login": "acme-org", "type": "Organization"}},
            config={"owner_surface": {"owner_login": "bob"}}, http_timeout=1, variable_values={"CLAUDE_AUDIT_BOT_AUTHORS": "Bob", "CODEX_BOT_AUTHORS": "github-actions[bot]"},
        )
        self.assertEqual((org_fail.status, org_fail.detail["conflicting_variables"]), ("fail", ["CLAUDE_AUDIT_BOT_AUTHORS"]))
        # Exact comma-only CSV parity with audit_labeler_lib._author_csv_set (no @ stripping or whitespace split).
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
        org_pass = check_trusted_bot_authors_human_owner(
            gh_path="/usr/bin/gh", slug="acme-org/repo", repo_payload={"owner": {"login": "acme-org", "type": "Organization"}},
            config={"owner_surface": {"owner_login": "bob"}}, http_timeout=1, variable_values={"CODEX_BOT_AUTHORS": "acme-org, github-actions[bot]", "CLAUDE_AUDIT_BOT_AUTHORS": "github-actions[bot]"},
        )
        self.assertEqual(org_pass.status, "pass")
        # Non-404 API error reading CODEX_BOT_AUTHORS warns instead of reporting PASS.
        with mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[({"value": "github-actions[bot]"}, {}), (None, {"http_status": 403}), (None, {"http_status": 404})]):
            unreadable = check_trusted_bot_authors_human_owner(
                gh_path="/usr/bin/gh", slug="alice/repo", repo_payload={"owner": {"login": "alice", "type": "User"}}, config={}, http_timeout=1
            )
        self.assertEqual((unreadable.status, unreadable.detail["unreadable_variables"]), ("warn", ["CODEX_BOT_AUTHORS"]))

    def test_check_github_setup_wires_app_secrets_and_cli_flags(self) -> None:
        metadata = GitHubRepoMetadata(slug="alice/repo", is_private=False, default_branch="main", payload={"owner": {"login": "alice", "type": "User"}, "permissions": {"admin": True}, "allow_auto_merge": True})
        dummy = doctor.DoctorCheck(name="github.dummy", status="pass", message="ok")
        with tempfile.TemporaryDirectory() as tmp:
            wf_dir = Path(tmp) / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            (wf_dir / "code-mower-gate.yml").write_text("jobs:\n  gate:\n    steps:\n      - id: app-token\n        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n", encoding="utf-8")
            with (
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch.multiple("code_mower.doctor_checks.github", check_repo_metadata=mock.Mock(return_value=(dummy, metadata)), check_actions_permissions=mock.Mock(return_value=dummy), check_pull_request_target_policy=mock.Mock(return_value=dummy), _check_recent_actions_billing_blocks=mock.Mock(return_value=dummy), _check_actions_cost_sample=mock.Mock(return_value=dummy), check_recent_pr_diff_median=mock.Mock(return_value=dummy), check_gate_automerge_token=mock.Mock(return_value=dummy), probe_github_app_secrets=mock.Mock(return_value={"app_id_present": True, "private_key_present": True, "configured": True})),
                mock.patch("code_mower.doctor_checks.github_repo._github_api_json", return_value=(None, {"http_status": 403})),
                mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"checks": [{"context": "code-mower/gate", "app_id": 15368}]}}, {})),
                mock.patch("code_mower.doctor_checks.github_trusted_authors._github_api_json", side_effect=[({"value": "alice"}, {}), ({"value": "github-actions[bot]"}, {}), (None, {})]),
            ):
                checks = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "alice/repo", "default_branch": "main"}]}, lanes=[("codex", {"type": "audit", "driver": "local_cli", "trigger_policy": "label", "merge_authority": True})], http_timeout=1, adoption=True, repo_root=Path(tmp), checkout_repo_slug="alice/repo")}
        self.assertEqual(checks["github.branch_protection"].status, "fail")
        self.assertEqual(checks["github.human_automation_token"].status, "pass")
        self.assertTrue(checks["github.repo.commit_statuses"].detail["owner_action"])
        self.assertEqual(checks["github.trusted_authors.human_owner"].status, "fail")

    def test_fix_branch_protection_honored_without_merge_authority_lanes(self) -> None:
        metadata = GitHubRepoMetadata(slug="owner/repo", is_private=False, default_branch="main", payload={"permissions": {"admin": True}})
        dummy = doctor.DoctorCheck(name="github.dummy", status="pass", message="ok")
        with (
            mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
            mock.patch.multiple("code_mower.doctor_checks.github", check_repo_metadata=mock.Mock(return_value=(dummy, metadata)), check_commit_statuses_read=mock.Mock(return_value=dummy), check_actions_permissions=mock.Mock(return_value=dummy), check_pull_request_target_policy=mock.Mock(return_value=dummy), _check_recent_actions_billing_blocks=mock.Mock(return_value=dummy), _check_actions_cost_sample=mock.Mock(return_value=dummy), check_recent_pr_diff_median=mock.Mock(return_value=dummy), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy), check_human_automation_token=mock.Mock(return_value=dummy), probe_github_app_secrets=mock.Mock(return_value={})),
            mock.patch("code_mower.doctor_checks.github.check_branch_protection", return_value=dummy) as bp_mock,
        ):
            check_github_setup(config={"repositories": [{"slug": "owner/repo", "default_branch": "main"}]}, lanes=[("manual", {"driver": "manual", "merge_authority": False})], http_timeout=1, fix_branch_protection=True)
        self.assertEqual(bp_mock.call_args.kwargs["required_status_context"], "code-mower/gate")
        # Missing repo metadata during --fix-branch-protection emits STATUS_FAIL with fix_aborted=True.
        warn_meta = doctor.DoctorCheck(name="github.repo.metadata", status="warn", message="unreadable")
        with (
            mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
            mock.patch("code_mower.doctor_checks.github.check_repo_metadata", return_value=(warn_meta, None)),
        ):
            missing_meta_checks = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "owner/repo", "default_branch": "main"}]}, lanes=[], http_timeout=1, fix_branch_protection=True)}
        self.assertEqual((missing_meta_checks["github.branch_protection"].status, missing_meta_checks["github.branch_protection"].detail["fix_aborted"]), ("fail", True))
        # CODE_MOWER_APP_ID without CODE_MOWER_APP_PRIVATE_KEY does NOT diagnose a confirmed App deadlock.
        with (
            mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
            mock.patch.multiple("code_mower.doctor_checks.github", check_repo_metadata=mock.Mock(return_value=(dummy, metadata)), check_commit_statuses_read=mock.Mock(return_value=dummy), check_actions_permissions=mock.Mock(return_value=dummy), check_pull_request_target_policy=mock.Mock(return_value=dummy), _check_recent_actions_billing_blocks=mock.Mock(return_value=dummy), _check_actions_cost_sample=mock.Mock(return_value=dummy), check_recent_pr_diff_median=mock.Mock(return_value=dummy), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy), check_human_automation_token=mock.Mock(return_value=dummy), check_gate_automerge_token=mock.Mock(return_value=dummy), probe_github_app_secrets=mock.Mock(return_value={"app_id_present": True, "private_key_present": False, "configured": False})),
            mock.patch("code_mower.doctor_checks.github_branch._github_api_json", return_value=({"required_status_checks": {"checks": [{"context": "code-mower/gate", "app_id": 15368}]}}, {})),
        ):
            partial = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "owner/repo", "default_branch": "main"}]}, lanes=[("codex", {"type": "audit", "driver": "local_cli", "merge_authority": True})], http_timeout=1, adoption=True)}
        self.assertEqual((partial["github.branch_protection"].status, partial["github.branch_protection"].detail["github_app_deadlock"]), ("warn", False))
        # Invalid owner_surface.gate_app_id fails closed and aborts --fix-branch-protection without PATCH.
        for bad_id in ("not-an-id", 15368, 0, True):
            with (
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch.multiple("code_mower.doctor_checks.github", check_repo_metadata=mock.Mock(return_value=(dummy, metadata)), check_commit_statuses_read=mock.Mock(return_value=dummy), check_actions_permissions=mock.Mock(return_value=dummy), check_pull_request_target_policy=mock.Mock(return_value=dummy), _check_recent_actions_billing_blocks=mock.Mock(return_value=dummy), _check_actions_cost_sample=mock.Mock(return_value=dummy), check_recent_pr_diff_median=mock.Mock(return_value=dummy), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy), check_human_automation_token=mock.Mock(return_value=dummy), probe_github_app_secrets=mock.Mock(return_value={})),
                mock.patch("code_mower.doctor_checks.github.check_branch_protection") as aborted_bp,
            ):
                checks = {c.name: c for c in check_github_setup(config={"repositories": [{"slug": "owner/repo", "default_branch": "main"}], "owner_surface": {"gate_app_id": bad_id}}, lanes=[], http_timeout=1, fix_branch_protection=True)}
            aborted_bp.assert_not_called()
            self.assertEqual((checks["github.branch_protection"].status, checks["github.branch_protection"].detail["fix_aborted"]), ("fail", True))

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


if __name__ == "__main__":
    unittest.main()
