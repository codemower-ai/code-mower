from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from code_mower.doctor_checks.github import check_github_setup
from code_mower.doctor_checks.github_actions_policies import (
    _extract_triggers_stdlib,
    _extract_triggers_stdlib_checked,
    check_pull_request_target_policy,
    discover_pull_request_target_workflows,
    extract_workflow_triggers,
)
from code_mower.doctor_checks.github_api import _github_api_payload
from code_mower.doctor_checks.github_repo import GitHubRepoMetadata
from code_mower.doctor_checks.models import DoctorCheck, STATUS_PASS


ROOT = Path(__file__).resolve().parents[1]


def _write_standard_prt_workflows(repo_root: Path) -> None:
    workflows = repo_root / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "code-mower-gate.yml").write_text(
        "name: Code Mower gate\n"
        "on:\n"
        "  pull_request_target:\n"
        "    types: [opened, synchronize, labeled]\n"
        "  issue_comment:\n"
        "    types: [created, edited]\n"
        "  workflow_run:\n"
        "    workflows: ['Code Mower Local CLI Audits']\n"
        "    types: [completed]\n"
        "  workflow_dispatch:\n"
        "jobs:\n"
        "  gate:\n"
        "    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    (workflows / "local-audit-request.yml").write_text(
        "name: Code Mower Local Audit Request\n"
        "on:\n"
        "  pull_request_target:\n"
        "    types: [opened, synchronize, labeled]\n"
        "jobs:\n"
        "  request:\n"
        "    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    (workflows / "claude-clear-stale.yml").write_text(
        "name: Code Mower Claude Clear Stale Audits\n"
        "on:\n"
        "  pull_request_target:\n"
        "    types: [synchronize]\n"
        "  workflow_dispatch:\n"
        "jobs:\n"
        "  clear:\n"
        "    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    (workflows / "codex-clear-stale.yml").write_text(
        "name: Code Mower Codex Clear Stale Audits\n"
        "on:\n"
        "  pull_request_target:\n"
        "    types: [synchronize]\n"
        "  workflow_dispatch:\n"
        "jobs:\n"
        "  clear:\n"
        "    runs-on: ubuntu-latest\n",
        encoding="utf-8",
    )
    (workflows / "local-cli-audit.yml").write_text(
        "name: Code Mower Local CLI Audits\n"
        "on:\n"
        "  repository_dispatch:\n"
        "    types: [code-mower-local-review]\n"
        "jobs:\n"
        "  audit:\n"
        "    runs-on: self-hosted\n"
        "    steps:\n"
        "      - run: echo 'devin_cli:pull_request_target'\n",
        encoding="utf-8",
    )


def _full_active_policy(
    *,
    policy_id: int = 26284,
    enforcement: str = "active",
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    allowed_events: list[str] | None = None,
) -> dict[str, object]:
    return {
        "id": policy_id,
        "name": "Allow Code Mower pull_request_target workflows",
        "target": "actions",
        "source_type": "Repository",
        "source": "owner/repo",
        "enforcement": enforcement,
        "conditions": {
            "workflow_path": {
                "include": (
                    include
                    if include is not None
                    else [
                        ".github/workflows/code-mower-gate.yml",
                        ".github/workflows/local-audit-request.yml",
                        ".github/workflows/claude-clear-stale.yml",
                        ".github/workflows/codex-clear-stale.yml",
                    ]
                ),
                "exclude": exclude if exclude is not None else [],
            }
        },
        "rules": [
            {
                "type": "restrict_action_events",
                "parameters": {
                    "allowed_events": (
                        allowed_events
                        if allowed_events is not None
                        else [
                            "pull_request_target",
                            "issue_comment",
                            "workflow_run",
                            "workflow_dispatch",
                        ]
                    )
                },
            }
        ],
    }


