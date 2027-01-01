"""Release hygiene tests for CLI surfaces, provider/doctor probes, cloud sync, and calibration."""

from __future__ import annotations

import unittest
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from code_mower import audit_progress
from code_mower import calibration as calibration_pkg
from code_mower import cloud as code_mower_cloud
from code_mower import code_mower_calibration
from code_mower import codex_audit_pr
from code_mower import cli as code_mower_cli
from code_mower import doctor
from code_mower import next_steps
from code_mower import productivity_report
from code_mower import provider_templates
from code_mower import secrets as code_mower_secrets
from code_mower import provider_runners
from code_mower.calibration import policy as calibration_policy
from code_mower.provider_registry import REFERENCE_PROVIDERS
from tests._release_hygiene_helpers import (
    _ReleaseHygieneBase,
    CURRENT_SPEC,
)


class ReleaseHygieneDocsAndCliTests(_ReleaseHygieneBase):
    def test_cli_command_registry_is_single_source_of_truth(self) -> None:
        self.assertEqual(
            tuple(code_mower_cli.COMMAND_HANDLERS),
            (
                "agent",
                "antigravity-cli",
                "app",
                "audit-findings",
                "blind-review",
                "board",
                "bootstrap",
                "builder",
                "builder-experiment",
                "calibration",
                "claude-audit",
                "claude-bounce",
                "checks",
                "cloud",
                "companion",
                "config",
                "context",
                "context-graph",
                "context-packs",
                "controller",
                "council",
                "coderabbit-cli",
                "codex-audit",
                "codex-audit-env-preflight",
                "codex-audit-schema-smoke",
                "decide",
                "devin-cli-audit",
                "doctor",
                "fleet",
                "gemini-cli",
                "gate",
                "gate-health",
                "github-app",
                "grok-build",
                "hermes-cli",
                "init",
                "lane-delivery",
                "lanes",
                "local-llm",
                "mcp",
                "migration",
                "merge-plan",
                "muse-cli",
                "next-steps",
                "package",
                "policy",
                "preflight",
                "prompts",
                "productivity",
                "providers",
                "release",
                "replay",
                "reviewer-metrics",
                "self-update",
                "session",
                "slack",
                "smoke",
                "stats",
                "telemetry",
                "tracker",
                "upgrade",
                "worker",
            ),
        )
        self.assertTrue(
            all(callable(handler) for handler in code_mower_cli.COMMAND_HANDLERS.values())
        )

    def test_cli_default_help_is_first_user_focused(self) -> None:
        self.assertEqual(
            code_mower_cli.CORE_COMMANDS,
            (
                "init", "doctor", "policy", "preflight", "council", "app", "worker", "upgrade", "gate",
                "replay", "board", "mcp", "smoke",
            ),
        )
        self.assertIs(code_mower_cli.FIRST_USER_COMMANDS, code_mower_cli.CORE_COMMANDS)
        out = StringIO()
        with redirect_stdout(out):
            exit_code = code_mower_cli.main(["--help"])

        self.assertEqual(exit_code, 0)
        help_text = out.getvalue()
        self.assertIn("Core commands:", help_text)
        self.assertIn("code-mower --help-all", help_text)
        self.assertNotIn("package-install-rehearsal", help_text)
        for command in code_mower_cli.FIRST_USER_COMMANDS:
            self.assertIn(f"  {command}", help_text)
        for hidden_command in code_mower_cli._advanced_commands():
            self.assertNotIn(f"  {hidden_command} ", help_text)
        self.assertIn("code-mower init --apply", help_text)
        self.assertIn("code-mower policy validate", help_text)
        self.assertIn("code-mower smoke", help_text)
        self.assertIn("code-mower doctor", help_text)
        self.assertIn("code-mower preflight --builder BUILDER", help_text)
        self.assertIn("code-mower worker pair --control-plane-url https://CLOUD-GATE-URL", help_text)
        self.assertIn("code-mower gate explain --pr NUMBER --repo OWNER/REPO", help_text)
        self.assertIn("code-mower upgrade --dry-run", help_text)
        self.assertNotIn("trailer-comment-labeler", help_text)
        self.assertNotIn("codex-audit-env-preflight", help_text)
        self.assertNotIn("claude-bounce", help_text)

    def test_cli_help_all_shows_operator_commands(self) -> None:
        out = StringIO()
        with redirect_stdout(out):
            exit_code = code_mower_cli.main(["--help-all"])

        self.assertEqual(exit_code, 0)
        help_text = out.getvalue()
        self.assertIn("Core commands:", help_text)
        self.assertIn("Optional integrations (plugin-ready):", help_text)
        self.assertIn("Legacy / internal workflow commands:", help_text)
        for command in code_mower_cli.COMMAND_HANDLERS:
            self.assertIn(f"  {command} ", help_text)
        self.assertNotIn("observe", help_text)

    def test_codex_audit_transport_commands_skip_git_repo_check(self) -> None:
        config = codex_audit_pr.AuditConfig(
            github_token="",
            repo_paths={},
            codex_cli_path="codex",
        )

        review_command = codex_audit_pr._codex_exec_command(
            config,
            "--sandbox",
            "read-only",
            "review",
        )
        self.assertNotIn("--skip-git-repo-check", review_command)

        transport_command = codex_audit_pr._codex_exec_command(
            config,
            "--sandbox",
            "read-only",
            "--output-schema",
            "schema.json",
            "-",
            skip_git_repo_check=True,
        )
        self.assertIn("--skip-git-repo-check", transport_command)
        self.assertLess(
            transport_command.index("--skip-git-repo-check"),
            transport_command.index("--sandbox"),
        )

    def test_codex_audit_preflight_requires_skip_git_repo_check_flag(self) -> None:
        def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if command == ["codex", "--version"]:
                return subprocess.CompletedProcess(command, 0, stdout="codex 0.140.0\n", stderr="")
            if command == ["codex", "exec", "--help"]:
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=(
                        "Usage: codex exec [OPTIONS] [PROMPT]\n"
                        "If `-` is used, read from stdin\n"
                        "--output-schema\n--output-last-message\n"
                    ),
                    stderr="",
                )
            if command == ["codex", "exec", "review", "--help"]:
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=(
                        "Usage: codex exec review [OPTIONS] [PROMPT]\n"
                        "If `-` is used, read from stdin\n"
                        "--base\n--output-last-message\n"
                    ),
                    stderr="",
                )
            raise AssertionError(f"unexpected command: {command}")

        config = codex_audit_pr.AuditConfig(
            github_token="",
            repo_paths={},
            codex_cli_path="codex",
        )
        with (
            mock.patch.object(
                codex_audit_pr,
                "_resolve_executable_path",
                return_value="codex",
            ),
            mock.patch.object(codex_audit_pr.subprocess, "run", side_effect=fake_run),
        ):
            with self.assertRaisesRegex(RuntimeError, "--skip-git-repo-check"):
                codex_audit_pr.preflight_codex_cli(config)

    def test_codex_audit_preflight_requires_plain_exec_stdin_prompt(self) -> None:
        def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if command == ["codex", "--version"]:
                return subprocess.CompletedProcess(command, 0, stdout="codex 0.140.0\n", stderr="")
            if command == ["codex", "exec", "--help"]:
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=(
                        "Usage: codex exec [OPTIONS]\n"
                        "--skip-git-repo-check\n"
                        "--output-schema\n"
                        "--output-last-message\n"
                    ),
                    stderr="",
                )
            if command == ["codex", "exec", "review", "--help"]:
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout="--base\n--output-last-message\n",
                    stderr="",
                )
            raise AssertionError(f"unexpected command: {command}")

        config = codex_audit_pr.AuditConfig(
            github_token="",
            repo_paths={},
            codex_cli_path="codex",
        )
        with (
            mock.patch.object(
                codex_audit_pr,
                "_resolve_executable_path",
                return_value="codex",
            ),
            mock.patch.object(codex_audit_pr.subprocess, "run", side_effect=fake_run),
        ):
            with self.assertRaisesRegex(RuntimeError, "codex exec - stdin prompt"):
                codex_audit_pr.preflight_codex_cli(config)

    def test_doctor_github_config_imports_models_from_canonical_module(self) -> None:
        source = (
            ROOT / "src/code_mower/doctor_checks/github_config.py"
        ).read_text(encoding="utf-8")

        self.assertIn(
            "from .models import DoctorCheck, STATUS_PASS, STATUS_WARN",
            source,
        )
        self.assertNotIn("from .common import DoctorCheck", source)

    def test_calibration_arm_catalog_is_packaged_and_explicit_lens_aware(self) -> None:
        arm_ids = {arm["arm_id"] for arm in calibration_pkg.default_arms()}

        self.assertIn("topology-baseline", arm_ids)
        self.assertIn("antigravity-doctrine-lens-fanout", arm_ids)
        self.assertEqual(
            calibration_pkg.DEFAULT_CLI_LANES,
            (
                "gemini_cli",
                "antigravity_cli",
                "hermes_cli",
                "coderabbit_cli",
                "grok_build",
                "muse_cli",
            ),
        )
        for rel in (
            "src/code_mower/calibration/arms.py",
            "src/code_mower/calibration/planning.py",
            "src/code_mower/calibration/results.py",
            "src/code_mower/calibration/run_results.py",
            "src/code_mower/calibration/overlap.py",
            "src/code_mower/calibration/effect_report.py",
            "src/code_mower/calibration/run_status.py",
            "src/code_mower/calibration/truth.py",
        ):
            self.assertTrue((ROOT / rel).is_file(), rel)

    def test_provider_runner_github_token_helper_reads_stdin_and_clears_env(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"GITHUB_TOKEN": "env-token", "GH_TOKEN": "gh-token"},
            clear=False,
        ):
            token = provider_runners.resolve_github_token_from_stdin_or_env(
                True,
                stdin=StringIO("stdin-token\n"),
            )
            self.assertEqual(token, "stdin-token")
            self.assertNotIn("GITHUB_TOKEN", os.environ)
            self.assertNotIn("GH_TOKEN", os.environ)

    def test_provider_runner_github_token_helper_legacy_env_path(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"GITHUB_TOKEN": "env-token", "GH_TOKEN": "gh-token"},
            clear=False,
        ):
            token = provider_runners.resolve_github_token_from_stdin_or_env(False)
            self.assertEqual(token, "env-token")
            self.assertNotIn("GITHUB_TOKEN", os.environ)
            self.assertNotIn("GH_TOKEN", os.environ)

    def test_doctor_preflight_applies_v05_first_run_defaults(self) -> None:
        args = Namespace(
            v05=False,
            preflight=True,
            easy=False,
            profile=None,
            probe_runtime=False,
            github=False,
            cloud=False,
        )

        doctor._apply_first_run_defaults(args)

        self.assertTrue(args.easy)
        self.assertEqual(args.profile, "recommended")
        self.assertTrue(args.probe_runtime)
        self.assertTrue(args.github)
        self.assertTrue(args.cloud)

    def test_cloud_upload_dry_run_does_not_require_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            report = work / "reviewer-value-report.md"
            report.write_text("# Reviewer Value Report\n\nNo findings.\n", encoding="utf-8")
            bundle = work / "bundle"

            export_out = StringIO()
            with redirect_stdout(export_out):
                export_code = code_mower_cloud.main(
                    [
                        "export",
                        "--report",
                        f"value-report={report}",
                        "--repo-slug",
                        "owner/repo",
                        "--output-dir",
                        str(bundle),
                        "--anonymous",
                        "--json",
                    ]
                )
            self.assertEqual(export_code, 0)
            self.assertEqual(
                json.loads(export_out.getvalue())["mode"],
                "cloud-export",
            )

            upload_out = StringIO()
            with mock.patch.dict(os.environ, {"CODE_MOWER_CLOUD_TOKEN": ""}, clear=False):
                with redirect_stdout(upload_out):
                    upload_code = code_mower_cloud.main(
                        [
                            "upload",
                            str(bundle),
                            "--dry-run",
                            "--json",
                        ]
                    )

            self.assertEqual(upload_code, 0)
            payload = json.loads(upload_out.getvalue())
            self.assertEqual(payload["mode"], "cloud-upload-dry-run")
            self.assertFalse(payload["would_upload"])
            self.assertEqual(payload["report_count"], 1)

    def test_cloud_catch_up_dry_run_builds_workflow_events_without_git_refs(self) -> None:
        fake_runs = [
            {
                "databaseId": 123,
                "name": "CI",
                "status": "completed",
                "conclusion": "success",
                "event": "push",
                "headBranch": "secret-feature-name",
                "headSha": "abc123",
                "createdAt": "2026-06-15T00:00:00Z",
                "updatedAt": "2026-06-15T00:01:00Z",
                "url": "https://github.com/owner/repo/actions/runs/123",
            }
        ]

        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            out = StringIO()
            completed = subprocess.CompletedProcess(
                ["gh", "run", "list"],
                0,
                stdout=json.dumps(fake_runs),
                stderr="",
            )
            with mock.patch.object(subprocess, "run", return_value=completed):
                with mock.patch.dict(os.environ, {"CODE_MOWER_CLOUD_TOKEN": ""}, clear=False):
                    with redirect_stdout(out):
                        code = code_mower_cloud.main(
                            [
                                "catch-up",
                                "--repo-slug",
                                "owner/repo",
                                "--output-dir",
                                str(bundle),
                                "--json",
                            ]
                        )
            manifest = json.loads(
                (bundle / "code-mower-cloud-bundle.json").read_text(encoding="utf-8")
            )

        self.assertEqual(code, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["mode"], "cloud-catch-up")
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["run_count"], 1)
        self.assertEqual(result["catch_up"]["provenance"], "imported_history")
        self.assertTrue(result["catch_up"]["history_only"])
        self.assertFalse(result["catch_up"]["calibration_evidence"])
        self.assertIn("activity context", result["catch_up"]["trust_guidance"]["use_for"])
        self.assertIn(
            "lane promotion",
            result["catch_up"]["trust_guidance"]["do_not_use_for"],
        )
        self.assertEqual(result["catch_up"]["workflow_counts"], {"CI": 1})
        self.assertEqual(result["catch_up"]["conclusion_counts"], {"success": 1})
        self.assertEqual(result["export"]["event_count"], 1)
        self.assertFalse(result["upload"]["would_upload"])
        event = manifest["events"][0]
        self.assertEqual(event["event_type"], "workflow_run")
        self.assertEqual(event["repo_slug"], "owner/repo")
        self.assertEqual(event["source"], "github-actions-catch-up")
        self.assertEqual(event["status"], "success")
        self.assertNotIn("head_branch", event["dimensions"])
        self.assertNotIn("head_sha", event["dimensions"])

    def test_cloud_catch_up_can_include_git_refs_explicitly(self) -> None:
        fake_runs = [
            {
                "databaseId": 456,
                "name": "Dogfood",
                "status": "completed",
                "conclusion": "success",
                "event": "push",
                "headBranch": "main",
                "headSha": "def456",
                "createdAt": "2026-06-15T00:00:00Z",
                "updatedAt": "2026-06-15T00:01:00Z",
                "url": "https://github.com/owner/repo/actions/runs/456",
            }
        ]

        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            completed = subprocess.CompletedProcess(
                ["gh", "run", "list"],
                0,
                stdout=json.dumps(fake_runs),
                stderr="",
            )
            with mock.patch.object(subprocess, "run", return_value=completed):
                with redirect_stdout(StringIO()):
                    code = code_mower_cloud.main(
                        [
                            "catch-up",
                            "--repo-slug",
                            "owner/repo",
                            "--output-dir",
                            str(bundle),
                            "--include-git-ref",
                            "--json",
                        ]
                    )
            manifest = json.loads(
                (bundle / "code-mower-cloud-bundle.json").read_text(encoding="utf-8")
                )

        self.assertEqual(code, 0)
        event = manifest["events"][0]
        self.assertEqual(event["dimensions"]["head_branch"], "main")
        self.assertEqual(event["dimensions"]["head_sha"], "def456")

    def test_dev_python_wrapper_is_executable(self) -> None:
        wrapper = ROOT / "scripts/dev-python"
        self.assertTrue(wrapper.exists())
        self.assertTrue(os.access(wrapper, os.X_OK))

    def test_dev_python_wrapper_runs_supported_python(self) -> None:
        completed = subprocess.run(
            [
                str(ROOT / "scripts/dev-python"),
                "-c",
                "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)",
            ],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_dev_python_wrapper_rejects_unsupported_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_python = Path(tmp) / "python-old"
            fake_python.write_text(
                """#!/usr/bin/env bash
if [[ "$1" == "-" ]]; then
  exit 1
fi
exit 1
""",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            completed = subprocess.run(
                [str(ROOT / "scripts/dev-python"), "--version"],
                cwd=tmp,
                env={"CODE_MOWER_PYTHON": str(fake_python), "PATH": os.defpath},
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Python 3.12+", completed.stderr)

    def test_direct_cli_execution_points_to_package_or_dev_wrapper(self) -> None:
        completed = subprocess.run(
            [sys.executable, str(ROOT / "src/code_mower/cli.py"), "--version"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn(f"pipx install {CURRENT_SPEC}", completed.stderr)
        self.assertIn("scripts/dev-python -m venv .venv", completed.stderr)
        self.assertIn(".venv/bin/code-mower", completed.stderr)
        self.assertNotIn("PYTHONPATH=src", completed.stderr)

    def test_provider_registry_uses_package_relative_profile_import(self) -> None:
        text = (ROOT / "src/code_mower/provider_registry.py").read_text(
            encoding="utf-8",
        )

        self.assertIn("from . import local_llm_profiles", text)
        self.assertNotIn("from tools import local_llm_profiles", text)
        self.assertNotIn("direct repo execution fallback", text)

    def test_public_demo_calibration_artifacts_are_parseable_and_sanitized(self) -> None:
        demo_dir = ROOT / "examples/demo-calibration"
        required = {
            "README.md",
            "calibration-corpus.json",
            "lane-policy.json",
            "reviewer-metrics.json",
            "reviewer-value-report.md",
        }
        self.assertTrue(demo_dir.is_dir())
        self.assertTrue(required.issubset({path.name for path in demo_dir.iterdir()}))

        for rel_path in (
            "calibration-corpus.json",
            "lane-policy.json",
            "reviewer-metrics.json",
        ):
            with self.subTest(rel_path=rel_path):
                json.loads(demo_dir.joinpath(rel_path).read_text(encoding="utf-8"))
        metrics = json.loads(
            demo_dir.joinpath("reviewer-metrics.json").read_text(encoding="utf-8")
        )
        policy = json.loads(demo_dir.joinpath("lane-policy.json").read_text(encoding="utf-8"))
        self.assertEqual(metrics["mode"], "reviewer-metrics")
        self.assertIn("codex-audit", metrics["profiles"])
        self.assertEqual(policy["mode"], "code-mower-lane-policy")
        self.assertIn("codex-audit", policy["policies"])

        public_text = "\n".join(
            path.read_text(encoding="utf-8")
            for path in sorted(demo_dir.iterdir())
            if path.is_file()
        )
        self.assertIn("known-clean", public_text)
        self.assertIn("known-blocked", public_text)
        self.assertIn("metadata", public_text)
        forbidden_fragments = (
            "/" + "Users/",
            "/private" + "/tmp",
            "raw diffs included",
            "raw transcripts included",
        )
        for fragment in forbidden_fragments:
            with self.subTest(fragment=fragment):
                self.assertNotIn(fragment, public_text)

    def test_public_board_demo_artifacts_are_parseable_and_sanitized(self) -> None:
        demo_dir = ROOT / "examples/board-demo"
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        quickstart = (ROOT / "docs/quickstart.md").read_text(encoding="utf-8")
        required = {"README.md", "board-events.jsonl", "reviewer-spend.json"}
        self.assertTrue(demo_dir.is_dir())
        self.assertTrue(required.issubset({path.name for path in demo_dir.iterdir()}))
        self.assertIn("examples/board-demo/README.md", readme)
        self.assertIn("../examples/board-demo/README.md", quickstart)

        raw_lines = [
            line
            for line in (demo_dir / "board-events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        events = [json.loads(line) for line in raw_lines]
        spend = json.loads((demo_dir / "reviewer-spend.json").read_text(encoding="utf-8"))
        report = productivity_report.build_report(
            repo="example/widget-service",
            repo_path=demo_dir,
            store_path=demo_dir / "board-events.jsonl",
            spend_path=demo_dir / "reviewer-spend.json",
        )
        public_text = "\n".join(path.read_text(encoding="utf-8") for path in sorted(demo_dir.iterdir()))

        self.assertEqual(len(events), 2)
        for event in events:
            self.assertEqual(event["schema"], "code_mower.boardEvent.v1")
            self.assertEqual(event["type"], "status_snapshot")
            self.assertEqual(event["repo"], "example/widget-service")
            self.assertEqual(event["snapshot"]["schema"], "code_mower.laneStatus.v1")
            self.assertIsInstance(event["snapshot"]["remote"]["pull_requests"], list)
        blocked_labels = {
            label
            for event in events
            for pr in event["snapshot"]["remote"]["pull_requests"]
            for label in pr["labels"]["blocked"]
        }
        self.assertIn("codex-audit-blocked", blocked_labels)
        self.assertTrue(report["source"]["board_events"]["available"])
        self.assertEqual(report["source"]["board_events"]["event_count"], 2)
        self.assertEqual(report["source"]["board_events"]["used_events"], 2)
        self.assertEqual(report["metrics"]["audit_blocked_count"], 1)
        self.assertEqual(report["metrics"]["audit_pass_count"], 2)
        self.assertEqual(spend["schema"], "code_mower.reviewerSpend.v1")
        self.assertIn(
            ("codex-audit", "BLOCKED"),
            {(entry["lane"], entry["verdict"]) for entry in spend["runs"]},
        )
        self.assertIn(
            "claude-audit",
            {group["lane"] for group in report["spend"]["by_lane"]},
        )
        self.assertIn("metadata-only", public_text)
        self.assertNotIn("/" + "Users/", public_text)
        self.assertNotIn("/private" + "/tmp", public_text)

    def test_public_demo_calibration_generates_expected_value_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "reviewer-value-report.md"
            code = code_mower_calibration.main(
                [
                    "value-report",
                    str(ROOT / "examples/demo-calibration/calibration-corpus.json"),
                    "--output",
                    str(output),
                ]
            )
            self.assertEqual(code, 0)
            report = output.read_text(encoding="utf-8")

        self.assertIn("Corpus: `demo-two-pr-calibration`", report)
        self.assertIn("| `codex-audit` | 2 | 1 | 0 | 1.0 | 1 | 1/0", report)
        self.assertIn("| `claude-audit` | 2 | 1 | 0 | 1.0 | 1 | 1/0", report)
        self.assertIn("| `experimental-lens` | 2 | 0 | 1 | 0.0 | 0 | 0/1", report)

    def test_calibration_policy_seam_classifies_lane_roles(self) -> None:
        report = calibration_policy.build_lane_policy_report(
            {
                "mode": "reviewer-metrics",
                "profiles": {
                    "codex": {
                        "useful_rate": 0.75,
                        "useful_findings": 12,
                        "known_disposition_count": 12,
                        "known_clean_pass_runs": 3,
                        "known_blocked_runs": 2,
                        "known_blocked_caught_runs": 2,
                    },
                    "operability": {
                        "useful_rate": 0.5,
                        "useful_findings": 2,
                        "known_disposition_count": 4,
                        "known_clean_pass_runs": 2,
                        "review_classes": ["general", "ops"],
                        "useful_review_classes": ["ops"],
                    },
                    "noisy": {
                        "useful_rate": 0.2,
                        "useful_findings": 1,
                        "known_disposition_count": 5,
                        "known_clean_pass_runs": 0,
                        "blocking_false_positive_runs": 1,
                    },
                },
            }
        )

        self.assertEqual(report["mode"], "code-mower-lane-policy")
        policies = report["policies"]
        self.assertEqual(policies["codex"]["classification"], "merge_gate_candidate")
        self.assertEqual(policies["codex"]["recommended_role"], "merge_gate_eligible")
        self.assertEqual(
            policies["operability"]["classification"],
            "selective_trigger_candidate",
        )
        self.assertEqual(
            policies["operability"]["automatic_trigger"],
            "matching_review_class_only",
        )
        self.assertEqual(policies["operability"]["suggested_trigger_classes"], ["ops"])
        self.assertEqual(policies["noisy"]["classification"], "informational")
        self.assertIn(
            "has known-clean blocking false positives",
            policies["noisy"]["reasons"],
        )

    def test_command_redaction_masks_secret_arguments(self) -> None:
        command = [
            "provider",
            "--api-key",
            "sk-real-secret",
            "token=abc12345678901234567890",
            "--safe",
            "value",
        ]
        self.assertEqual(
            audit_progress.redact_command(command),
            [
                "provider",
                "--api-key",
                "REDACTED",
                "token=REDACTED",
                "--safe",
                "value",
            ],
        )

    def test_secret_file_assignment_parser_accepts_supported_name(self) -> None:
        result = code_mower_secrets.parse_secret_file_text(
            "export GEMINI_API_KEY='abc123'\n",
            supported_env_names=code_mower_secrets.GEMINI_SECRET_ENV_NAMES,
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.value, "abc123")
        self.assertEqual(result.assignment_name, "GEMINI_API_KEY")

    def test_secret_file_assignment_parser_rejects_unsupported_secret_name(self) -> None:
        result = code_mower_secrets.parse_secret_file_text(
            "OTHER_API_KEY='abc123'\n",
            supported_env_names=code_mower_secrets.GEMINI_SECRET_ENV_NAMES,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.rejected_assignment_name, "OTHER_API_KEY")

    def test_doctor_auth_probe_detail_redacts_output_content(self) -> None:
        detail = doctor._auth_probe_output_detail("email@example.com\nscope repo\n")
        self.assertEqual(detail, {"output_redacted": True, "output_line_count": 2})

    def test_doctor_json_probe_classifies_provider_auth_failure(self) -> None:
        payload = json.dumps(
            {
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "api_error_status": 401,
                "result": "Invalid authentication credentials",
            }
        )

        status, message, detail = doctor._evaluate_json_probe(
            {
                "doctor_probe_error_fields": ("is_error", "api_error_status"),
                "doctor_probe_expect_json_field": "result",
                "doctor_probe_expect_json_value": "ok",
            },
            payload,
            returncode=0,
        )

        self.assertEqual(status, doctor.STATUS_WARN)
        self.assertEqual(message, "probe reported provider authentication failure")
        self.assertTrue(detail["auth_error_detected"])
        self.assertEqual(detail["auth_status_code"], "401")
        self.assertEqual(detail["auth_status_field"], "api_error_status")
        self.assertIn("api_error_status", detail["dirty_error_fields"])
        self.assertNotIn("Invalid authentication credentials", json.dumps(detail))

    def test_doctor_json_probe_classifies_nonzero_provider_auth_failure(self) -> None:
        payload = json.dumps(
            {
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "api_error_status": 401,
                "result": "Invalid authentication credentials",
            }
        )

        status, message, detail = doctor._evaluate_json_probe(
            {
                "doctor_probe_error_fields": ("is_error", "api_error_status"),
                "doctor_probe_expect_json_field": "result",
                "doctor_probe_expect_json_value": "ok",
            },
            payload,
            returncode=1,
        )

        self.assertEqual(status, doctor.STATUS_WARN)
        self.assertEqual(message, "probe reported provider authentication failure")
        self.assertTrue(detail["auth_error_detected"])
        self.assertEqual(detail["auth_status_code"], "401")
        self.assertEqual(detail["auth_status_field"], "api_error_status")

    def test_doctor_json_probe_classifies_configured_auth_status_field(self) -> None:
        payload = json.dumps(
            {
                "is_error": True,
                "status_code": 403,
                "result": "Forbidden",
            }
        )

        status, message, detail = doctor._evaluate_json_probe(
            {
                "doctor_probe_error_fields": ("is_error", "status_code"),
                "doctor_probe_auth_status_fields": ("status_code",),
                "doctor_probe_expect_json_field": "result",
                "doctor_probe_expect_json_value": "ok",
            },
            payload,
            returncode=1,
        )

        self.assertEqual(status, doctor.STATUS_WARN)
        self.assertEqual(message, "probe reported provider authentication failure")
        self.assertTrue(detail["auth_error_detected"])
        self.assertEqual(detail["auth_status_code"], "403")
        self.assertEqual(detail["auth_status_field"], "status_code")

    def test_doctor_json_probe_auth_status_field_can_be_status_only(self) -> None:
        payload = json.dumps(
            {
                "is_error": True,
                "status_code": 401,
                "result": "Unauthorized",
            }
        )

        status, message, detail = doctor._evaluate_json_probe(
            {
                "doctor_probe_error_fields": ("is_error",),
                "doctor_probe_auth_status_fields": ("status_code",),
                "doctor_probe_expect_json_field": "result",
                "doctor_probe_expect_json_value": "ok",
            },
            payload,
            returncode=1,
        )

        self.assertEqual(status, doctor.STATUS_WARN)
        self.assertEqual(message, "probe reported provider authentication failure")
        self.assertTrue(detail["auth_error_detected"])
        self.assertEqual(detail["auth_status_code"], "401")
        self.assertEqual(detail["auth_status_field"], "status_code")
        self.assertEqual(detail["dirty_error_fields"], ["is_error"])

    def test_doctor_json_probe_does_not_copy_verbatim_auth_status_text(self) -> None:
        payload = json.dumps(
            {
                "is_error": True,
                "api_error_status": "401 token for person@example.com expired",
                "result": "Invalid authentication credentials",
            }
        )

        status, message, detail = doctor._evaluate_json_probe(
            {
                "doctor_probe_error_fields": ("is_error", "api_error_status"),
                "doctor_probe_expect_json_field": "result",
                "doctor_probe_expect_json_value": "ok",
            },
            payload,
            returncode=1,
        )

        self.assertEqual(status, doctor.STATUS_WARN)
        self.assertEqual(message, "probe reported provider authentication failure")
        self.assertTrue(detail["auth_error_detected"])
        detail_json = json.dumps(detail)
        self.assertNotIn("person@example.com", detail_json)
        self.assertNotIn("expired", detail_json)
        self.assertNotIn("auth_status_code", detail)

    def test_doctor_json_probe_ignores_unconfigured_auth_status_field(self) -> None:
        payload = json.dumps(
            {
                "api_error_status": 401,
                "result": "ok",
            }
        )

        status, message, detail = doctor._evaluate_json_probe(
            {
                "doctor_probe_error_fields": ("is_error",),
                "doctor_probe_auth_status_fields": (),
                "doctor_probe_expect_json_field": "result",
                "doctor_probe_expect_json_value": "ok",
            },
            payload,
            returncode=0,
        )

        self.assertEqual(status, doctor.STATUS_PASS)
        self.assertEqual(message, "auth smoke probe succeeded")
        self.assertNotIn("auth_error_detected", detail)
        self.assertNotIn("auth_status_code", detail)

    def test_doctor_claude_auth_failure_remediation_uses_real_prompt_smoke(self) -> None:
        remediation = doctor._local_cli_probe_remediation(
            "claude",
            ("--print", "--output-format", "json", "Reply with exactly: ok"),
            {"provider": "claude"},
            auth_error_detected=True,
        )

        self.assertIn("claude auth status", remediation)
        self.assertIn('claude -p "Reply with exactly: ok" --output-format json', remediation)
        self.assertIn("returns 401", remediation)

    def test_doctor_v05_preset_sets_early_adopter_checks(self) -> None:
        import argparse

        args = argparse.Namespace(
            v05=True,
            preflight=False,
            easy=False,
            profile=None,
            probe_runtime=False,
            github=False,
            cloud=False,
        )

        doctor._apply_first_run_defaults(args)

        self.assertTrue(args.easy)
        self.assertEqual(args.profile, "recommended")
        self.assertTrue(args.probe_runtime)
        self.assertTrue(args.github)
        self.assertTrue(args.cloud)

    def test_doctor_cloud_token_check_is_optional_and_content_free(self) -> None:
        old_token = os.environ.pop("CODE_MOWER_TEST_CLOUD_TOKEN", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                missing = doctor._check_cloud_token_surface(
                    token_env="CODE_MOWER_TEST_CLOUD_TOKEN",
                    token_dir=Path(tmp) / "missing",
                )
                self.assertEqual(missing.status, doctor.STATUS_SKIP)
                self.assertNotIn("secret", json.dumps(missing.as_dict()).lower())

                token_dir = Path(tmp) / "tokens"
                token_dir.mkdir()
                token_file = token_dir / "local.env"
                fake_token = "cmw_live_" + "secret_token"
                token_file.write_text(
                    f"export CODE_MOWER_TEST_CLOUD_TOKEN='{fake_token}'\n",
                    encoding="utf-8",
                )
                token_file.chmod(0o600)

                configured = doctor._check_cloud_token_surface(
                    token_env="CODE_MOWER_TEST_CLOUD_TOKEN",
                    token_dir=token_dir,
                )
                payload = configured.as_dict()
                self.assertEqual(configured.status, doctor.STATUS_PASS)
                self.assertEqual(payload["detail"]["token_files"], ["local.env"])
                self.assertNotIn(fake_token, json.dumps(payload))
        finally:
            if old_token is not None:
                os.environ["CODE_MOWER_TEST_CLOUD_TOKEN"] = old_token

    def test_doctor_cloud_token_check_warns_on_broad_permissions(self) -> None:
        old_token = os.environ.pop("CODE_MOWER_TEST_CLOUD_TOKEN", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                token_dir = Path(tmp) / "tokens"
                token_dir.mkdir()
                token_file = token_dir / "local.env"
                fake_token = "cmw_live_" + "secret_token"
                token_file.write_text(
                    f"CODE_MOWER_TEST_CLOUD_TOKEN={fake_token}\n",
                    encoding="utf-8",
                )
                token_file.chmod(0o644)

                check = doctor._check_cloud_token_surface(
                    token_env="CODE_MOWER_TEST_CLOUD_TOKEN",
                    token_dir=token_dir,
                )
                payload = check.as_dict()
                self.assertEqual(check.status, doctor.STATUS_WARN)
                self.assertEqual(payload["detail"]["insecure_files"], ["local.env"])
                self.assertNotIn(fake_token, json.dumps(payload))
        finally:
            if old_token is not None:
                os.environ["CODE_MOWER_TEST_CLOUD_TOKEN"] = old_token

    def test_cloud_export_accepts_lane_policy_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            metrics = root / "reviewer-metrics.json"
            policy = root / "lane-policy.json"
            value = root / "reviewer-value-report.md"
            for path in (metrics, policy, value):
                path.write_text("{}", encoding="utf-8")

            payload = code_mower_cloud.build_cloud_bundle(
                reports=[
                    (metrics, "reviewer-metrics"),
                    (policy, "lane-policy"),
                    (value, "value-report"),
                ],
                output_dir=root / "bundle",
                anonymous=True,
            )

            self.assertFalse(payload["upload_ready"])
            kinds = {entry["kind"] for entry in payload["included_reports"]}
            self.assertEqual(kinds, {"reviewer-metrics", "lane-policy", "value-report"})

    def test_cloud_upload_payload_is_metadata_only_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            metrics = root / "reviewer-metrics.json"
            metrics.write_text('{"safe": true}', encoding="utf-8")
            code_mower_cloud.build_cloud_bundle(
                reports=[(metrics, "reviewer-metrics")],
                output_dir=root / "bundle",
                anonymous=True,
            )

            payload = code_mower_cloud.build_upload_payload(
                bundle_dir=root / "bundle",
                include_reports=False,
            )

            self.assertEqual(payload["schema"], code_mower_cloud.UPLOAD_SCHEMA)
            self.assertEqual(payload["upload_mode"], "metadata_only")
            self.assertEqual(payload["reports"][0]["kind"], "reviewer-metrics")
            self.assertNotIn("text", payload["reports"][0])

    def test_cloud_upload_payload_includes_structured_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")
            code_mower_cloud.build_cloud_bundle(
                reports=[(report, "value-report")],
                events=[
                    {
                        "event_type": "reviewer_run",
                        "repo_slug": "owner/repo",
                        "provider": "codex",
                        "lens": "base",
                        "status": "pass",
                        "metrics": {"latency_ms": 1234},
                    }
                ],
                output_dir=root / "bundle",
                repo_slug="owner/repo",
            )

            payload = code_mower_cloud.build_upload_payload(
                bundle_dir=root / "bundle",
                include_reports=False,
            )

            self.assertEqual(payload["events"][0]["schema"], code_mower_cloud.EVENT_SCHEMA)
            self.assertEqual(payload["events"][0]["event_type"], "reviewer_run")
            self.assertEqual(payload["events"][0]["provider"], "codex")
            self.assertEqual(payload["events"][0]["metrics"]["latency_ms"], 1234)

    def test_cloud_upload_payload_allows_token_count_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")
            code_mower_cloud.build_cloud_bundle(
                reports=[(report, "value-report")],
                events=[
                    {
                        "event_type": "reviewer_run",
                        "provider": "codex",
                        "metrics": {
                            "input_tokens": 100,
                            "output_tokens": 20,
                            "total_tokens": 120,
                        },
                    }
                ],
                output_dir=root / "bundle",
                repo_slug="owner/repo",
            )

            payload = code_mower_cloud.build_upload_payload(
                bundle_dir=root / "bundle",
                include_reports=False,
            )

            self.assertEqual(payload["events"][0]["metrics"]["total_tokens"], 120)

    def test_cloud_export_rejects_unsafe_structured_event_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")

            with self.assertRaisesRegex(
                code_mower_cloud.CloudBundleError,
                "unsafe field",
            ):
                code_mower_cloud.build_cloud_bundle(
                    reports=[(report, "value-report")],
                    events=[
                        {
                            "event_type": "reviewer_run",
                            "provider": "claude",
                            "dimensions": {
                                "auth_preview": '{"loggedIn": true, "email": "user@example.com"}',
                            },
                        }
                    ],
                    output_dir=root / "bundle",
                    repo_slug="owner/repo",
                )

    def test_cloud_export_rejects_raw_output_structured_event_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")

            with self.assertRaisesRegex(
                code_mower_cloud.CloudBundleError,
                "unsafe field",
            ):
                code_mower_cloud.build_cloud_bundle(
                    reports=[(report, "value-report")],
                    events=[
                        {
                            "event_type": "reviewer_run",
                            "provider": "codex",
                            "metrics": {
                                "raw_output": "full terminal output",
                            },
                        }
                    ],
                    output_dir=root / "bundle",
                    repo_slug="owner/repo",
                )

    def test_cloud_metadata_validator_rejects_camel_case_unsafe_keys(self) -> None:
        unsafe_keys = (
            "authPreview",
            "rawOutput",
            "apiKey",
            "privateKey",
            "sourceCode",
            "accessToken",
            "auth preview",
            "raw-output",
        )
        for key in unsafe_keys:
            with self.subTest(key=key):
                with self.assertRaisesRegex(
                    code_mower_cloud.CloudBundleError,
                    "unsafe field",
                ):
                    code_mower_cloud.validate_metadata_payload({"metrics": {key: "value"}})

    def test_cloud_export_rejects_malformed_metric_secret_before_scrub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")

            with self.assertRaisesRegex(
                code_mower_cloud.CloudBundleError,
                "secret-like value",
            ):
                code_mower_cloud.build_cloud_bundle(
                    reports=[(report, "value-report")],
                    events=[
                        {
                            "event_type": "reviewer_run",
                            "provider": "codex",
                            "metrics": "Authorization: Bearer abcdefghijklmnop",
                        }
                    ],
                    output_dir=root / "bundle",
                    repo_slug="owner/repo",
                )

    def test_cloud_export_rejects_non_object_event_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")

            with self.assertRaisesRegex(
                code_mower_cloud.CloudBundleError,
                "metrics must be an object",
            ):
                code_mower_cloud.build_cloud_bundle(
                    reports=[(report, "value-report")],
                    events=[
                        {
                            "event_type": "reviewer_run",
                            "provider": "codex",
                            "metrics": "not an object",
                        }
                    ],
                    output_dir=root / "bundle",
                    repo_slug="owner/repo",
                )

    def test_cloud_upload_rejects_tampered_manifest_secret_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")
            bundle = root / "bundle"
            code_mower_cloud.build_cloud_bundle(
                reports=[(report, "value-report")],
                output_dir=bundle,
                repo_slug="owner/repo",
            )
            manifest_path = bundle / code_mower_cloud.BUNDLE_MANIFEST_FILENAME
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["events"] = [
                {
                    "schema": code_mower_cloud.EVENT_SCHEMA,
                    "event_type": "reviewer_run",
                    "event_id": "evt-test",
                    "created_at": "2026-06-15T00:00:00+00:00",
                    "provider": "codex",
                    "metrics": {
                        "detail": "Authorization: Bearer abcdefghijklmnop",
                    },
                }
            ]
            manifest_path.write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                code_mower_cloud.CloudBundleError,
                "secret-like value",
            ):
                code_mower_cloud.build_upload_payload(
                    bundle_dir=bundle,
                    include_reports=False,
                )

    def test_cloud_upload_rejects_tampered_manifest_identity_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")
            bundle = root / "bundle"
            code_mower_cloud.build_cloud_bundle(
                reports=[(report, "value-report")],
                output_dir=bundle,
                repo_slug="owner/repo",
            )
            manifest_path = bundle / code_mower_cloud.BUNDLE_MANIFEST_FILENAME
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["repo_slug"] = "cmw_live_secret_value_should_not_upload"
            manifest_path.write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                code_mower_cloud.CloudBundleError,
                "secret-like value",
            ):
                code_mower_cloud.build_upload_payload(
                    bundle_dir=bundle,
                    include_reports=False,
                )

    def test_cloud_metadata_validator_rejects_deep_nesting_cleanly(self) -> None:
        value: object = "safe"
        for _ in range(40):
            value = {"nested": value}

        with self.assertRaisesRegex(
            code_mower_cloud.CloudBundleError,
            "too deeply nested",
        ):
            code_mower_cloud.validate_metadata_payload(value)

    def test_cloud_anonymous_bundle_strips_structured_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            event = root / "event.json"
            event.write_text(
                json.dumps({"event_type": "dogfood_upload", "repo_slug": "owner/repo"}),
                encoding="utf-8",
            )
            code_mower_cloud.build_cloud_bundle(
                reports=[],
                events=code_mower_cloud._parse_event_args(
                    [f"dogfood_upload={event}"]
                ),
                output_dir=root / "bundle",
                repo_slug="owner/repo",
                anonymous=True,
            )

            payload = code_mower_cloud.build_upload_payload(
                bundle_dir=root / "bundle",
                include_reports=False,
            )

            self.assertEqual(payload["events"], [])

    def test_cloud_dogfood_dry_run_adds_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=root,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test"],
                cwd=root,
                check=True,
            )
            docs = root / "docs"
            docs.mkdir()
            (docs / "reviewer-value-report.md").write_text("# Report\n", encoding="utf-8")
            (root / "README.md").write_text("fixture\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(
                ["git", "commit", "--no-gpg-sign", "-m", "fixture"],
                cwd=root,
                check=True,
                capture_output=True,
            )
            token_env = "CODE_MOWER_TEST_DOGFOOD_TOKEN"
            old_token = os.environ.get(token_env)
            os.environ[token_env] = "test-token"
            try:
                result = code_mower_cloud._dogfood_upload(
                    repo_path=root,
                    output_dir=root / ".code-mower/cloud-benchmark-bundle",
                    reports=[],
                    events=[],
                    spend_path=None,
                    repo_slug="owner/repo",
                    team_id="team",
                    install_id="install",
                    source="test",
                    endpoint="https://codemower.com/api/ingest",
                    token_env=token_env,
                    include_reports=False,
                    yes=False,
                    timeout=0.1,
                )
            finally:
                if old_token is None:
                    os.environ.pop(token_env, None)
                else:
                    os.environ[token_env] = old_token

            self.assertEqual(result["status"], "dry_run")
            self.assertEqual(
                result["upload"]["event_count"],
                1 + len(REFERENCE_PROVIDERS),
            )
            self.assertEqual(
                result["export"]["event_count"],
                1 + len(REFERENCE_PROVIDERS),
            )
            self.assertEqual(
                result["upload"]["event_types"]["provider_catalog_snapshot"],
                len(REFERENCE_PROVIDERS),
            )
            self.assertTrue(result["upload"]["requires_yes"])

    def test_cloud_dogfood_cli_is_dry_run_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
            (root / "README.md").write_text("fixture\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
            subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "fixture"], cwd=root, check=True, capture_output=True)

            output = StringIO()
            with redirect_stdout(output):
                code = code_mower_cloud.main(
                    [
                        "dogfood",
                        "--repo-path",
                        str(root),
                        "--output-dir",
                        str(root / ".code-mower/cloud-benchmark-bundle"),
                        "--repo-slug",
                        "owner/repo",
                        "--endpoint",
                        "http://localhost:3000/api/ingest",
                        "--json",
                    ]
                )

            self.assertEqual(code, 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["status"], "dry_run")
            self.assertEqual(payload["upload"]["mode"], "cloud-upload-dry-run")
            self.assertFalse(payload["upload"]["would_upload"])

    def test_cloud_repo_sync_cli_dry_runs_default_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=root,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test"],
                cwd=root,
                check=True,
            )
            (root / "README.md").write_text("fixture\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
            subprocess.run(
                ["git", "commit", "--no-gpg-sign", "-m", "fixture"],
                cwd=root,
                check=True,
                capture_output=True,
            )

            output = StringIO()
            with redirect_stdout(output):
                code = code_mower_cloud.main(
                    [
                        "repo-sync",
                        "--repo",
                        f"owner/repo={root}",
                        "--output-dir",
                        str(root / ".code-mower/cloud-repo-sync"),
                        "--endpoint",
                        "http://localhost:3000/api/ingest",
                        "--json",
                    ]
                )

            self.assertEqual(code, 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["status"], "dry_run")
            self.assertEqual(payload["repo_count"], 1)
            self.assertEqual(payload["step_count"], 2)
            self.assertEqual(payload["error_count"], 0)
            self.assertEqual(payload["modes"], ["dogfood", "reviewer-runs"])
            steps = payload["repos"][0]["steps"]
            self.assertEqual(steps[0]["status"], "dry_run")
            self.assertEqual(
                steps[0]["upload"]["event_count"],
                1 + len(REFERENCE_PROVIDERS),
            )
            self.assertEqual(
                steps[0]["upload"]["event_types"]["provider_catalog_snapshot"],
                len(REFERENCE_PROVIDERS),
            )
            self.assertEqual(steps[1]["status"], "no_events")

    def test_cloud_repo_sync_cli_text_summarizes_data_classes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=root,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test"],
                cwd=root,
                check=True,
            )
            (root / "README.md").write_text("fixture\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
            subprocess.run(
                ["git", "commit", "--no-gpg-sign", "-m", "fixture"],
                cwd=root,
                check=True,
                capture_output=True,
            )

            output = StringIO()
            with redirect_stdout(output):
                code = code_mower_cloud.main(
                    [
                        "repo-sync",
                        "--repo",
                        f"owner/repo={root}",
                        "--output-dir",
                        str(root / ".code-mower/cloud-repo-sync"),
                        "--endpoint",
                        "http://localhost:3000/api/ingest",
                    ]
                )

            self.assertEqual(code, 0)
            text = output.getvalue()
            self.assertIn("Code Mower cloud repo sync", text)
            self.assertIn("Current dogfood: 1 steps, ", text)
            self.assertIn("Imported history: 0 steps, 0 events (not calibration evidence)", text)
            self.assertIn("Reviewer evidence: 1 steps, 0 events", text)

    def test_cloud_repo_sync_reviewer_only_no_events_is_not_uploaded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=root,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test"],
                cwd=root,
                check=True,
            )
            (root / "README.md").write_text("fixture\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
            subprocess.run(
                ["git", "commit", "--no-gpg-sign", "-m", "fixture"],
                cwd=root,
                check=True,
                capture_output=True,
            )

            output = StringIO()
            with redirect_stdout(output):
                code = code_mower_cloud.main(
                    [
                        "repo-sync",
                        "--repo",
                        f"owner/repo={root}",
                        "--mode",
                        "reviewer-runs",
                        "--output-dir",
                        str(root / ".code-mower/cloud-repo-sync"),
                        "--endpoint",
                        "http://localhost:3000/api/ingest",
                        "--yes",
                        "--json",
                    ]
                )

            self.assertEqual(code, 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["status"], "no_events")
            self.assertEqual(payload["step_count"], 1)
            self.assertEqual(payload["repos"][0]["steps"][0]["status"], "no_events")

    def test_cloud_repo_sync_output_names_are_unique_by_index(self) -> None:
        first = code_mower_cloud._repo_sync_output_name(
            "owner/repo", Path("/tmp/a/repo"), 0
        )
        second = code_mower_cloud._repo_sync_output_name(
            "owner/repo", Path("/tmp/b/repo"), 1
        )

        self.assertEqual(first, "owner--repo-1")
        self.assertEqual(second, "owner--repo-2")
        self.assertNotEqual(first, second)

    def test_cloud_dogfood_dry_run_does_not_require_production_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
            (root / "README.md").write_text("fixture\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
            subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "fixture"], cwd=root, check=True, capture_output=True)
            token_env = "CODE_MOWER_TEST_DOGFOOD_MISSING_TOKEN"
            os.environ.pop(token_env, None)

            output = StringIO()
            with redirect_stdout(output):
                code = code_mower_cloud.main(
                    [
                        "dogfood",
                        "--repo-path",
                        str(root),
                        "--output-dir",
                        str(root / ".code-mower/cloud-benchmark-bundle"),
                        "--repo-slug",
                        "owner/repo",
                        "--endpoint",
                        "https://codemower.com/api/ingest",
                        "--token-env",
                        token_env,
                        "--json",
                    ]
                )

            self.assertEqual(code, 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["status"], "dry_run")
            token_check = next(
                check for check in payload["doctor"]["checks"] if check["name"] == "token"
            )
            self.assertEqual(token_check["status"], "warn")
            self.assertFalse(payload["upload"]["would_upload"])

    def test_cloud_setup_cli_dry_run_redacts_token(self) -> None:
        output = StringIO()
        token = "cmw_live_cli_secret_never_print"
        with redirect_stdout(output):
            code = code_mower_cloud.main(
                [
                    "setup",
                    "--token",
                    token,
                    "--team-id",
                    "team",
                    "--install-id",
                    "install",
                    "--dry-run",
                    "--json",
                ]
            )

        self.assertEqual(code, 0)
        encoded = output.getvalue()
        self.assertNotIn(token, encoded)
        self.assertIn("cmw_live_cli...", encoded)

    def test_cloud_setup_writes_private_env_file_without_echoing_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = "cmw_live_test_secret_token"
            target = root / "tokens" / "codex-code-mower.env"

            result = code_mower_cloud.run_cloud_setup(
                token=token,
                token_file=None,
                token_stdin=False,
                token_env="CODE_MOWER_TEST_CLOUD_TOKEN",
                endpoint="https://codemower.com/api/ingest",
                team_id="jeff-internal",
                install_id="codex-code-mower",
                out=target,
                force=False,
                dry_run=False,
            )

            self.assertEqual(result["status"], "written")
            self.assertEqual(result["path"], str(target))
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            text = target.read_text(encoding="utf-8")
            self.assertIn("export CODE_MOWER_CLOUD_TOKEN=", text)
            self.assertIn("export CODE_MOWER_CLOUD_TEAM_ID=jeff-internal", text)
            self.assertNotIn(token, json.dumps(result))

    def test_cloud_setup_token_prefix_never_echoes_full_short_token(self) -> None:
        for token in ("abc", "short13chars!", "sixteen-char-tok"):
            with self.subTest(token=token):
                prefix = code_mower_cloud._token_prefix(token)
                self.assertNotIn(token, prefix)
                if prefix != "<redacted>":
                    self.assertLess(len(prefix.removesuffix("...")), len(token))

    def test_cloud_setup_refuses_overwrite_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "token.env"
            target.write_text("existing\n", encoding="utf-8")

            with self.assertRaises(code_mower_cloud.CloudBundleError):
                code_mower_cloud.run_cloud_setup(
                    token="cmw_live_test_secret_token",
                    token_file=None,
                    token_stdin=False,
                    token_env="CODE_MOWER_TEST_CLOUD_TOKEN",
                    endpoint="https://codemower.com/api/ingest",
                    team_id="team",
                    install_id="install",
                    out=target,
                    force=False,
                    dry_run=False,
                )

    def test_cloud_setup_token_file_parses_export_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token_file = root / "source.env"
            token_file.write_text(
                "export CODE_MOWER_CLOUD_TOKEN='cmw_live_from_file'\n",
                encoding="utf-8",
            )
            target = root / "out.env"

            result = code_mower_cloud.run_cloud_setup(
                token="",
                token_file=token_file,
                token_stdin=False,
                token_env="CODE_MOWER_TEST_CLOUD_TOKEN",
                endpoint="https://codemower.com/api/ingest",
                team_id="team",
                install_id="install",
                out=target,
                force=False,
                dry_run=False,
            )

            self.assertEqual(result["status"], "written")
            self.assertIn("cmw_live_from_file", target.read_text(encoding="utf-8"))

    def test_cloud_upload_payload_includes_reports_only_when_requested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n\nsafe aggregate data\n", encoding="utf-8")
            code_mower_cloud.build_cloud_bundle(
                reports=[(report, "value-report")],
                output_dir=root / "bundle",
                anonymous=True,
            )

            payload = code_mower_cloud.build_upload_payload(
                bundle_dir=root / "bundle",
                include_reports=True,
            )

            self.assertEqual(payload["upload_mode"], "reports_included")
            self.assertIn("safe aggregate data", payload["reports"][0]["text"])

    def test_cloud_upload_rejects_non_https_non_local_endpoint(self) -> None:
        for endpoint in (
            "http://example.com/api/ingest",
            "http://localhost.evil.test/api/ingest",
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(code_mower_cloud.CloudBundleError):
                    code_mower_cloud.post_upload_payload(
                        payload={"schema": code_mower_cloud.UPLOAD_SCHEMA},
                        endpoint=endpoint,
                        timeout=0.1,
                    )

    def test_cloud_doctor_fails_for_missing_production_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")
            code_mower_cloud.build_cloud_bundle(
                reports=[(report, "value-report")],
                output_dir=root / "bundle",
                anonymous=True,
            )
            token_env = "CODE_MOWER_TEST_MISSING_TOKEN"
            os.environ.pop(token_env, None)

            payload = code_mower_cloud.run_cloud_doctor(
                bundle_dir=root / "bundle",
                endpoint="https://codemower.com/api/ingest",
                token_env=token_env,
            )

            self.assertEqual(payload["status"], "fail")
            self.assertEqual(payload["failures"], 1)
            token_check = next(
                check for check in payload["checks"] if check["name"] == "token"
            )
            self.assertEqual(token_check["status"], "fail")

    def test_cloud_doctor_allows_local_missing_token_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_env = "CODE_MOWER_TEST_MISSING_LOCAL_TOKEN"
            os.environ.pop(token_env, None)

            payload = code_mower_cloud.run_cloud_doctor(
                bundle_dir=Path(tmp) / "bundle",
                endpoint="http://localhost:3000/api/ingest",
                token_env=token_env,
            )

            self.assertEqual(payload["status"], "pass")
            token_check = next(
                check for check in payload["checks"] if check["name"] == "token"
            )
            self.assertEqual(token_check["status"], "warn")
            self.assertIn("local configless ingest", token_check["message"])

    def test_cloud_doctor_reports_dashboard_and_next_steps_without_token_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_env = "CODE_MOWER_TEST_STATUS_TOKEN"
            os.environ[token_env] = "cmw_live_secret_for_status"
            try:
                payload = code_mower_cloud.run_cloud_doctor(
                    bundle_dir=Path(tmp) / "bundle",
                    endpoint="https://codemower.com/api/ingest",
                    token_env=token_env,
                )
            finally:
                os.environ.pop(token_env, None)

        encoded = json.dumps(payload)
        self.assertEqual(payload["dashboard_url"], "https://codemower.com/dashboard")
        self.assertEqual(payload["health_url"], "https://codemower.com/api/health")
        self.assertIn("next_steps", payload)
        self.assertIn("cloud setup --token-stdin", encoded)
        self.assertNotIn("cmw_live_secret_for_status", encoded)

    def test_cloud_doctor_service_probe_uses_endpoint_health_url(self) -> None:
        captured: dict[str, str] = {}

        class FakeResponse:
            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return b'{"ok": true, "app": "codemower.com", "supabaseConfigured": true}'

            def getcode(self) -> int:
                return 200

        def fake_urlopen(request: object, timeout: float = 0) -> FakeResponse:
            captured["url"] = getattr(request, "full_url", "")
            captured["timeout"] = str(timeout)
            return FakeResponse()

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "urllib.request.urlopen", side_effect=fake_urlopen
        ):
            token_env = "CODE_MOWER_TEST_STATUS_TOKEN"
            os.environ[token_env] = "cmw_live_secret_for_status"
            try:
                payload = code_mower_cloud.run_cloud_doctor(
                    bundle_dir=Path(tmp) / "bundle",
                    endpoint="https://codemower.com/api/ingest",
                    token_env=token_env,
                    probe_service=True,
                    timeout=0.25,
                )
            finally:
                os.environ.pop(token_env, None)

        service_check = next(check for check in payload["checks"] if check["name"] == "service")
        self.assertEqual(captured["url"], "https://codemower.com/api/health")
        self.assertEqual(service_check["status"], "pass")
        self.assertEqual(service_check["detail"]["app"], "codemower.com")
        self.assertTrue(service_check["detail"]["supabaseConfigured"])

    def test_cloud_doctor_service_probe_failure_is_a_failed_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("offline"),
        ):
            token_env = "CODE_MOWER_TEST_STATUS_TOKEN"
            os.environ[token_env] = "cmw_live_secret_for_status"
            try:
                payload = code_mower_cloud.run_cloud_doctor(
                    bundle_dir=Path(tmp) / "bundle",
                    endpoint="https://codemower.com/api/ingest",
                    token_env=token_env,
                    probe_service=True,
                    timeout=0.25,
                )
            finally:
                os.environ.pop(token_env, None)

        service_check = next(check for check in payload["checks"] if check["name"] == "service")
        self.assertEqual(payload["status"], "fail")
        self.assertEqual(service_check["status"], "fail")
        self.assertIn("offline", service_check["message"])
        self.assertNotIn("cmw_live_secret_for_status", json.dumps(payload))

    def test_cloud_upload_command_requires_token_for_production(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "reviewer-value-report.md"
            report.write_text("# Report\n", encoding="utf-8")
            code_mower_cloud.build_cloud_bundle(
                reports=[(report, "value-report")],
                output_dir=root / "bundle",
                anonymous=True,
            )
            token_env = "CODE_MOWER_TEST_MISSING_UPLOAD_TOKEN"
            os.environ.pop(token_env, None)

            status = code_mower_cloud.main(
                [
                    "upload",
                    str(root / "bundle"),
                    "--endpoint",
                    "https://codemower.com/api/ingest",
                    "--token-env",
                    token_env,
                    "--yes",
                    "--json",
                ]
            )

            self.assertEqual(status, 1)

    def test_cloud_export_examples_include_lane_policy(self) -> None:
        smoke_text = (ROOT / "scripts/smoke_easy_mode.py").read_text(encoding="utf-8")
        migration_rehearsal_text = (
            ROOT / "src/code_mower/migration_rehearsal.py"
        ).read_text(encoding="utf-8")
        for text in (smoke_text, migration_rehearsal_text):
            with self.subTest():
                self.assertIn("lane-policy=lane-policy.json", text)
                self.assertIn("cloud-upload-dry-run.json", text)

    def test_advanced_next_steps_calibrates_only_selected_executable_lanes(self) -> None:
        templates = provider_templates.load_provider_templates(
            ROOT / "src/code_mower/templates/providers.yml"
        )
        plan = next_steps.build_next_steps(
            templates,
            repo="owner/repo",
            pr="123",
            profile="third_peer",
            advanced=True,
        )
        calibration = next(
            item for item in plan["steps"] if item["id"] == "calibration-run"
        )
        first_audit = next(
            item for item in plan["steps"] if item["id"] == "first-audit"
        )
        self.assertEqual(first_audit["label"], "needs-antigravity-cli-audit")
        self.assertEqual(calibration["lanes"], [
            "antigravity-cli", "gemini-cli", "grok-build", "hermes-cli", "muse-cli",
        ])
        self.assertIn("--lanes " + ",".join(calibration["lanes"]), calibration["command"])
        self.assertIn("selected profile", calibration["why"])
        auto_discover = next(
            item for item in plan["steps"] if item["id"] == "calibration-auto-discover"
        )
        self.assertIn("calibration auto-discover", auto_discover["command"])
        self.assertIn("--repo owner/repo", auto_discover["command"])
        self.assertIn("draft-calibration-corpus.json", auto_discover["command"])
        self.assertIn("Confirm every disposition", auto_discover["why"])

    def test_next_steps_includes_cloud_upload_dry_run_after_export(self) -> None:
        templates = provider_templates.load_provider_templates(
            ROOT / "src/code_mower/templates/providers.yml"
        )
        plan = next_steps.build_next_steps(
            templates,
            profile="recommended",
            repo="codemower-ai/code-mower",
            pr="61",
            advanced=True,
        )
        ids = [step["id"] for step in plan["steps"]]

        self.assertIn("calibration-auto-discover", ids)
        self.assertNotIn("calibration-run", ids)
        self.assertLess(ids.index("calibration-auto-discover"), ids.index("value-report"))
        self.assertIn("cloud-export", ids)
        self.assertIn("cloud-setup", ids)
        self.assertIn("cloud-upload-dry-run", ids)
        doctor_step = next(step for step in plan["steps"] if step["id"] == "doctor-easy")
        package_step = next(
            step for step in plan["steps"] if step["id"] == "package-install-rehearsal"
        )
        self.assertIn(
            "doctor --adoption --repo codemower-ai/code-mower",
            doctor_step["command"],
        )
        self.assertIn(CURRENT_SPEC, package_step["command"])
        self.assertIn("--allow-package-index", package_step["command"])
        self.assertIn("current published PyPI package", package_step["why"])
        self.assertIn("first_user_readiness", package_step["why"])
        self.assertEqual(
            package_step["artifacts"],
            [
                "outputs/package-install-rehearsal.json",
                "outputs/first-user-readiness.json",
            ],
        )
        self.assertLess(ids.index("cloud-export"), ids.index("cloud-setup"))
        self.assertLess(ids.index("cloud-setup"), ids.index("cloud-upload-dry-run"))
        self.assertLess(ids.index("cloud-export"), ids.index("cloud-upload-dry-run"))
        setup = next(step for step in plan["steps"] if step["id"] == "cloud-setup")
        self.assertIn("cloud setup", setup["command"])
        self.assertIn("--token-stdin", setup["command"])
        dry_run = next(step for step in plan["steps"] if step["id"] == "cloud-upload-dry-run")
        self.assertIn("cloud upload", dry_run["command"])
        self.assertIn("--dry-run", dry_run["command"])
        dogfood_dry_run = next(
            step for step in plan["steps"] if step["id"] == "cloud-dogfood-dry-run"
        )
        dogfood_upload = next(
            step for step in plan["steps"] if step["id"] == "cloud-dogfood-upload"
        )
        catch_up_dry_run = next(
            step for step in plan["steps"] if step["id"] == "cloud-catch-up-dry-run"
        )
        catch_up_upload = next(
            step for step in plan["steps"] if step["id"] == "cloud-catch-up-upload"
        )
        self.assertLess(ids.index("cloud-upload-dry-run"), ids.index("cloud-dogfood-dry-run"))
        self.assertLess(ids.index("cloud-dogfood-dry-run"), ids.index("cloud-dogfood-upload"))
        self.assertLess(ids.index("cloud-dogfood-upload"), ids.index("cloud-catch-up-dry-run"))
        self.assertLess(ids.index("cloud-catch-up-dry-run"), ids.index("cloud-catch-up-upload"))
        self.assertIn("cloud dogfood", dogfood_dry_run["command"])
        self.assertNotIn("--dry-run", dogfood_dry_run["command"])
        self.assertIn("source ~/.config/code-mower/tokens", dogfood_dry_run["command"])
        self.assertIn("cloud dogfood", dogfood_upload["command"])
        self.assertIn("--yes", dogfood_upload["command"])
        self.assertIn("cloud catch-up", catch_up_dry_run["command"])
        self.assertIn("--repo-slug codemower-ai/code-mower", catch_up_dry_run["command"])
        self.assertNotIn("OWNER/REPO", catch_up_dry_run["command"])
        self.assertNotIn("--yes", catch_up_dry_run["command"])
        self.assertNotIn("--include-git-ref", catch_up_dry_run["command"])
        self.assertIn("cloud catch-up", catch_up_upload["command"])
        self.assertIn("--repo-slug codemower-ai/code-mower", catch_up_upload["command"])
        self.assertNotIn("OWNER/REPO", catch_up_upload["command"])
        self.assertIn("--yes", catch_up_upload["command"])
        self.assertNotIn("--include-git-ref", catch_up_upload["command"])
        self.assertIn("workflow_run", catch_up_dry_run["why"])
        self.assertIn("commit SHAs", catch_up_upload["why"])

    def test_calibration_arms_include_antigravity_lens_fanout(self) -> None:
        arms = {
            arm["arm_id"]: arm
            for arm in code_mower_calibration.default_arms()
        }
        self.assertIn("antigravity-doctrine-lens-fanout", arms)
        reviewer_ids = {
            reviewer["reviewer_id"]
            for reviewer in arms["antigravity-doctrine-lens-fanout"]["reviewers"]
        }
        self.assertEqual(
            reviewer_ids,
            {
                "antigravity-base-audit",
                "antigravity-generic-programming",
                "antigravity-context-driven-quality",
            },
        )


if __name__ == "__main__":
    unittest.main()
