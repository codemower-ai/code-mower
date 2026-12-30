from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from code_mower.doctor_checks.provider_review_hygiene import check_review_hygiene


class DoctorProviderReviewHygieneTests(unittest.TestCase):
    def test_merge_authority_lane_requires_stale_guard(self) -> None:
        check = check_review_hygiene(
            "devin",
            {
                "merge_authority": True,
                "review_hygiene": {},
            },
        )

        self.assertEqual(check.status, "fail")
        self.assertEqual(check.name, "provider.review_hygiene")
        self.assertEqual(check.lane, "devin")
        self.assertIn("workflow", check.detail["missing"])
        self.assertIn("token_env", check.detail["missing"])
        self.assertIn("code-mower init --preset team --apply", check.remediation)

    def test_template_defaults_do_not_satisfy_source_hygiene_requirement(self) -> None:
        check = check_review_hygiene(
            "codex",
            {},
            effective_lane={
                "merge_authority": True,
                "review_hygiene": {
                    "workflow": ".github/workflows/codex-clear-stale.yml",
                    "token_env": "GITHUB_TOKEN",
                },
            },
        )

        self.assertEqual(check.status, "fail")
        self.assertEqual(check.detail["missing"], ["workflow", "token_env"])
        self.assertIn("missing stale terminal-label guard config", check.message)

    def test_merge_authority_lane_warns_when_stale_guard_presence_unverified(self) -> None:
        check = check_review_hygiene(
            "codex",
            {
                "merge_authority": True,
                "review_hygiene": {
                    "workflow": ".github/workflows/codex-clear-stale.yml",
                    "token_env": "GITHUB_TOKEN",
                    "dispatch_workflow": "codex-audit-labeler.yml",
                    "trusted_authors": ["codex[bot]"],
                },
            },
        )

        self.assertEqual(check.status, "warn")
        self.assertIn("presence was not verified", check.message)
        self.assertEqual(check.detail["workflow"], ".github/workflows/codex-clear-stale.yml")
        self.assertEqual(check.detail["token_env"], "GITHUB_TOKEN")
        self.assertEqual(check.detail["dispatch_workflow"], "codex-audit-labeler.yml")
        self.assertEqual(check.detail["trusted_authors"], ["codex[bot]"])
        self.assertIsNone(check.detail["workflow_exists"])

    def test_merge_authority_lane_fails_when_configured_workflow_is_missing(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            check = check_review_hygiene(
                "codex",
                {
                    "merge_authority": True,
                    "review_hygiene": {
                        "workflow": ".github/workflows/codex-clear-stale.yml",
                        "token_env": "GITHUB_TOKEN",
                    },
                },
                repo_root=repo_root,
            )

        self.assertEqual(check.status, "fail")
        self.assertIn("configured but missing", check.message)
        self.assertEqual(check.detail["workflow_exists"], False)
        self.assertIn(".github/workflows/codex-clear-stale.yml", check.detail["workflow_path"])
        self.assertIn("code-mower init --preset team --apply", check.remediation)

    def test_starter_lane_warns_when_configured_workflow_is_missing(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            check = check_review_hygiene(
                "codex",
                {
                    "merge_authority": True,
                    "review_hygiene": {
                        "workflow": ".github/workflows/codex-clear-stale.yml",
                        "token_env": "GITHUB_TOKEN",
                    },
                },
                repo_root=repo_root,
                missing_workflow_is_warning=True,
            )

        self.assertEqual(check.status, "warn")
        self.assertIn("starter config", check.message)
        self.assertEqual(check.detail["workflow_exists"], False)
        self.assertTrue(check.detail["missing_workflow_is_warning"])
        self.assertIn("expected before generated workflows are applied", check.remediation)

    def test_merge_authority_lane_passes_when_configured_workflow_exists(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            workflow = repo_root / ".github/workflows/codex-clear-stale.yml"
            workflow.parent.mkdir(parents=True)
            workflow.write_text("name: clear stale\n", encoding="utf-8")

            check = check_review_hygiene(
                "codex",
                {
                    "merge_authority": True,
                    "review_hygiene": {
                        "workflow": ".github/workflows/codex-clear-stale.yml",
                        "token_env": "GITHUB_TOKEN",
                    },
                },
                repo_root=repo_root,
            )

        self.assertEqual(check.status, "pass")
        self.assertEqual(check.detail["workflow_exists"], True)
        self.assertEqual(check.detail["workflow_path"], str(workflow))

    def test_merge_authority_lane_rejects_custom_hygiene_token_until_template_supports_it(self) -> None:
        check = check_review_hygiene(
            "devin",
            {
                "merge_authority": True,
                "review_hygiene": {
                    "workflow": ".github/workflows/devin-clear-stale.yml",
                    "token_env": "DEVIN_AUDIT_LABEL_TOKEN",
                },
            },
        )

        self.assertEqual(check.status, "fail")
        self.assertEqual(check.detail["token_env"], "DEVIN_AUDIT_LABEL_TOKEN")
        self.assertEqual(check.detail["supported_token_env"], "GITHUB_TOKEN")
        self.assertIn("unsupported", check.message)

    def test_informational_lane_skips_stale_guard_requirement(self) -> None:
        check = check_review_hygiene(
            "gitar",
            {
                "merge_authority": False,
                "review_hygiene": {},
            },
        )

        self.assertEqual(check.status, "skip")
        self.assertEqual(check.lane, "gitar")
        self.assertIn("optional", check.message)

    def test_cloud_app_passes_without_clear_stale_workflow(self) -> None:
        cloud_cfg = {"gate": {"publisher": "cloud_app"}}
        with TemporaryDirectory() as tmp:
            check_repo = check_review_hygiene(
                "codex",
                {"merge_authority": True, "review_hygiene": {}},
                repo_root=Path(tmp),
                config=cloud_cfg,
            )
        check_no_root = check_review_hygiene(
            "codex",
            {"merge_authority": True},
            repo_root=None,
            config=cloud_cfg,
        )
        check_info = check_review_hygiene(
            "gitar",
            {"merge_authority": False},
            config=cloud_cfg,
        )

        for check in (check_repo, check_no_root):
            self.assertEqual(check.status, "pass")
            self.assertEqual(check.detail["gate_publisher"], "cloud_app")
            self.assertIn("Hosted Cloud Gate", check.message)
        self.assertEqual(check_info.status, "skip")

    def test_cloud_app_warns_when_candidate_gate_workflow_unreadable(self) -> None:
        cloud_cfg = {"gate": {"publisher": "cloud_app"}}
        with TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            gate_wf = repo_root / ".github/workflows/code-mower-gate.yml"
            gate_wf.parent.mkdir(parents=True)
            gate_wf.write_bytes(b"\xff\xfe\xfd")

            check = check_review_hygiene(
                "codex",
                {"merge_authority": True},
                repo_root=repo_root,
                config=cloud_cfg,
            )

        self.assertEqual(check.status, "warn")
        self.assertEqual(check.detail["gate_publisher"], "cloud_app")
        self.assertEqual(check.detail["unreadable_gate_workflows"], [".github/workflows/code-mower-gate.yml"])

    def test_cloud_app_warns_when_workflows_directory_unreadable(self) -> None:
        cloud_cfg = {"gate": {"publisher": "cloud_app"}}
        with TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            wf_dir = repo_root / ".github/workflows"
            wf_dir.mkdir(parents=True)
            with patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                check = check_review_hygiene(
                    "codex",
                    {"merge_authority": True},
                    repo_root=repo_root,
                    config=cloud_cfg,
                )

        self.assertEqual(check.status, "warn")
        self.assertEqual(check.detail["gate_publisher"], "cloud_app")
        self.assertEqual(check.detail["unreadable_gate_workflows"], [".github/workflows"])
        if os.name == "posix":
            with TemporaryDirectory() as tmp:
                repo_root = Path(tmp)
                wf_dir = repo_root / ".github/workflows"
                wf_dir.mkdir(parents=True)
                wf_dir.chmod(0o000)
                try:
                    perm_check = check_review_hygiene(
                        "codex",
                        {"merge_authority": True},
                        repo_root=repo_root,
                        config=cloud_cfg,
                    )
                finally:
                    wf_dir.chmod(0o755)
                if os.geteuid() != 0:
                    self.assertEqual(perm_check.status, "warn")
                    self.assertEqual(perm_check.detail["unreadable_gate_workflows"], [".github/workflows"])

    def test_cloud_app_passes_with_cloud_aware_reusable_caller(self) -> None:
        cloud_cfg = {"gate": {"publisher": "cloud_app"}}
        reusable_bodies = (
            "name: Code Mower\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v2.1.0\n",
            "name: Code Mower\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14.0\n    with:\n      gate_publisher: cloud_app\n",
        )
        for body in reusable_bodies:
            with TemporaryDirectory() as tmp:
                repo_root = Path(tmp)
                wf = repo_root / ".github/workflows/code-mower.yml"
                wf.parent.mkdir(parents=True)
                wf.write_text(body, encoding="utf-8")

                check = check_review_hygiene(
                    "codex",
                    {"merge_authority": True},
                    repo_root=repo_root,
                    config=cloud_cfg,
                )

            self.assertEqual(check.status, "pass")
            self.assertEqual(check.detail["gate_publisher"], "cloud_app")

    def test_cloud_app_fails_closed_when_competing_actions_gate_workflow_present(self) -> None:
        cloud_cfg = {"gate": {"publisher": "cloud_app"}}
        gate_bodies = {
            ".github/workflows/code-mower-gate.yml": (
                "name: gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - run: gh api -X POST repos/o/r/statuses/abc -f context=code-mower/gate -f state=success\n"
            ),
            ".github/workflows/custom-gate.yml": (
                "name: custom gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - run: gh api -X POST repos/o/r/statuses/abc -f context=code-mower/gate -f state=success\n"
            ),
            ".github/workflows/code-mower.yml": (
                "name: Code Mower\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.13.0\n"
            ),
            ".github/workflows/override-actions.yml": (
                "name: Code Mower\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v2.1.0\n"
                "    with:\n"
                "      gate_publisher: actions\n"
            ),
            ".github/workflows/prerelease-tag.yml": (
                "name: Code Mower\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14.0-rc1\n"
            ),
            ".github/workflows/floating-minor.yml": (
                "name: Code Mower\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.14\n"
            ),
            ".github/workflows/js-quoted-gate.yml": (
                "name: JS Quoted Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/github-script@v7\n"
                "        with:\n"
                '          script: |\n            await github.rest.repos.createCommitStatus({ "context": "code-mower/gate", state: "success" })\n'
            ),
            ".github/workflows/js-object-post.yml": (
                "name: JS Object Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/github-script@v7\n"
                "        with:\n"
                '          script: |\n            await github.request({ method: "POST", url: "/repos/o/r/statuses/abc", "context": "code-mower/gate" })\n'
            ),
        }
        for rel, body in gate_bodies.items():
            with TemporaryDirectory() as tmp:
                repo_root = Path(tmp)
                wf = repo_root / rel
                wf.parent.mkdir(parents=True)
                wf.write_text(body, encoding="utf-8")

                check = check_review_hygiene(
                    "codex",
                    {"merge_authority": True},
                    repo_root=repo_root,
                    config=cloud_cfg,
                )

            self.assertEqual(check.status, "fail", rel)
            self.assertEqual(check.detail["gate_publisher"], "cloud_app")
            self.assertEqual(check.detail["competing_gate_workflows"], [rel])
            self.assertIn("conflicts with competing Actions gate workflow", check.message)

    def test_cloud_app_warns_on_sha_pinned_reusable_and_unverified_js_status(self) -> None:
        cloud_cfg = {"gate": {"publisher": "cloud_app"}}
        cases = {
            ".github/workflows/sha-pinned.yml": (
                "name: Code Mower\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@" + ("a" * 40) + "\n"
            ),
            ".github/workflows/js-unrelated-obj.yml": (
                "name: JS Unrelated\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/github-script@v7\n"
                "        with:\n"
                "          script: |\n"
                "            const x = { context: 'code-mower/gate' };\n"
                "            await github.rest.repos.createCommitStatus({ context: 'ci/lint', state: 'success' })\n"
            ),
            ".github/workflows/js-dynamic-post.yml": (
                "name: JS Dynamic\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/github-script@v7\n"
                "        with:\n"
                "          script: |\n"
                "            await github.request({ method: 'POST', url: '/repos/o/r/statuses/abc', context: ctx })\n"
            ),
        }
        for rel, body in cases.items():
            with TemporaryDirectory() as tmp:
                repo_root = Path(tmp)
                wf = repo_root / rel
                wf.parent.mkdir(parents=True)
                wf.write_text(body, encoding="utf-8")

                check = check_review_hygiene(
                    "codex",
                    {"merge_authority": True},
                    repo_root=repo_root,
                    config=cloud_cfg,
                )

            self.assertEqual(check.status, "warn", rel)
            self.assertEqual(check.detail["gate_publisher"], "cloud_app")
            self.assertEqual(check.detail["unverified_gate_workflows"], [rel])

    def test_thin_reusable_gate_installation_passes_review_hygiene(self) -> None:
        with TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            wf = repo_root / ".github/workflows/code-mower.yml"
            wf.parent.mkdir(parents=True)
            wf.write_text(
                "name: Code Mower\non:\n  pull_request_target:\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v3.5.0\n"
                "    with:\n      runtime_ref: v3.5.0\n      lane_profile: thin\n",
                encoding="utf-8",
            )
            check = check_review_hygiene("codex", {"merge_authority": True}, repo_root=repo_root, profile_id="thin")
            self.assertEqual(check.status, "pass")
            self.assertTrue(check.detail["thin_gate_caller"])
            # Mismatched runtime_ref or missing synchronize trigger must not certify thin gate.
            for bad_body in (
                "name: Code Mower\non:\n  pull_request_target:\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v3.5.0\n"
                "    with:\n      runtime_ref: main\n      lane_profile: thin\n",
                "name: Code Mower\non:\n  pull_request_target:\n    types: [opened]\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v3.5.0\n"
                "    with:\n      runtime_ref: v3.5.0\n      lane_profile: thin\n",
            ):
                wf.write_text(bad_body, encoding="utf-8")
                bad_check = check_review_hygiene("codex", {"merge_authority": True}, repo_root=repo_root, profile_id="thin")
                self.assertEqual(bad_check.status, "fail")


if __name__ == "__main__":
    unittest.main()