class ActionsPullRequestTargetPolicyTests(unittest.TestCase):
    def test_extract_workflow_triggers_supports_all_yaml_on_forms(self) -> None:
        multiline_flow = (
            "name: Multiline Flow\n"
            "on: [\n"
            "  pull_request_target,\n"
            "  workflow_dispatch,\n"
            "]\n"
            "jobs:\n"
            "  a: {}\n"
        )
        zero_indent_seq = (
            "name: Zero Indent Seq\n"
            "on:\n"
            "- pull_request_target\n"
            "- issue_comment\n"
            "jobs:\n"
            "  a: {}\n"
        )
        nested_flow_1 = (
            "name: Nested Flow 1\n"
            "on: {pull_request_target: {}, workflow_dispatch: {}}\n"
            "jobs:\n"
            "  a: {}\n"
        )
        nested_flow_2 = (
            "name: Nested Flow 2\n"
            "on: {\n"
            "  workflow_dispatch: {inputs: {pr: {required: true}}},\n"
            "  pull_request_target: {types: [opened, synchronize]},\n"
            "}\n"
            "jobs:\n"
            "  a: {}\n"
        )
        indented_scalar = (
            "name: Indented Scalar\n"
            "on:\n"
            "  pull_request_target # comment\n"
            "jobs:\n"
            "  a: {}\n"
        )
        for parser in (extract_workflow_triggers, _extract_triggers_stdlib):
            with self.subTest(parser=parser.__name__):
                self.assertEqual(
                    parser("on: pull_request_target\njobs:\n  a: {}\n"),
                    ("pull_request_target",),
                )
                self.assertEqual(
                    parser("on: [pull_request_target, workflow_dispatch] # comment\n"),
                    ("pull_request_target", "workflow_dispatch"),
                )
                self.assertEqual(
                    parser(
                        "'on':\n  - pull_request_target\n  - issue_comment\njobs:\n  a: {}\n"
                    ),
                    ("pull_request_target", "issue_comment"),
                )
                self.assertEqual(
                    parser(multiline_flow),
                    ("pull_request_target", "workflow_dispatch"),
                )
                self.assertEqual(
                    parser(zero_indent_seq),
                    ("pull_request_target", "issue_comment"),
                )
                self.assertEqual(
                    parser(nested_flow_1),
                    ("pull_request_target", "workflow_dispatch"),
                )
                self.assertEqual(
                    parser(nested_flow_2),
                    ("workflow_dispatch", "pull_request_target"),
                )
                self.assertEqual(
                    parser(indented_scalar),
                    ("pull_request_target",),
                )
                self.assertEqual(
                    parser(
                        "on:\n  repository_dispatch:\njobs:\n  a:\n    steps:\n"
                        "      - run: echo pull_request_target\n"
                    ),
                    ("repository_dispatch",),
                )

    def test_fallback_parser_rejects_unsupported_block_scalar_and_multiline_scalars(self) -> None:
        self.assertIsNone(
            _extract_triggers_stdlib_checked("on:\n  |\n  pull_request_target\njobs:\n  a: {}\n")
        )
        self.assertIsNone(
            _extract_triggers_stdlib_checked(
                "on:\n  pull_request_target\n  workflow_dispatch\njobs:\n  a: {}\n"
            )
        )
        self.assertIsNone(
            _extract_triggers_stdlib_checked("on: |\n  pull_request_target\njobs:\n  a: {}\n")
        )

    def test_malformed_unbalanced_flow_workflow_warns_instead_of_skipping(self) -> None:
        malformed = "name: Bad\non: {pull_request_target: {types: [opened}\njobs:\n  a: {}\n"
        self.assertIsNone(_extract_triggers_stdlib_checked(malformed))
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            workflows = repo_root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "malformed.yml").write_text(malformed, encoding="utf-8")
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
            ) as api_mock:
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        api_mock.assert_not_called()
        self.assertEqual(check.status, "warn")
        self.assertEqual(
            check.detail["unreadable_workflows"],
            [{"workflow": ".github/workflows/malformed.yml", "error_type": "WorkflowParseError"}],
        )

    def test_invalid_unquoted_yaml_date_warns_without_crashing(self) -> None:
        invalid_date_workflow = (
            "name: Invalid Date\n"
            "on: pull_request_target\n"
            "env:\n"
            "  EXPIRES: 2026-02-30\n"
            "jobs:\n"
            "  a:\n"
            "    runs-on: ubuntu-latest\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            workflows = repo_root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "invalid-date.yml").write_text(
                invalid_date_workflow,
                encoding="utf-8",
            )
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=({"total_count": 0, "policies": []}, {"returncode": 0}),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        try:
            import yaml  # noqa: F401
        except ImportError:
            # Stdlib fallback does not construct calendar dates, so it still
            # discovers the pull_request_target workflow and checks policies.
            self.assertEqual(check.status, "fail")
        else:
            self.assertEqual(check.status, "warn")
            self.assertEqual(
                check.detail["unreadable_workflows"],
                [
                    {
                        "workflow": ".github/workflows/invalid-date.yml",
                        "error_type": "WorkflowParseError",
                    }
                ],
            )

    def test_permission_error_from_path_is_file_warns_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            workflows = repo_root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            blocked = workflows / "blocked.yml"
            blocked.write_text("on: pull_request_target\njobs: {}\n", encoding="utf-8")
            original_is_file = Path.is_file

            def flaky_is_file(self_path: Path) -> bool:
                if self_path.name == "blocked.yml":
                    raise PermissionError("permission denied")
                return original_is_file(self_path)

            with (
                mock.patch.object(Path, "is_file", flaky_is_file),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                ) as api_mock,
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        api_mock.assert_not_called()
        self.assertEqual(check.status, "warn")
        self.assertEqual(
            check.detail["unreadable_workflows"],
            [{"workflow": ".github/workflows/blocked.yml", "error_type": "PermissionError"}],
        )

    def test_discover_workflows_in_source_repo_ignores_non_prt_workflow(self) -> None:
        discovered = discover_pull_request_target_workflows(ROOT)
        paths = [wf.path for wf in discovered]
        self.assertEqual(
            paths,
            [
                ".github/workflows/antigravity-shadow-audit.yml",
                ".github/workflows/claude-clear-stale.yml",
                ".github/workflows/code-mower-gate.yml",
                ".github/workflows/codex-clear-stale.yml",
                ".github/workflows/local-audit-request.yml",
            ],
        )

    def test_missing_policy_fails_with_actionable_remediation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=({"total_count": 0, "policies": []}, {"returncode": 0}),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.name, "github.actions.pull_request_target_policy")
        self.assertEqual(check.status, "fail")
        self.assertIn("startup_failure", check.message)
        self.assertEqual(check.detail["active_policy_count"], 0)
        self.assertEqual(
            check.detail["missing_workflows"],
            [
                ".github/workflows/claude-clear-stale.yml",
                ".github/workflows/code-mower-gate.yml",
                ".github/workflows/codex-clear-stale.yml",
                ".github/workflows/local-audit-request.yml",
            ],
        )
        recommended = check.detail["recommended_policy"]
        self.assertEqual(recommended["enforcement"], "active")
        self.assertEqual(
            recommended["rules"][0]["parameters"]["allowed_events"],
            [
                "pull_request_target",
                "issue_comment",
                "workflow_run",
                "workflow_dispatch",
            ],
        )
        self.assertIn("repos/owner/repo/actions/policies", str(check.remediation))
        self.assertIn("pull_request_target", str(check.remediation))
        self.assertIn("workflow_dispatch", str(check.remediation))

    def test_remediation_shell_quotes_workflow_filename_with_apostrophe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            workflows = repo_root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "team's-audit.yml").write_text(
                "name: Team Audit\non: pull_request_target\njobs:\n  a: {}\n",
                encoding="utf-8",
            )
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=({"total_count": 0, "policies": []}, {"returncode": 0}),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "fail")
        match = re.search(r"`(gh api -X POST [^`]+)`", str(check.remediation))
        self.assertIsNotNone(match)
        assert match is not None
        tokens = shlex.split(match.group(1))
        self.assertEqual(tokens[:6], ["gh", "api", "-X", "POST", "repos/owner/repo/actions/policies", "--input"])
        self.assertEqual(tokens[6:8], ["-", "<<<"])
        self.assertEqual(len(tokens), 9)
        self.assertEqual(json.loads(tokens[8]), check.detail["recommended_policy"])

    def test_missing_policy_is_owner_action_warning_during_adoption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=({"total_count": 0, "policies": []}, {"returncode": 0}),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                    adoption=True,
                )

        self.assertEqual(check.status, "warn")
        self.assertTrue(check.detail["owner_action"])
        self.assertEqual(
            check.detail["owner_action_kind"],
            "github_actions_pull_request_target_policy",
        )

    def test_active_policy_covering_all_four_workflows_passes(self) -> None:
        summary_list = {
            "total_count": 1,
            "policies": [
                {
                    "id": 26284,
                    "name": "Allow Code Mower pull_request_target workflows",
                    "target": "actions",
                    "source_type": "Repository",
                    "source": "owner/repo",
                    "enforcement": "active",
                    "_links": {
                        "self": {
                            "href": "https://api.github.com/repos/owner/repo/actions/policies/26284"
                        }
                    },
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with (
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(summary_list, {"returncode": 0}),
                ),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_json",
                    return_value=(_full_active_policy(), {"returncode": 0}),
                ) as detail_mock,
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "pass")
        self.assertIn("4 installed pull_request_target workflow(s)", check.message)
        self.assertEqual(check.detail["matching_policy_ids"], [26284])
        self.assertEqual(check.detail["missing_workflows"], [])
        self.assertEqual(check.detail["missing_events_by_workflow"], {})
        detail_mock.assert_called_once_with(
            "/usr/bin/gh",
            "repos/owner/repo/actions/policies/26284",
            http_timeout=5,
        )

    def test_active_org_policy_with_all_wildcard_passes(self) -> None:
        org_summary = {
            "total_count": 1,
            "policies": [
                {
                    "id": 9901,
                    "name": "Org allow Code Mower",
                    "target": "actions",
                    "source_type": "Organization",
                    "source": "owner",
                    "enforcement": "active",
                    "_links": {
                        "self": {
                            "href": "https://api.github.com/orgs/owner/actions/policies/9901"
                        }
                    },
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with (
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(org_summary, {"returncode": 0}),
                ),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_json",
                    return_value=(
                        _full_active_policy(policy_id=9901, include=["~ALL"]),
                        {"returncode": 0},
                    ),
                ) as detail_mock,
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "pass")
        detail_mock.assert_called_once_with(
            "/usr/bin/gh",
            "orgs/owner/actions/policies/9901",
            http_timeout=5,
        )

    def test_partial_policy_missing_one_workflow_fails(self) -> None:
        partial_policy = _full_active_policy(
            include=[
                ".github/workflows/code-mower-gate.yml",
                ".github/workflows/local-audit-request.yml",
                ".github/workflows/claude-clear-stale.yml",
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=({"total_count": 1, "policies": [partial_policy]}, {"returncode": 0}),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "fail")
        self.assertEqual(
            check.detail["missing_workflows"],
            [".github/workflows/codex-clear-stale.yml"],
        )
        self.assertIn(".github/workflows/codex-clear-stale.yml", check.message)

    def test_partial_policy_missing_required_events_fails(self) -> None:
        narrow_policy = _full_active_policy(
            allowed_events=["pull_request_target"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=({"total_count": 1, "policies": [narrow_policy]}, {"returncode": 0}),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "fail")
        self.assertEqual(check.detail["missing_workflows"], [])
        self.assertEqual(
            check.detail["missing_events_by_workflow"][".github/workflows/code-mower-gate.yml"],
            ["issue_comment", "workflow_run", "workflow_dispatch"],
        )
        self.assertEqual(
            check.detail["missing_events_by_workflow"][".github/workflows/claude-clear-stale.yml"],
            ["workflow_dispatch"],
        )
        self.assertIn("missing allowed_events", check.message)
        self.assertEqual(len(check.detail["conflicting_policies"]), 1)
        self.assertEqual(check.detail["conflicting_policies"][0]["id"], 26284)
        self.assertIn("policy #26284", str(check.remediation))
        self.assertIn("intersect", str(check.remediation))
        self.assertNotIn("gh api -X POST", str(check.remediation))

    def test_conflicting_intersecting_policy_remediation_identifies_conflict(self) -> None:
        permissive = _full_active_policy(policy_id=100)
        restrictive = {
            "id": 777,
            "name": "Restrict org events",
            "target": "actions",
            "source_type": "Organization",
            "source": "owner",
            "enforcement": "active",
            "conditions": {
                "workflow_path": {
                    "include": ["~ALL"],
                    "exclude": [],
                }
            },
            "rules": [
                {
                    "type": "restrict_action_events",
                    "parameters": {
                        "allowed_events": ["pull_request_target", "workflow_dispatch"],
                    },
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=(
                    {"total_count": 2, "policies": [permissive, restrictive]},
                    {"returncode": 0},
                ),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "fail")
        self.assertEqual(
            [item["id"] for item in check.detail["conflicting_policies"]],
            [777],
        )
        self.assertIn("policy #777 ('Restrict org events')", str(check.remediation))
        self.assertNotIn("gh api -X POST", str(check.remediation))

    def test_customized_workflow_uses_parsed_triggers_not_hardcoded_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            workflows = repo_root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "code-mower-gate.yml").write_text(
                "name: Custom Gate\n"
                "on:\n"
                "  pull_request_target:\n"
                "    types: [opened, synchronize]\n"
                "  issue_comment:\n"
                "    types: [created]\n"
                "jobs:\n"
                "  gate:\n"
                "    runs-on: ubuntu-latest\n",
                encoding="utf-8",
            )
            policy = _full_active_policy(
                include=[".github/workflows/code-mower-gate.yml"],
                allowed_events=["pull_request_target", "issue_comment"],
            )
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=({"total_count": 1, "policies": [policy]}, {"returncode": 0}),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "pass")
        self.assertEqual(
            check.detail["required_events"],
            ["pull_request_target", "issue_comment"],
        )

    def test_recommended_policy_omits_absent_workflow_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            workflows = repo_root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "local-audit-request.yml").write_text(
                "name: Local Audit Request\n"
                "on:\n"
                "  pull_request_target:\n"
                "    types: [opened, synchronize]\n"
                "jobs:\n"
                "  request:\n"
                "    runs-on: ubuntu-latest\n",
                encoding="utf-8",
            )
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=({"total_count": 0, "policies": []}, {"returncode": 0}),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "fail")
        self.assertEqual(
            check.detail["recommended_policy"]["rules"][0]["parameters"]["allowed_events"],
            ["pull_request_target"],
        )
        self.assertNotIn("issue_comment", str(check.remediation))
        self.assertNotIn("workflow_run", str(check.remediation))
        self.assertNotIn("workflow_dispatch", str(check.remediation))

    def test_unreadable_non_utf8_workflow_warns_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            workflows = repo_root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "broken.yml").write_bytes(b"\xff\xfe\x00invalid-utf8")
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
            ) as api_mock:
                only_broken = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=(
                    {"total_count": 1, "policies": [_full_active_policy()]},
                    {"returncode": 0},
                ),
            ):
                with_covered_workflows = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        api_mock.assert_not_called()
        self.assertEqual(only_broken.status, "warn")
        self.assertEqual(
            only_broken.detail["unreadable_workflows"],
            [{"workflow": ".github/workflows/broken.yml", "error_type": "UnicodeDecodeError"}],
        )
        self.assertEqual(with_covered_workflows.status, "warn")
        self.assertEqual(
            with_covered_workflows.detail["unreadable_workflows"],
            [{"workflow": ".github/workflows/broken.yml", "error_type": "UnicodeDecodeError"}],
        )

    def test_inactive_policy_fails_with_enforcement_reason(self) -> None:
        disabled_policy = _full_active_policy(enforcement="disabled")
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=(
                    {"total_count": 1, "policies": [disabled_policy]},
                    {"returncode": 0},
                ),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "fail")
        self.assertEqual(check.detail["active_policy_count"], 0)
        self.assertEqual(check.detail["inactive_policy_count"], 1)
        self.assertIn("enforcement=active", check.message)

    def test_excluded_workflow_is_flagged_as_missing(self) -> None:
        excluding_policy = _full_active_policy(
            include=["~ALL"],
            exclude=[".github/workflows/codex-clear-stale.yml"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                return_value=(
                    {"total_count": 1, "policies": [excluding_policy]},
                    {"returncode": 0},
                ),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "fail")
        self.assertEqual(
            check.detail["missing_workflows"],
            [".github/workflows/codex-clear-stale.yml"],
        )

    def test_private_repo_skips_without_api_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
            ) as api_mock:
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/private-repo",
                    is_private=True,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "skip")
        self.assertEqual(check.detail["reason"], "private_repository")
        self.assertTrue(check.detail["private"])
        api_mock.assert_not_called()

    def test_skips_cleanly_when_no_prt_workflows_or_no_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_root = Path(tmp)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
            ) as api_mock:
                no_wf = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=empty_root,
                    http_timeout=5,
                )
                no_checkout = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=None,
                    http_timeout=5,
                )
                offline = check_pull_request_target_policy(
                    gh_path="",
                    slug="",
                    is_private=False,
                    repo_root=empty_root,
                    http_timeout=5,
                )

        self.assertEqual(no_wf.status, "skip")
        self.assertEqual(no_wf.detail["reason"], "no_pull_request_target_workflows")
        self.assertEqual(no_checkout.status, "skip")
        self.assertEqual(no_checkout.detail["reason"], "no_local_checkout")
        self.assertEqual(offline.status, "skip")
        self.assertEqual(offline.detail["reason"], "missing_github_target")
        api_mock.assert_not_called()

    def test_api_403_and_404_warn_gracefully_with_remediation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            for status_code in (403, 404):
                with self.subTest(http_status=status_code):
                    with mock.patch(
                        "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                        return_value=(
                            None,
                            {
                                "endpoint": "repos/owner/repo/actions/policies",
                                "returncode": 1,
                                "http_status": status_code,
                                "output_redacted": True,
                                "output_line_count": 1,
                            },
                        ),
                    ):
                        check = check_pull_request_target_policy(
                            gh_path="/usr/bin/gh",
                            slug="owner/repo",
                            is_private=False,
                            repo_root=repo_root,
                            http_timeout=5,
                        )

                    self.assertEqual(check.status, "warn")
                    self.assertIn(f"HTTP {status_code}", check.message)
                    self.assertTrue(check.detail["owner_action"])
                    self.assertIn("gh api repos/owner/repo/actions/policies", str(check.remediation))

    def test_policy_detail_403_warns_gracefully(self) -> None:
        summary_list = {
            "total_count": 1,
            "policies": [
                {
                    "id": 26284,
                    "name": "Allow Code Mower",
                    "target": "actions",
                    "enforcement": "active",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with (
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(summary_list, {"returncode": 0}),
                ),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_json",
                    return_value=(
                        None,
                        {
                            "endpoint": "repos/owner/repo/actions/policies/26284",
                            "returncode": 1,
                            "http_status": 403,
                            "output_redacted": True,
                            "output_line_count": 1,
                        },
                    ),
                ),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "warn")
        self.assertIn("could not inspect 1 active GitHub Actions policy", check.message)
        self.assertTrue(check.detail["owner_action"])

    def test_unread_second_active_policy_warns_instead_of_passing(self) -> None:
        summary_list = {
            "total_count": 2,
            "policies": [
                _full_active_policy(policy_id=26284),
                {
                    "id": 99999,
                    "name": "Org restriction policy",
                    "target": "actions",
                    "enforcement": "active",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with (
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(summary_list, {"returncode": 0}),
                ),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_json",
                    return_value=(
                        None,
                        {
                            "endpoint": "repos/owner/repo/actions/policies/99999",
                            "returncode": 1,
                            "http_status": 403,
                            "output_redacted": True,
                            "output_line_count": 1,
                        },
                    ),
                ),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "warn")
        self.assertIn("could not inspect 1 active GitHub Actions policy", check.message)
        self.assertEqual(len(check.detail["incomplete_policy_checks"]), 1)

    def test_incomplete_200_policy_detail_warns_instead_of_passing(self) -> None:
        summary_list = {
            "total_count": 2,
            "policies": [
                _full_active_policy(policy_id=26284),
                {
                    "id": 99998,
                    "name": "Org policy with incomplete detail response",
                    "target": "actions",
                    "enforcement": "active",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with (
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(summary_list, {"returncode": 0}),
                ),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_json",
                    return_value=(
                        {"id": 99998, "name": "Org policy", "enforcement": "active"},
                        {"returncode": 0},
                    ),
                ),
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "warn")
        self.assertIn("could not inspect 1 active GitHub Actions policy", check.message)
        self.assertEqual(
            check.detail["incomplete_policy_checks"],
            [
                {
                    "id": 99998,
                    "endpoint": "repos/owner/repo/actions/policies/99998",
                    "reason": "incomplete_policy_definition",
                }
            ],
        )

    def test_truncated_policy_listing_warns_instead_of_pass_or_fail(self) -> None:
        page_item = _full_active_policy(policy_id=26284)
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                side_effect=[
                    ({"total_count": 10, "policies": [page_item]}, {"returncode": 0}),
                    ({"total_count": 10, "policies": []}, {"returncode": 0}),
                ],
            ):
                empty_next_page = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                side_effect=[
                    (
                        {"total_count": 10, "policies": [_full_active_policy(policy_id=idx)]},
                        {"returncode": 0},
                    )
                    for idx in range(1, 7)
                ],
            ):
                hit_page_cap = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                side_effect=[
                    ({"total_count": 2, "policies": [page_item]}, {"returncode": 0}),
                    ({"total_count": 2, "policies": [page_item]}, {"returncode": 0}),
                ],
            ):
                duplicate_page = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                side_effect=[
                    ({"total_count": 2, "policies": [page_item]}, {"returncode": 0}),
                    ({"unexpected": "shape"}, {"returncode": 0}),
                ],
            ):
                malformed_next_page = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(empty_next_page.status, "warn")
        self.assertTrue(empty_next_page.detail["policies_check"]["truncated"])
        self.assertEqual(
            empty_next_page.detail["policies_check"]["truncation_reason"],
            "empty_page_before_total_count",
        )
        self.assertEqual(hit_page_cap.status, "warn")
        self.assertTrue(hit_page_cap.detail["policies_check"]["truncated"])
        self.assertEqual(
            hit_page_cap.detail["policies_check"]["truncation_reason"],
            "page_limit_reached",
        )
        self.assertEqual(duplicate_page.status, "warn")
        self.assertTrue(duplicate_page.detail["policies_check"]["truncated"])
        self.assertEqual(
            duplicate_page.detail["policies_check"]["truncation_reason"],
            "duplicate_policy_page",
        )
        self.assertEqual(duplicate_page.detail["policies_check"]["loaded_policy_count"], 1)
        self.assertEqual(duplicate_page.detail["policies_check"]["total_count"], 2)
        self.assertEqual(malformed_next_page.status, "warn")
        self.assertEqual(
            malformed_next_page.detail["policies_check"]["parse_error"],
            "missing_policies_list",
        )

    def test_complete_multi_page_policy_listing_passes(self) -> None:
        inactive_page1 = _full_active_policy(policy_id=1, enforcement="disabled")
        active_page2 = _full_active_policy(policy_id=2, enforcement="active")
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with mock.patch(
                "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                side_effect=[
                    ({"total_count": 2, "policies": [inactive_page1]}, {"returncode": 0}),
                    ({"total_count": 2, "policies": [active_page2]}, {"returncode": 0}),
                ],
            ):
                check = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(check.status, "pass")
        self.assertEqual(check.detail["policy_count"], 2)
        self.assertEqual(check.detail["matching_policy_ids"], [2])

    def test_array_form_multi_page_policy_listing_paginates_and_fails_closed_at_cap(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            page1 = [
                _full_active_policy(policy_id=1, enforcement="disabled"),
                _full_active_policy(policy_id=2, enforcement="disabled"),
            ]
            page2 = [_full_active_policy(policy_id=3, enforcement="active")]
            with (
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._POLICY_PAGE_SIZE",
                    2,
                ),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    side_effect=[(page1, {"returncode": 0}), (page2, {"returncode": 0})],
                ) as api_mock,
            ):
                complete = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

            with (
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._POLICY_PAGE_SIZE",
                    2,
                ),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    side_effect=[
                        (
                            [
                                _full_active_policy(policy_id=idx * 2, enforcement="disabled"),
                                _full_active_policy(policy_id=idx * 2 + 1, enforcement="active"),
                            ],
                            {"returncode": 0},
                        )
                        for idx in range(1, 7)
                    ],
                ),
            ):
                truncated = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

            with (
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._POLICY_PAGE_SIZE",
                    2,
                ),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    side_effect=[(page1, {"returncode": 0}), (page1, {"returncode": 0})],
                ),
            ):
                duplicate_array = check_pull_request_target_policy(
                    gh_path="/usr/bin/gh",
                    slug="owner/repo",
                    is_private=False,
                    repo_root=repo_root,
                    http_timeout=5,
                )

        self.assertEqual(complete.status, "pass")
        self.assertEqual(complete.detail["policy_count"], 3)
        self.assertEqual(complete.detail["matching_policy_ids"], [3])
        self.assertEqual(api_mock.call_count, 2)
        self.assertEqual(truncated.status, "warn")
        self.assertTrue(truncated.detail["policies_check"]["truncated"])
        self.assertEqual(
            truncated.detail["policies_check"]["truncation_reason"],
            "page_limit_reached",
        )
        self.assertEqual(truncated.detail["policies_check"]["loaded_policy_count"], 10)
        self.assertEqual(duplicate_array.status, "warn")
        self.assertEqual(
            duplicate_array.detail["policies_check"]["truncation_reason"],
            "duplicate_policy_page",
        )

    def test_github_api_payload_records_sanitized_http_status_only(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["gh", "api", "repos/owner/repo/actions/policies"],
            returncode=1,
            stdout='{"message":"Resource not accessible by integration","status":"403"}',
            stderr="gh: Resource not accessible by integration (HTTP 403)\n",
        )
        with mock.patch(
            "code_mower.doctor_checks.github_api.subprocess.run",
            return_value=completed,
        ):
            payload, detail = _github_api_payload(
                "/usr/bin/gh",
                "repos/owner/repo/actions/policies",
                http_timeout=5,
            )

        self.assertIsNone(payload)
        self.assertEqual(detail["http_status"], 403)
        self.assertTrue(detail["output_redacted"])
        self.assertNotIn("Resource not accessible", str(detail))

    def test_check_github_setup_matches_checkout_identity_and_local_path_env(self) -> None:
        dummy_pass = DoctorCheck(name="github.dummy", status=STATUS_PASS, message="ok")

        def fake_metadata(*, slug: str, **_kwargs: object):
            return (
                DoctorCheck(
                    name="github.repo.metadata",
                    status=STATUS_PASS,
                    message=f"{slug} is reachable (public repository)",
                ),
                GitHubRepoMetadata(
                    slug=slug,
                    is_private=False,
                    default_branch="main",
                    payload={"private": False, "default_branch": "main", "permissions": {"admin": True}},
                ),
            )

        with tempfile.TemporaryDirectory() as tmp_current, tempfile.TemporaryDirectory() as tmp_sibling:
            current_root = Path(tmp_current)
            sibling_root = Path(tmp_sibling)
            _write_standard_prt_workflows(current_root)
            _write_standard_prt_workflows(sibling_root)
            with (
                mock.patch.dict(os.environ, {"SIBLING_REPO_PATH": str(sibling_root)}),
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch("code_mower.doctor_checks.github.detect_repo_slug", return_value=""),
                mock.patch(
                    "code_mower.doctor_checks.github.check_repo_metadata",
                    side_effect=fake_metadata,
                ),
                mock.patch("code_mower.doctor_checks.github.check_repo_permissions", return_value=dummy_pass),
                mock.patch.multiple("code_mower.doctor_checks.github", check_commit_statuses_read=mock.Mock(return_value=dummy_pass), probe_github_app_secrets=mock.Mock(return_value={}), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy_pass)),
                mock.patch("code_mower.doctor_checks.github.check_actions_permissions", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_recent_actions_billing_blocks", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_actions_cost_sample", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_branch_protection", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_recent_pr_diff_median", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_human_automation_token", return_value=dummy_pass),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(
                        {"total_count": 1, "policies": [_full_active_policy()]},
                        {"returncode": 0},
                    ),
                ) as api_mock,
            ):
                checks = check_github_setup(
                    config={
                        "repositories": [
                            {"slug": "owner/unmatched", "default_branch": "main"},
                            {"slug": "owner/current", "default_branch": "main"},
                            {
                                "slug": "owner/sibling",
                                "default_branch": "main",
                                "local_path_env": "SIBLING_REPO_PATH",
                            },
                        ]
                    },
                    lanes=[],
                    http_timeout=5,
                    repo_root=current_root,
                    checkout_repo_slug="owner/current",
                )

        by_repo = {
            check.detail["repo"]: check
            for check in checks
            if check.name == "github.actions.pull_request_target_policy"
        }
        self.assertEqual(by_repo["owner/unmatched"].status, "skip")
        self.assertEqual(by_repo["owner/unmatched"].detail["reason"], "no_local_checkout")
        self.assertEqual(by_repo["owner/current"].status, "pass")
        self.assertEqual(by_repo["owner/sibling"].status, "pass")
        self.assertEqual(api_mock.call_count, 2)

    def test_check_github_setup_explicit_other_repo_skips_mismatched_checkout(self) -> None:
        dummy_pass = DoctorCheck(name="github.dummy", status=STATUS_PASS, message="ok")
        metadata = GitHubRepoMetadata(
            slug="other/repo",
            is_private=False,
            default_branch="main",
            payload={"private": False, "default_branch": "main", "permissions": {"admin": True}},
        )
        metadata_check = DoctorCheck(
            name="github.repo.metadata",
            status=STATUS_PASS,
            message="other/repo is reachable (public repository)",
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _write_standard_prt_workflows(repo_root)
            with (
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch(
                    "code_mower.doctor_checks.github.check_repo_metadata",
                    return_value=(metadata_check, metadata),
                ),
                mock.patch("code_mower.doctor_checks.github.check_repo_permissions", return_value=dummy_pass),
                mock.patch.multiple("code_mower.doctor_checks.github", check_commit_statuses_read=mock.Mock(return_value=dummy_pass), probe_github_app_secrets=mock.Mock(return_value={}), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy_pass)),
                mock.patch("code_mower.doctor_checks.github.check_actions_permissions", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_recent_actions_billing_blocks", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_actions_cost_sample", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_branch_protection", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_recent_pr_diff_median", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_human_automation_token", return_value=dummy_pass),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                ) as api_mock,
            ):
                checks = check_github_setup(
                    config={"repositories": [{"slug": "other/repo", "default_branch": "main"}]},
                    lanes=[],
                    http_timeout=5,
                    repo_root=repo_root,
                    repo_source="explicit",
                    checkout_repo_slug="owner/current",
                )

        policy_checks = [
            check
            for check in checks
            if check.name == "github.actions.pull_request_target_policy"
        ]
        self.assertEqual(len(policy_checks), 1)
        self.assertEqual(policy_checks[0].status, "skip")
        self.assertEqual(policy_checks[0].detail["reason"], "no_local_checkout")
        api_mock.assert_not_called()

    def test_explicit_repo_target_rejects_unverified_inherited_local_path_env(self) -> None:
        dummy_pass = DoctorCheck(name="github.dummy", status=STATUS_PASS, message="ok")
        metadata = GitHubRepoMetadata(
            slug="other/repo",
            is_private=False,
            default_branch="main",
            payload={"private": False, "default_branch": "main", "permissions": {"admin": True}},
        )
        metadata_check = DoctorCheck(
            name="github.repo.metadata",
            status=STATUS_PASS,
            message="other/repo is reachable (public repository)",
        )
        with tempfile.TemporaryDirectory() as tmp:
            inherited_dir = Path(tmp)
            _write_standard_prt_workflows(inherited_dir)
            with (
                mock.patch.dict(os.environ, {"INHERITED_REPO_PATH": str(inherited_dir)}),
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch("code_mower.doctor_checks.github.detect_repo_slug", return_value=""),
                mock.patch(
                    "code_mower.doctor_checks.github.check_repo_metadata",
                    return_value=(metadata_check, metadata),
                ),
                mock.patch("code_mower.doctor_checks.github.check_repo_permissions", return_value=dummy_pass),
                mock.patch.multiple("code_mower.doctor_checks.github", check_commit_statuses_read=mock.Mock(return_value=dummy_pass), probe_github_app_secrets=mock.Mock(return_value={}), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy_pass)),
                mock.patch("code_mower.doctor_checks.github.check_actions_permissions", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_recent_actions_billing_blocks", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_actions_cost_sample", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_branch_protection", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_recent_pr_diff_median", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_human_automation_token", return_value=dummy_pass),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                ) as api_mock,
            ):
                checks = check_github_setup(
                    config={
                        "repositories": [
                            {
                                "slug": "other/repo",
                                "default_branch": "main",
                                "local_path_env": "INHERITED_REPO_PATH",
                            }
                        ]
                    },
                    lanes=[],
                    http_timeout=5,
                    repo_root=inherited_dir,
                    repo_source="explicit",
                    checkout_repo_slug="",
                )

        policy_checks = [
            check
            for check in checks
            if check.name == "github.actions.pull_request_target_policy"
        ]
        self.assertEqual(len(policy_checks), 1)
        self.assertEqual(policy_checks[0].status, "skip")
        self.assertEqual(policy_checks[0].detail["reason"], "no_local_checkout")
        api_mock.assert_not_called()

    def test_git_remote_inferred_repo_prefers_verified_cwd_over_unverified_inherited_local_path_env(
        self,
    ) -> None:
        dummy_pass = DoctorCheck(name="github.dummy", status=STATUS_PASS, message="ok")
        metadata = GitHubRepoMetadata(
            slug="owner/inferred",
            is_private=False,
            default_branch="main",
            payload={"private": False, "default_branch": "main", "permissions": {"admin": True}},
        )
        metadata_check = DoctorCheck(
            name="github.repo.metadata",
            status=STATUS_PASS,
            message="owner/inferred is reachable (public repository)",
        )
        with tempfile.TemporaryDirectory() as tmp_inherited, tempfile.TemporaryDirectory() as tmp_cwd:
            inherited_dir = Path(tmp_inherited)
            cwd_dir = Path(tmp_cwd)
            # Inherited dir has an extra unrelated PRT workflow that cwd does NOT have.
            (inherited_dir / ".github" / "workflows").mkdir(parents=True)
            (inherited_dir / ".github" / "workflows" / "unrelated.yml").write_text(
                "on: pull_request_target\njobs:\n  a: {}\n",
                encoding="utf-8",
            )
            _write_standard_prt_workflows(cwd_dir)
            with (
                mock.patch.dict(os.environ, {"INHERITED_REPO_PATH": str(inherited_dir)}),
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch("code_mower.doctor_checks.github.detect_repo_slug", return_value=""),
                mock.patch(
                    "code_mower.doctor_checks.github.check_repo_metadata",
                    return_value=(metadata_check, metadata),
                ),
                mock.patch("code_mower.doctor_checks.github.check_repo_permissions", return_value=dummy_pass),
                mock.patch.multiple("code_mower.doctor_checks.github", check_commit_statuses_read=mock.Mock(return_value=dummy_pass), probe_github_app_secrets=mock.Mock(return_value={}), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy_pass)),
                mock.patch("code_mower.doctor_checks.github.check_actions_permissions", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_recent_actions_billing_blocks", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_actions_cost_sample", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_branch_protection", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_recent_pr_diff_median", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_human_automation_token", return_value=dummy_pass),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(
                        {"total_count": 1, "policies": [_full_active_policy()]},
                        {"returncode": 0},
                    ),
                ),
            ):
                checks = check_github_setup(
                    config={
                        "repositories": [
                            {
                                "slug": "owner/inferred",
                                "default_branch": "main",
                                "local_path_env": "INHERITED_REPO_PATH",
                            }
                        ]
                    },
                    lanes=[],
                    http_timeout=5,
                    repo_root=cwd_dir,
                    repo_source="git_remote",
                    checkout_repo_slug="owner/inferred",
                )

        policy_checks = [
            check
            for check in checks
            if check.name == "github.actions.pull_request_target_policy"
        ]
        self.assertEqual(len(policy_checks), 1)
        self.assertEqual(policy_checks[0].status, "pass")
        self.assertNotIn(
            ".github/workflows/unrelated.yml",
            policy_checks[0].detail["installed_workflows"],
        )

    def test_check_github_setup_resolves_git_toplevel_from_subdirectory(self) -> None:
        dummy_pass = DoctorCheck(name="github.dummy", status=STATUS_PASS, message="ok")
        metadata = GitHubRepoMetadata(
            slug="owner/subdir-repo",
            is_private=False,
            default_branch="main",
            payload={"private": False, "default_branch": "main", "permissions": {"admin": True}},
        )
        metadata_check = DoctorCheck(
            name="github.repo.metadata",
            status=STATUS_PASS,
            message="owner/subdir-repo is reachable (public repository)",
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            subprocess.run(["git", "-C", str(repo_root), "init", "-q"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_root),
                    "remote",
                    "add",
                    "origin",
                    "https://github.com/owner/subdir-repo.git",
                ],
                check=True,
            )
            _write_standard_prt_workflows(repo_root)
            nested_dir = repo_root / "packages" / "subapp"
            nested_dir.mkdir(parents=True)
            with (
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch(
                    "code_mower.doctor_checks.github.check_repo_metadata",
                    return_value=(metadata_check, metadata),
                ),
                mock.patch("code_mower.doctor_checks.github.check_repo_permissions", return_value=dummy_pass),
                mock.patch.multiple("code_mower.doctor_checks.github", check_commit_statuses_read=mock.Mock(return_value=dummy_pass), probe_github_app_secrets=mock.Mock(return_value={}), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy_pass)),
                mock.patch("code_mower.doctor_checks.github.check_actions_permissions", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_recent_actions_billing_blocks", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_actions_cost_sample", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_branch_protection", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_recent_pr_diff_median", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_human_automation_token", return_value=dummy_pass),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(
                        {"total_count": 1, "policies": [_full_active_policy()]},
                        {"returncode": 0},
                    ),
                ),
            ):
                checks = check_github_setup(
                    config={"repositories": [{"slug": "owner/subdir-repo", "default_branch": "main"}]},
                    lanes=[],
                    http_timeout=5,
                    repo_root=nested_dir,
                )

        policy_checks = [
            check
            for check in checks
            if check.name == "github.actions.pull_request_target_policy"
        ]
        self.assertEqual(len(policy_checks), 1)
        self.assertEqual(policy_checks[0].status, "pass")
        self.assertEqual(len(policy_checks[0].detail["installed_workflows"]), 4)

    def test_check_github_setup_uses_verified_fallback_cwd_with_external_config(self) -> None:
        dummy_pass = DoctorCheck(name="github.dummy", status=STATUS_PASS, message="ok")
        metadata = GitHubRepoMetadata(
            slug="owner/target-repo",
            is_private=False,
            default_branch="main",
            payload={"private": False, "default_branch": "main", "permissions": {"admin": True}},
        )
        metadata_check = DoctorCheck(
            name="github.repo.metadata",
            status=STATUS_PASS,
            message="owner/target-repo is reachable (public repository)",
        )
        with tempfile.TemporaryDirectory() as tmp_cfg, tempfile.TemporaryDirectory() as tmp_target:
            external_cfg_dir = Path(tmp_cfg)
            target_repo_root = Path(tmp_target)
            subprocess.run(["git", "-C", str(target_repo_root), "init", "-q"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(target_repo_root),
                    "remote",
                    "add",
                    "origin",
                    "https://github.com/owner/target-repo.git",
                ],
                check=True,
            )
            _write_standard_prt_workflows(target_repo_root)
            nested_cwd = target_repo_root / "src"
            nested_cwd.mkdir(parents=True)
            with (
                mock.patch("code_mower.doctor_checks.github.shutil.which", return_value="/usr/bin/gh"),
                mock.patch(
                    "code_mower.doctor_checks.github.check_repo_metadata",
                    return_value=(metadata_check, metadata),
                ),
                mock.patch("code_mower.doctor_checks.github.check_repo_permissions", return_value=dummy_pass),
                mock.patch.multiple("code_mower.doctor_checks.github", check_commit_statuses_read=mock.Mock(return_value=dummy_pass), probe_github_app_secrets=mock.Mock(return_value={}), check_trusted_bot_authors_human_owner=mock.Mock(return_value=dummy_pass)),
                mock.patch("code_mower.doctor_checks.github.check_actions_permissions", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_recent_actions_billing_blocks", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github._check_actions_cost_sample", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_branch_protection", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_recent_pr_diff_median", return_value=dummy_pass),
                mock.patch("code_mower.doctor_checks.github.check_human_automation_token", return_value=dummy_pass),
                mock.patch(
                    "code_mower.doctor_checks.github_actions_policies._github_api_payload",
                    return_value=(
                        {"total_count": 1, "policies": [_full_active_policy()]},
                        {"returncode": 0},
                    ),
                ),
            ):
                checks = check_github_setup(
                    config={"repositories": [{"slug": "owner/target-repo", "default_branch": "main"}]},
                    lanes=[],
                    http_timeout=5,
                    repo_root=external_cfg_dir,
                    repo_source="explicit",
                    fallback_checkout_root=nested_cwd,
                )

        policy_checks = [
            check
            for check in checks
            if check.name == "github.actions.pull_request_target_policy"
        ]
        self.assertEqual(len(policy_checks), 1)
        self.assertEqual(policy_checks[0].status, "pass")
        self.assertEqual(len(policy_checks[0].detail["installed_workflows"]), 4)


if __name__ == "__main__":
    unittest.main()
