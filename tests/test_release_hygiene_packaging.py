"""Release hygiene tests for packaging, manifests, version binding, and rehearsals."""

from __future__ import annotations

import unittest
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from contextlib import chdir
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
from packaging import __version__ as packaging_version
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from code_mower import __version__
from code_mower import calibration as calibration_pkg
from code_mower import cloud as code_mower_cloud
from code_mower import code_mower_calibration
from code_mower import cli as code_mower_cli
from code_mower import cloud_client
from code_mower import doctor
from code_mower import doctor_checks
from code_mower import git_identity as code_mower_git_identity
from code_mower import migration_rehearsal as code_mower_migration
from code_mower import migration_install as code_mower_migration_install
from code_mower import migration_readiness as code_mower_migration_readiness
from code_mower import provider_templates
from code_mower import release_readiness
from code_mower.calibration import arms as calibration_arms
from tests.legacy_config_fixtures import write_dogfood_config
from tests._release_hygiene_helpers import (
    _ReleaseHygieneBase,
    CURRENT_VERSION,
    CURRENT_TAG,
    CURRENT_SPEC,
    CURRENT_WHEEL_NAME,
)


class ReleaseHygienePackagingTests(_ReleaseHygieneBase):
    def test_internal_package_seams_keep_cli_first_surface(self) -> None:
        self.assertIs(doctor.DoctorCheck, doctor_checks.DoctorCheck)
        self.assertIs(doctor.DoctorReport, doctor_checks.DoctorReport)
        self.assertIs(doctor.run_doctor, doctor_checks.run_doctor)
        self.assertIs(doctor.render_doctor_text, doctor_checks.render_doctor_text)
        self.assertIs(
            doctor.resolve_doctor_config_path_for_script,
            doctor_checks.resolve_doctor_config_path_for_script,
        )
        self.assertIs(
            doctor.resolve_doctor_provider_templates_path,
            doctor_checks.resolve_doctor_provider_templates_path,
        )
        self.assertIs(
            doctor._apply_first_run_defaults,
            doctor_checks.apply_first_run_defaults,
        )
        rendered_doctor = doctor_checks.render_doctor_text(
            doctor_report := doctor_checks.DoctorReport(
                config_path="code-mower.yml",
                provider_templates_path="code-mower.provider-templates.yml",
                profile="recommended",
                checks=(
                    doctor_checks.DoctorCheck(
                        name="runtime.python",
                        status=doctor_checks.STATUS_PASS,
                        message="Python is supported",
                    ),
                    doctor_checks.DoctorCheck(
                        name="provider.claude.auth",
                        status=doctor_checks.STATUS_WARN,
                        lane="claude-audit",
                        message="runtime probe needs attention",
                        remediation="run `claude -p ok` and retry doctor",
                    ),
                ),
            )
        )
        self.assertIn("Profile: recommended", rendered_doctor)
        self.assertEqual(
            doctor_report.as_dict()["groups"],
            {
                "runtime": {
                    "label": "Runtime",
                    "checks": 1,
                    "failures": 0,
                    "owner_actions": 0,
                    "promotion_todos": 0,
                    "warnings": 0,
                    "warn_status_total": 0,
                    "skipped": 0,
                },
                "providers": {
                    "label": "Provider lanes",
                    "checks": 1,
                    "failures": 0,
                    "owner_actions": 0,
                    "promotion_todos": 0,
                    "warnings": 1,
                    "warn_status_total": 1,
                    "skipped": 0,
                },
            },
        )
        self.assertIn(
            "- WARN provider.claude.auth [claude-audit]: runtime probe needs attention",
            rendered_doctor,
        )
        self.assertIn("remediation: run `claude -p ok` and retry doctor", rendered_doctor)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            write_dogfood_config(tmp_root)
            with chdir(tmp_root):
                easy_config = doctor_checks.resolve_doctor_config_path("code-mower.yml", easy=True)
                self.assertEqual(easy_config.name, "code-mower.yml")
                self.assertTrue(easy_config.exists())
                self.assertEqual(
                    doctor._doctor_config_source_label(
                        config_arg="code-mower.yml",
                        config_path=easy_config,
                        easy=True,
                        cwd=tmp_root,
                    ),
                    "repository_config",
                )
        self.assertEqual(
            doctor_checks.default_check_group_ids(),
            (
                "runtime",
                "setup",
                "github",
                "providers",
                "cloud",
                "supervised_pilot",
                "output",
            ),
        )
        self.assertEqual(
            cloud_client.dashboard_url_for_endpoint("https://codemower.com/api/ingest"),
            "https://codemower.com/dashboard",
        )
        self.assertTrue(
            cloud_client.is_bundle_manifest(
                {"schema": cloud_client.BUNDLE_SCHEMA},
            )
        )
        self.assertEqual(
            cloud_client.default_dogfood_reports(ROOT)[0][1],
            "value-report",
        )
        self.assertIs(code_mower_cloud.CloudBundleError, cloud_client.CloudBundleError)
        self.assertIs(code_mower_cloud.build_upload_payload, cloud_client.build_upload_payload)
        self.assertIs(code_mower_cloud.post_upload_payload, cloud_client.post_upload_payload)
        self.assertEqual(code_mower_cloud.UPLOAD_SCHEMA, cloud_client.UPLOAD_SCHEMA)
        self.assertTrue(provider_templates.packaged_starter_config_path().is_file())
        self.assertTrue(
            provider_templates.resolve_provider_templates_path(
                provider_templates.DEFAULT_PROVIDER_TEMPLATES
            ).is_file()
        )
        preview = cloud_client.build_dogfood_dry_run_preview(
            endpoint="https://codemower.com/api/ingest",
            payload={
                "upload_mode": "metadata_only",
                "reports": [{}],
                "events": [{}, {}],
                "privacy_mode": "metadata_and_reports",
                "excluded_content": ["source_code"],
            },
        )
        self.assertEqual(preview["mode"], "cloud-upload-dry-run")
        self.assertEqual(preview["event_count"], 2)
        self.assertEqual(preview["requires_yes"], True)
        self.assertEqual(
            code_mower_calibration._safe_slug("owner/repo with spaces"),
            "owner-repo-with-spaces",
        )
        self.assertEqual(code_mower_calibration._int("42", field="pr"), 42)
        self.assertIs(code_mower_calibration.default_arms, calibration_pkg.default_arms)
        self.assertIs(calibration_pkg.default_arms, calibration_arms.default_arms)
        self.assertEqual(calibration_pkg.float_or_zero("0.75"), 0.75)
        self.assertIs(
            code_mower_calibration._normalize_run_status_category,
            calibration_pkg.normalize_run_status_category,
        )
        self.assertEqual(
            calibration_pkg.normalize_run_status_category("context-insufficient"),
            calibration_pkg.RUN_STATUS_AUDIT_INPUT_INSUFFICIENT,
        )
        self.assertEqual(
            calibration_pkg.status_from_verdict("unknown", returncode=1),
            calibration_pkg.RUN_STATUS_INFRA_ERROR,
        )
        self.assertEqual(
            calibration_pkg.status_from_verdict("stale", returncode=2),
            calibration_pkg.RUN_STATUS_STALE,
        )
        self.assertEqual(
            code_mower_calibration.RUN_STATUS_UNKNOWN,
            calibration_pkg.RUN_STATUS_UNKNOWN,
        )
        self.assertEqual(
            code_mower_calibration.RUN_STATUS_STALE,
            calibration_pkg.RUN_STATUS_STALE,
        )
        self.assertIs(
            code_mower_calibration.RUN_STATUS_CATEGORY_ALIASES,
            calibration_pkg.RUN_STATUS_CATEGORY_ALIASES,
        )
        self.assertIs(
            code_mower_calibration.build_pilot_plan,
            calibration_pkg.build_pilot_plan,
        )
        self.assertIs(
            code_mower_calibration.load_corpus,
            calibration_pkg.load_corpus,
        )
        self.assertIs(
            code_mower_calibration._normalize_truth,
            calibration_pkg.normalize_truth,
        )
        self.assertIs(
            code_mower_calibration._expected_finding_matches,
            calibration_pkg.expected_finding_matches,
        )
        self.assertEqual(
            calibration_pkg.normalize_truth({"source": "known-clean-control"})[
                "expectation"
            ],
            calibration_pkg.TRUTH_EXPECTATION_KNOWN_CLEAN,
        )
        self.assertIs(
            code_mower_calibration._run_records_from_summary,
            calibration_pkg.run_records_from_summary,
        )
        self.assertIs(
            code_mower_calibration._infra_run_record,
            calibration_pkg.infra_run_record,
        )
        self.assertIs(
            code_mower_calibration._load_run_results,
            calibration_pkg.load_run_results,
        )
        self.assertIs(
            code_mower_calibration.corpus_with_run_results,
            calibration_pkg.corpus_with_run_results,
        )
        self.assertIs(
            code_mower_calibration.build_overlap_report,
            calibration_pkg.build_overlap_report,
        )
        self.assertIs(
            code_mower_calibration.render_overlap_text,
            calibration_pkg.render_overlap_text,
        )
        self.assertIs(
            code_mower_calibration._normalize_disposition,
            calibration_pkg.normalize_disposition,
        )
        self.assertTrue(
            calibration_pkg.audit_input_insufficient_result(
                [
                    {
                        "severity": "P2",
                        "summary": "Diff was truncated before the relevant file.",
                    }
                ]
            )
        )

    def test_authored_templates_have_one_canonical_tree(self) -> None:
        self.assertFalse((ROOT / "templates").exists())
        template_root = ROOT / "src/code_mower/templates"
        for relative_path in (
            "builder-experiment.example.json",
            "calibration-corpus.example.json",
            "calibration-corpus.json",
            "context-packs.example.json",
            "providers.yml",
            "reviewer-value-report.example.md",
            "reviewer-spend.example.json",
            "slack/app-manifest.json",
            "cursor/BUGBOT.md",
        ):
            with self.subTest(template=relative_path):
                self.assertTrue((template_root / relative_path).is_file())

    def test_schema_ids_are_code_mower_branded(self) -> None:
        schema = json.loads(
            (ROOT / "src/code_mower/codex_audit_verdict.schema.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            schema["properties"]["schema"]["enum"],
            ["codeMower.codexAudit.v1"],
        )
        self.assertIn(
            "codeMower.claudeAudit.v1",
            (ROOT / "src/code_mower/claude_audit_pr.py").read_text(encoding="utf-8"),
        )

    def test_package_version_matches_pyproject(self) -> None:
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{__version__}"', pyproject)

    def test_repo_excludes_generated_cache_artifacts(self) -> None:
        forbidden_fragments = (
            "__pycache__",
            ".pytest_cache",
            ".ruff_cache",
            ".mypy_cache",
            ".egg-info",
        )
        forbidden_suffixes = (".pyc", ".pyo")

        tracked_files = subprocess.check_output(
            ["git", "ls-files"],
            cwd=ROOT,
            text=True,
        ).splitlines()
        bad_tracked_files = sorted(
            path
            for path in tracked_files
            if any(fragment in path for fragment in forbidden_fragments)
            or path.endswith(forbidden_suffixes)
        )
        self.assertEqual(bad_tracked_files, [])

        manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn("global-exclude *.py[cod]", manifest)
        self.assertIn("global-exclude __pycache__", manifest)

    def test_cli_package_command_reports_v41_removal(self) -> None:
        err = StringIO()
        with mock.patch("sys.stderr", err):
            code = code_mower_cli._package_main([])
        self.assertEqual(code, 1)
        self.assertIn("removed in v4.1", err.getvalue())

    def test_package_install_rehearsal_covers_first_user_artifacts(self) -> None:
        migration_text = "\n".join(
            [
                (ROOT / "src/code_mower/release_readiness.py").read_text(
                    encoding="utf-8"
                ),
                (ROOT / "src/code_mower/migration_rehearsal.py").read_text(
                    encoding="utf-8"
                ),
                (ROOT / "src/code_mower/migration_readiness.py").read_text(
                    encoding="utf-8"
                ),
            ]
        )

        self.assertIn("first_user_artifacts", migration_text)
        self.assertIn("calibration-plan.json", migration_text)
        self.assertIn("auto-discovery-prs.json", migration_text)
        self.assertIn("draft-calibration-corpus.json", migration_text)
        self.assertIn("draft-reviewer-value-report.md", migration_text)
        self.assertIn("calibration-evidence.json", migration_text)
        self.assertIn("reviewer-metrics.json", migration_text)
        self.assertIn("lane-policy.json", migration_text)
        self.assertIn("reviewer-value-report.md", migration_text)
        self.assertIn("cloud-export.json", migration_text)
        self.assertIn("cloud-upload-dry-run.json", migration_text)
        self.assertIn("cloud-dogfood-dry-run.json", migration_text)
        self.assertIn("package-install-rehearsal", migration_text)
        self.assertIn("auto-discover", migration_text)
        self.assertIn(".code-mower/cloud-dogfood-bundle", migration_text)
        self.assertIn("example/toy-repo", migration_text)
        self.assertIn("http://localhost:3000/api/ingest", migration_text)
        self.assertIn("Value report:", migration_text)
        self.assertIn("Draft value report:", migration_text)
        self.assertIn("first_user_readiness", migration_text)
        self.assertIn("first-user-readiness.json", migration_text)
        self.assertIn("First-user readiness:", migration_text)
        self.assertIn("cloud-upload-dry-run-privacy", migration_text)
        self.assertIn("external_repo_readiness", migration_text)
        self.assertIn("checks_dry_run", migration_text)

    def test_package_install_rehearsal_render_handles_external_repo_readiness(
        self,
    ) -> None:
        text = code_mower_migration.render_package_install_rehearsal_text(
            {
                "status": "pass",
                "package_spec": "code-mower",
                "version": "code-mower 0.6.0b3",
                "work_dir": "/tmp/code-mower-rehearsal",
                "toy_repo": "/tmp/code-mower-rehearsal/toy-repo",
                "step_count": 1,
                "first_user_readiness": {},
                "first_user_artifacts": {},
                "repo_path": "/tmp/external-repo",
                "product_wrapper_rehearsal": None,
                "product_mirror_removal_plan": None,
                "external_repo_readiness": {
                    "status": "pass",
                    "check_count": 3,
                },
            }
        )

        self.assertIn("Product wrapper rehearsal: not-run", text)
        self.assertIn("Product mirror-removal status: not-run", text)
        self.assertIn("External repo readiness: pass (3 native checks detected)", text)

    def test_package_install_rehearsal_artifact_contract_is_structured(self) -> None:
        toy_repo = Path("/tmp/code-mower-example-toy-repo")
        artifacts = code_mower_migration._first_user_artifacts(toy_repo)

        self.assertEqual(
            artifacts,
            {
                "calibration_plan": (
                    "/tmp/code-mower-example-toy-repo/.code-mower/calibration-plan.json"
                ),
                "draft_calibration_corpus": (
                    "/tmp/code-mower-example-toy-repo/.code-mower/draft-calibration-corpus.json"
                ),
                "draft_reviewer_value_report": (
                    "/tmp/code-mower-example-toy-repo/.code-mower/draft-reviewer-value-report.md"
                ),
                "calibration_evidence": (
                    "/tmp/code-mower-example-toy-repo/calibration-evidence.json"
                ),
                "reviewer_metrics": (
                    "/tmp/code-mower-example-toy-repo/reviewer-metrics.json"
                ),
                "lane_policy": "/tmp/code-mower-example-toy-repo/lane-policy.json",
                "reviewer_value_report": (
                    "/tmp/code-mower-example-toy-repo/reviewer-value-report.md"
                ),
                "cloud_export": "/tmp/code-mower-example-toy-repo/cloud-export.json",
                "cloud_upload_dry_run": (
                    "/tmp/code-mower-example-toy-repo/cloud-upload-dry-run.json"
                ),
                "cloud_dogfood_dry_run": (
                    "/tmp/code-mower-example-toy-repo/cloud-dogfood-dry-run.json"
                ),
            },
        )

    def test_first_user_readiness_scorecard_passes_for_complete_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            toy_repo = root / "toy-repo"
            outputs = root / "outputs"
            generated = toy_repo / ".code-mower.generated"
            (generated / ".code-mower").mkdir(parents=True)
            outputs.mkdir()
            for path in (
                generated / ".code-mower" / "policy.yml",
                generated / ".code-mower" / "AGENT_RULES.md",
            ):
                path.write_text("ok\n", encoding="utf-8")
            artifacts = code_mower_migration._first_user_artifacts(toy_repo)
            for key in (
                "draft_calibration_corpus",
                "draft_reviewer_value_report",
                "reviewer_value_report",
            ):
                Path(artifacts[key]).parent.mkdir(parents=True, exist_ok=True)
                Path(artifacts[key]).write_text("ok\n", encoding="utf-8")
            excluded_content = sorted(code_mower_migration.PRIVACY_EXCLUDED_CONTENT)
            Path(artifacts["cloud_export"]).write_text(
                json.dumps(
                    {
                        "mode": "cloud-export",
                        "included_reports": [
                            {"kind": "reviewer-metrics"},
                            {"kind": "lane-policy"},
                            {"kind": "value-report"},
                        ],
                        "upload_ready": True,
                    }
                ),
                encoding="utf-8",
            )
            dry_run_upload = {
                "mode": "cloud-upload-dry-run",
                "privacy_mode": "metadata_and_reports",
                "requires_yes": True,
                "would_upload": False,
                "excluded_content": excluded_content,
            }
            Path(artifacts["cloud_upload_dry_run"]).write_text(
                json.dumps(dry_run_upload),
                encoding="utf-8",
            )
            Path(artifacts["cloud_dogfood_dry_run"]).write_text(
                json.dumps({"status": "dry_run", "upload": dry_run_upload}),
                encoding="utf-8",
            )

            scorecard = code_mower_migration._first_user_readiness_scorecard(
                toy_repo=toy_repo,
                outputs=outputs,
                version="code-mower 0.6.0b3",
                distribution_version="0.6.0b3",
                steps=[
                    {
                        "command": ["code-mower", "doctor", "--easy", "--json"],
                        "returncode": 0,
                    }
                ],
            )

        self.assertEqual(scorecard["status"], "pass")
        self.assertEqual(scorecard["passed"], scorecard["total"])
        self.assertEqual(scorecard["failed"], 0)
        self.assertEqual(
            {check["id"] for check in scorecard["checks"]},
            {
                "package-installed",
                "easy-init-generated",
                "doctor-ran",
                "draft-calibration-corpus",
                "draft-value-report",
                "starter-value-report",
                "cloud-export-metadata-bundle",
                "cloud-upload-dry-run-privacy",
                "cloud-dogfood-dry-run",
                "cloud-dogfood-upload-privacy",
            },
        )

    def test_first_user_readiness_scorecard_fails_open_on_privacy_regression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            toy_repo = root / "toy-repo"
            outputs = root / "outputs"
            generated = toy_repo / ".code-mower.generated"
            (generated / ".code-mower").mkdir(parents=True)
            outputs.mkdir()
            for path in (
                generated / ".code-mower" / "policy.yml",
                generated / ".code-mower" / "AGENT_RULES.md",
            ):
                path.write_text("ok\n", encoding="utf-8")
            artifacts = code_mower_migration._first_user_artifacts(toy_repo)
            for key in (
                "draft_calibration_corpus",
                "draft_reviewer_value_report",
                "reviewer_value_report",
            ):
                Path(artifacts[key]).parent.mkdir(parents=True, exist_ok=True)
                Path(artifacts[key]).write_text("ok\n", encoding="utf-8")
            Path(artifacts["cloud_export"]).write_text(
                json.dumps(
                    {
                        "mode": "cloud-export",
                        "included_reports": [{}, {}, {}],
                        "upload_ready": True,
                    }
                ),
                encoding="utf-8",
            )
            unsafe_upload = {
                "mode": "cloud-upload-dry-run",
                "privacy_mode": "metadata_and_reports",
                "requires_yes": True,
                "would_upload": True,
                "excluded_content": ["source_code"],
            }
            Path(artifacts["cloud_upload_dry_run"]).write_text(
                json.dumps(unsafe_upload),
                encoding="utf-8",
            )
            Path(artifacts["cloud_dogfood_dry_run"]).write_text(
                json.dumps({"status": "dry_run", "upload": unsafe_upload}),
                encoding="utf-8",
            )

            scorecard = code_mower_migration._first_user_readiness_scorecard(
                toy_repo=toy_repo,
                outputs=outputs,
                version="code-mower 0.6.0b3",
                distribution_version="0.6.0b3",
                steps=[
                    {
                        "command": ["code-mower", "doctor", "--easy", "--json"],
                        "returncode": 0,
                    }
                ],
            )

        self.assertEqual(scorecard["status"], "fail")
        failed = {check["id"]: check for check in scorecard["checks"] if check["status"] == "fail"}
        self.assertIn("cloud-upload-dry-run-privacy", failed)
        self.assertIn("cloud-dogfood-upload-privacy", failed)
        self.assertIn("raw_diffs", failed["cloud-upload-dry-run-privacy"]["detail"]["missing_exclusions"])

    def test_first_user_readiness_scorecard_fails_open_on_malformed_cloud_export(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            toy_repo = root / "toy-repo"
            outputs = root / "outputs"
            generated = toy_repo / ".code-mower.generated"
            (generated / ".code-mower").mkdir(parents=True)
            outputs.mkdir()
            for path in (
                generated / ".code-mower" / "policy.yml",
                generated / ".code-mower" / "AGENT_RULES.md",
            ):
                path.write_text("ok\n", encoding="utf-8")
            artifacts = code_mower_migration._first_user_artifacts(toy_repo)
            for key in (
                "draft_calibration_corpus",
                "draft_reviewer_value_report",
                "reviewer_value_report",
            ):
                Path(artifacts[key]).parent.mkdir(parents=True, exist_ok=True)
                Path(artifacts[key]).write_text("ok\n", encoding="utf-8")
            Path(artifacts["cloud_export"]).write_text(
                json.dumps([{"mode": "cloud-export"}]),
                encoding="utf-8",
            )
            dry_run_upload = {
                "mode": "cloud-upload-dry-run",
                "privacy_mode": "metadata_and_reports",
                "requires_yes": True,
                "would_upload": False,
                "excluded_content": sorted(code_mower_migration.PRIVACY_EXCLUDED_CONTENT),
            }
            Path(artifacts["cloud_upload_dry_run"]).write_text(
                json.dumps(dry_run_upload),
                encoding="utf-8",
            )
            Path(artifacts["cloud_dogfood_dry_run"]).write_text(
                json.dumps({"status": "dry_run", "upload": dry_run_upload}),
                encoding="utf-8",
            )

            scorecard = code_mower_migration._first_user_readiness_scorecard(
                toy_repo=toy_repo,
                outputs=outputs,
                version="code-mower 0.6.0b3",
                distribution_version="0.6.0b3",
                steps=[
                    {
                        "command": ["code-mower", "doctor", "--easy", "--json"],
                        "returncode": 0,
                    }
                ],
            )

        self.assertEqual(scorecard["status"], "fail")
        failed = {check["id"] for check in scorecard["checks"] if check["status"] == "fail"}
        self.assertEqual(failed, {"cloud-export-metadata-bundle"})

    def test_installed_version_binding_rejects_mismatched_and_missing_versions(
        self,
    ) -> None:
        problems = code_mower_migration_readiness.installed_version_problems

        self.assertEqual(
            problems(version="code-mower 1.4.2", distribution_version="1.4.2"),
            [],
        )
        self.assertEqual(
            problems(
                version="code-mower 1.4.2",
                distribution_version="1.4.2",
                requested_version="1.4.2",
            ),
            [],
        )
        self.assertTrue(
            problems(version="code-mower 1.3.0", distribution_version="1.4.2")
        )
        self.assertTrue(
            problems(
                version="code-mower 1.4.2",
                distribution_version="1.4.2",
                requested_version="1.4.0",
            )
        )
        self.assertTrue(problems(version="code-mower", distribution_version="1.4.2"))
        self.assertTrue(
            problems(version="code-mower 1.4.2", distribution_version="")
        )
        self.assertTrue(problems(version="", distribution_version=""))

    def test_installed_version_binding_accepts_pep440_equivalent_spellings(self) -> None:
        problems = code_mower_migration_readiness.installed_version_problems

        # pip installs normalized metadata, so an equivalent requested spelling
        # of the same release is the requested candidate.
        for requested in ("1.4.2", "v1.4.2", "1.4.2.0", "1.4.2.0.0", " 1.4.2 "):
            with self.subTest(requested=requested):
                self.assertEqual(
                    problems(
                        version="code-mower 1.4.2",
                        distribution_version="1.4.2",
                        requested_version=requested,
                    ),
                    [],
                )

        for requested in ("1.4", "1.4.1", "1.4.3", "1.4.2rc1", "1.4.2.post1", "2!1.4.2", "1.4.2+local", "not-a-version"):
            with self.subTest(requested=requested):
                self.assertEqual(
                    problems(
                        version="code-mower 1.4.2",
                        distribution_version="1.4.2",
                        requested_version=requested,
                    ),
                    ["installed distribution version does not match the requested candidate"],
                )

        # Exact local, epoch, and prerelease candidates stay bound to the
        # metadata pip actually installed.
        for requested, installed in (
            ("1.4.2+local", "1.4.2+local"),
            ("1.4.2+build.01", "1.4.2+build.1"),
            ("2!1.4.2", "2!1.4.2"),
            ("1.4.2-rc.1", "1.4.2rc1"),
        ):
            with self.subTest(requested=requested, installed=installed):
                self.assertEqual(
                    problems(
                        version=f"code-mower {installed}",
                        distribution_version=installed,
                        requested_version=requested,
                    ),
                    [],
                )

    def test_installed_version_binding_rejects_invalid_installed_metadata(self) -> None:
        problems = code_mower_migration_readiness.installed_version_problems

        self.assertEqual(
            problems(version="code-mower not-a-version", distribution_version="not-a-version"),
            ["installed distribution version is not a valid version"],
        )
        # An identically malformed requested candidate must not pass binding
        # merely because the two strings match.
        self.assertEqual(
            problems(
                version="code-mower not-a-version",
                distribution_version="not-a-version",
                requested_version="not-a-version",
            ),
            [
                "installed distribution version is not a valid version",
                "installed distribution version does not match the requested candidate",
            ],
        )

    def test_packaging_is_a_declared_runtime_dependency(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        dependencies = pyproject["project"]["dependencies"]
        requirements = {
            canonicalize_name(Requirement(entry).name): Requirement(entry)
            for entry in dependencies
        }
        # The PEP 440 comparisons the release version binding relies on come
        # from `packaging`, so an installed distribution must carry it.
        self.assertIn("packaging", requirements)
        self.assertTrue(
            requirements["packaging"].specifier.filter([Version(packaging_version)]),
            f"declared packaging bound rejects the installed {packaging_version}",
        )

    def test_normalized_release_version_matches_packaging_semantics(self) -> None:
        agree = code_mower_migration_readiness.release_versions_agree
        normalized = code_mower_migration_readiness.normalized_release_version

        equivalent = (
            ("v1.4.2", "1.4.2"),
            ("1.4.2.0", "1.4.2"),
            (" 1.4.2 ", "1.4.2"),
            ("1.4.2-rc.1", "1.4.2rc1"),
            ("1.4.2.alpha2", "1.4.2a2"),
            ("1.4.2.post0", "1.4.2-0"),
            ("1.4.2-dev1", "1.4.2.dev1"),
            ("0!1.4.2", "1.4.2"),
            ("2!1.4.2", "2!1.4.2.0"),
            ("1.0+01", "1.0+1"),
            ("1.0+abc.01", "1.0+abc.1"),
            ("1.4.2+BUILD-1", "1.4.2+build.1"),
        )
        for left, right in equivalent:
            with self.subTest(left=left, right=right):
                self.assertEqual(Version(left), Version(right))
                self.assertTrue(agree(left, right))

        different = (
            ("1.4.2", "2.0.0"),
            ("1.4.2", "1.4.2rc1"),
            ("1.4.2", "1.4.2.post1"),
            ("1.4.2", "1.4.2.dev1"),
            ("1.4.2", "2!1.4.2"),
            ("1.4.2", "1.4.2+build.1"),
            ("1.0+abc.1", "1.0+abc.01a"),
            ("1.0+1", "1.0+2"),
        )
        for left, right in different:
            with self.subTest(left=left, right=right):
                self.assertNotEqual(Version(left), Version(right))
                self.assertFalse(agree(left, right))

        for invalid in ("nonsense", "1.4.2.0.0.nope", "", "==1.4.2", "1.4.2+"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(InvalidVersion):
                    Version(invalid)
                self.assertIsNone(normalized(invalid))
                # An invalid version never agrees, not even with itself.
                self.assertFalse(agree(invalid, invalid))
                self.assertFalse(agree(invalid, "1.4.2"))
                self.assertFalse(agree("1.4.2", invalid))

    def test_requested_candidate_version_binds_specs_and_wheels(self) -> None:
        requested = code_mower_migration_install.requested_candidate_version

        self.assertEqual(requested("code-mower==1.4.2"), "1.4.2")
        self.assertEqual(
            requested("/tmp/dist/code_mower-1.4.2-py3-none-any.whl"),
            "1.4.2",
        )
        self.assertEqual(requested("/tmp/dist/code_mower-1.4.2.tar.gz"), "1.4.2")
        self.assertEqual(requested("code-mower"), "")
        self.assertEqual(requested("code-mower>=1.4.2"), "")
        self.assertEqual(requested("."), "")
        self.assertEqual(
            requested("/tmp/dist/other_package-1.4.2-py3-none-any.whl"),
            "",
        )

    def test_requested_candidate_version_accepts_only_exact_requirements(self) -> None:
        requested = code_mower_migration_install.requested_candidate_version

        # Every exact PEP 440 candidate derives its normalized version, so it
        # stays bound to the metadata pip installs.
        accepted = (
            ("code-mower==1.4.2", "1.4.2"),
            ("code-mower ==1.4.2", "1.4.2"),
            ("code_mower==1.4.2", "1.4.2"),
            ("Code.Mower==1.4.2", "1.4.2"),
            ("code-mower==v1.4.2", "1.4.2"),
            ("code-mower==1.4.2.0", "1.4.2.0"),
            ("code-mower==1.4.2+local", "1.4.2+local"),
            ("code-mower==1.4.2+build.01", "1.4.2+build.1"),
            ("code-mower==2!1.4.2", "2!1.4.2"),
            ("code-mower==1.4.2-rc.1", "1.4.2rc1"),
        )
        for spec, version in accepted:
            with self.subTest(spec=spec):
                self.assertEqual(requested(spec), version)

        # Anything that does not name exactly one version for this
        # distribution establishes no candidate at all.
        rejected = (
            "code-mower",
            "code-mower>=1.4.2",
            "code-mower~=1.4.2",
            "code-mower!=1.4.2",
            "code-mower===1.4.2",
            "code-mower==1.4.*",
            "code-mower==1.4.2,!=1.4.2",
            "code-mower>=1.4.2,<2.0.0",
            "code-mower[coworker]==1.4.2",
            'code-mower==1.4.2; python_version >= "3.12"',
            "code-mower==not-a-version",
            "code-mower==",
            "==1.4.2",
            "other-package==1.4.2",
            "code mower==1.4.2",
            "code-mower@1.4.2",
        )
        for spec in rejected:
            with self.subTest(spec=spec):
                self.assertEqual(requested(spec), "")

    def test_exact_name_version_spec_parsing_is_standards_complete(self) -> None:
        parse = code_mower_migration_install._parse_exact_name_version_spec

        self.assertEqual(parse("Code_Mower==1.4.2"), ("code-mower", "1.4.2"))
        self.assertEqual(parse("code-mower==1.4.2+build_01"), ("code-mower", "1.4.2+build.1"))
        for spec in (
            "code-mower",
            "code-mower==1.4.*",
            "code-mower[coworker]==1.4.2",
            'code-mower==1.4.2; python_version < "3.13"',
            "code-mower @ https://example.invalid/code_mower-1.4.2-py3-none-any.whl",
            "code-mower==1.4.2,>=1.4.2",
            "code-mower==oops",
            "!!!",
        ):
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError):
                    parse(spec)

    def test_first_user_readiness_scorecard_fails_on_version_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            toy_repo = root / "toy-repo"
            outputs = root / "outputs"
            generated = toy_repo / ".code-mower.generated"
            (generated / ".code-mower").mkdir(parents=True)
            outputs.mkdir()
            for path in (
                generated / ".code-mower" / "policy.yml",
                generated / ".code-mower" / "AGENT_RULES.md",
            ):
                path.write_text("ok\n", encoding="utf-8")
            artifacts = code_mower_migration._first_user_artifacts(toy_repo)
            for key in (
                "draft_calibration_corpus",
                "draft_reviewer_value_report",
                "reviewer_value_report",
            ):
                Path(artifacts[key]).parent.mkdir(parents=True, exist_ok=True)
                Path(artifacts[key]).write_text("ok\n", encoding="utf-8")
            Path(artifacts["cloud_export"]).write_text(
                json.dumps(
                    {
                        "mode": "cloud-export",
                        "included_reports": [
                            {"kind": "reviewer-metrics"},
                            {"kind": "lane-policy"},
                            {"kind": "value-report"},
                        ],
                        "upload_ready": True,
                    }
                ),
                encoding="utf-8",
            )
            dry_run_upload = {
                "mode": "cloud-upload-dry-run",
                "privacy_mode": "metadata_and_reports",
                "requires_yes": True,
                "would_upload": False,
                "excluded_content": sorted(
                    code_mower_migration.PRIVACY_EXCLUDED_CONTENT
                ),
            }
            Path(artifacts["cloud_upload_dry_run"]).write_text(
                json.dumps(dry_run_upload),
                encoding="utf-8",
            )
            Path(artifacts["cloud_dogfood_dry_run"]).write_text(
                json.dumps({"status": "dry_run", "upload": dry_run_upload}),
                encoding="utf-8",
            )
            steps = [
                {
                    "command": ["code-mower", "doctor", "--easy", "--json"],
                    "returncode": 0,
                }
            ]

            stale_cli = code_mower_migration._first_user_readiness_scorecard(
                toy_repo=toy_repo,
                outputs=outputs,
                version="code-mower 1.3.0",
                distribution_version="1.4.2",
                steps=steps,
            )
            wrong_candidate = code_mower_migration._first_user_readiness_scorecard(
                toy_repo=toy_repo,
                outputs=outputs,
                version="code-mower 1.4.2",
                distribution_version="1.4.2",
                requested_version="1.4.0",
                steps=steps,
            )
            missing_metadata = code_mower_migration._first_user_readiness_scorecard(
                toy_repo=toy_repo,
                outputs=outputs,
                version="code-mower 1.4.2",
                distribution_version="",
                steps=steps,
            )

        for scorecard in (stale_cli, wrong_candidate, missing_metadata):
            self.assertEqual(scorecard["status"], "fail")
            failed = {
                check["id"] for check in scorecard["checks"] if check["status"] == "fail"
            }
            self.assertEqual(failed, {"package-installed"})

    def test_rehearsal_step_to_file_writes_stdout_and_creates_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "nested" / "stdout.json"
            completed = subprocess.CompletedProcess(
                ["code-mower", "example"],
                0,
                stdout='{"status":"pass"}\n',
                stderr="",
            )

            with mock.patch.object(
                code_mower_migration_install,
                "_run_rehearsal_step",
                return_value=completed,
            ) as run_step:
                result = code_mower_migration_install._run_rehearsal_step_to_file(
                    ["code-mower", "example"],
                    cwd=Path(tmp),
                    env={"PATH": os.defpath},
                    steps=[],
                    timeout=12,
                    stdout_path=output,
                )

            self.assertIs(result, completed)
            self.assertEqual(output.read_text(encoding="utf-8"), '{"status":"pass"}\n')
            run_step.assert_called_once_with(
                ["code-mower", "example"],
                cwd=Path(tmp),
                env={"PATH": os.defpath},
                steps=[],
                timeout=12,
            )

    def test_package_install_rehearsal_resolves_local_package_specs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "code-mower-source"
            package.mkdir()
            (package / "pyproject.toml").write_text(
                "[project]\nname = 'x'\n",
                encoding="utf-8",
            )

            self.assertEqual(
                code_mower_migration._resolve_install_package_spec(
                    ".",
                    base_dir=package,
                ),
                str(package.resolve()),
            )
            self.assertEqual(
                code_mower_migration._resolve_install_package_spec(
                    "git+https://github.com/codemower-ai/code-mower.git@v0.6.0-beta.3",
                    base_dir=package,
                ),
                "git+https://github.com/codemower-ai/code-mower.git@v0.6.0-beta.3",
            )
            self.assertEqual(
                code_mower_migration._resolve_install_package_spec(
                    "code-mower==0.6.0b3",
                    base_dir=package,
                ),
                "code-mower==0.6.0b3",
            )

    def test_wrapper_rehearsal_command_parser_preserves_quoted_spaces(self) -> None:
        self.assertEqual(
            release_readiness._resolve_command(
                "'/tmp/Code Mower/.venv/bin/code-mower' --example"
            ),
            ("/tmp/Code Mower/.venv/bin/code-mower", "--example"),
        )
        with tempfile.TemporaryDirectory(prefix="Code Mower ") as tmp:
            executable = Path(tmp) / "code-mower"
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            executable.chmod(0o755)

            self.assertEqual(
                release_readiness._resolve_command(str(executable)),
                (str(executable.resolve()),),
            )

    def test_package_install_rehearsal_supports_index_aware_pip_install(self) -> None:
        self.assertEqual(
            code_mower_migration._pip_install_command(
                Path("/tmp/venv/bin/python"),
                "code-mower==0.6.0b3",
                pip_index_url="https://pypi.org/simple/",
                pip_no_cache=True,
            ),
            [
                "/tmp/venv/bin/python",
                "-m",
                "pip",
                "--isolated",
                "install",
                "--no-cache-dir",
                "--index-url",
                "https://pypi.org/simple/",
                "code-mower==0.6.0b3",
            ],
        )

    def test_package_install_rehearsal_uses_robust_package_index_policy(self) -> None:
        self.assertEqual(
            code_mower_migration._pip_install_policy(
                uses_package_index=True,
                allow_package_index=True,
                pip_no_cache=False,
                pip_install_attempts=None,
            ),
            (True, 3),
        )
        self.assertEqual(
            code_mower_migration._pip_install_policy(
                uses_package_index=False,
                allow_package_index=False,
                pip_no_cache=False,
                pip_install_attempts=None,
            ),
            (False, 1),
        )

    def test_package_install_rehearsal_retries_package_index_installs(self) -> None:
        steps: list[dict[str, object]] = []

        sleep = self._run_mocked_pip_install(
            ["timeout", 0],
            steps=steps,
            retry_delay_seconds=0.25,
        )

        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0]["returncode"], -1)
        self.assertEqual(steps[0]["timeout_seconds"], 180)
        self.assertEqual(steps[0]["pip_install_attempt"], 1)
        self.assertEqual(steps[0]["retry_scheduled_seconds"], 0.25)
        self.assertEqual(steps[1]["pip_install_attempt"], 2)
        self.assertTrue(steps[1]["pip_cache_disabled"])
        sleep.assert_called_once_with(0.25)

    def test_package_install_rehearsal_classifies_package_index_specs(self) -> None:
        self.assertTrue(code_mower_migration._package_spec_uses_package_index("code-mower"))
        self.assertTrue(
            code_mower_migration._package_spec_uses_package_index(
                "code-mower==1.4.2"
            )
        )
        self.assertFalse(code_mower_migration._package_spec_uses_package_index("."))
        self.assertFalse(
            code_mower_migration._package_spec_uses_package_index("/tmp/code-mower")
        )
        self.assertFalse(
            code_mower_migration._package_spec_uses_package_index(
                "git+https://github.com/codemower-ai/code-mower.git@v1.4.2"
            )
        )

    def test_package_install_rehearsal_requires_package_index_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp) / "rehearsal"

            with self.assertRaisesRegex(ValueError, "--allow-package-index"):
                code_mower_migration.run_package_install_rehearsal(
                    package_spec="code-mower==1.4.2",
                    work_dir=work_dir,
                )

            self.assertFalse(work_dir.exists())

    def test_package_install_rehearsal_cli_default_is_non_network_fail_fast(self) -> None:
        out = StringIO()

        with redirect_stdout(out):
            status = release_readiness.main(["package-install-rehearsal", "--json"])

        payload = json.loads(out.getvalue())
        self.assertEqual(status, 1)
        self.assertEqual(payload["status"], "fail")
        self.assertIn("--allow-package-index", payload["error"])
        self.assertEqual(payload["steps"], [])

    def test_package_install_rehearsal_cli_passes_network_opt_ins(self) -> None:
        with mock.patch.object(
            code_mower_migration,
            "run_package_install_rehearsal",
            return_value={"status": "pass"},
        ) as rehearsal:
            status = release_readiness.main(
                [
                    "package-install-rehearsal",
                    "--package-spec",
                    "code-mower==1.4.2",
                    "--allow-package-index",
                    "--upgrade-pip",
                    "--pip-no-cache",
                    "--pip-install-attempts",
                    "5",
                    "--pip-retry-delay",
                    "0.5",
                    "--json",
                ]
            )

        self.assertEqual(status, 0)
        self.assertTrue(rehearsal.call_args.kwargs["allow_package_index"])
        self.assertTrue(rehearsal.call_args.kwargs["upgrade_pip"])
        self.assertTrue(rehearsal.call_args.kwargs["pip_no_cache"])
        self.assertEqual(rehearsal.call_args.kwargs["pip_install_attempts"], 5)
        self.assertEqual(rehearsal.call_args.kwargs["pip_retry_delay_seconds"], 0.5)

    def test_package_install_rehearsal_cli_keeps_local_path_offline_by_default(
        self,
    ) -> None:
        with mock.patch.object(
            code_mower_migration,
            "run_package_install_rehearsal",
            return_value={"status": "pass"},
        ) as rehearsal:
            status = release_readiness.main(
                [
                    "package-install-rehearsal",
                    "--package-spec",
                    ".",
                    "--json",
                ]
            )

        self.assertEqual(status, 0)
        self.assertFalse(rehearsal.call_args.kwargs["allow_package_index"])
        self.assertFalse(rehearsal.call_args.kwargs["upgrade_pip"])

    def test_package_install_rehearsal_fails_closed_on_retired_local_command(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp) / "rehearsal"
            with self.assertRaisesRegex(ValueError, "retired in v4.1.0"):
                code_mower_migration.run_package_install_rehearsal(
                    package_spec=".",
                    local_command=("code-mower",),
                    work_dir=work_dir,
                )
            self.assertFalse(work_dir.exists())

            for bad_value in ("code-mower", "", "   "):
                out = StringIO()
                with redirect_stdout(out):
                    status = release_readiness.main(
                        [
                            "package-install-rehearsal",
                            "--package-spec",
                            ".",
                            "--local-command",
                            bad_value,
                            "--work-dir",
                            str(work_dir),
                            "--json",
                        ]
                    )
                payload = json.loads(out.getvalue())
                self.assertEqual(status, 1)
                self.assertEqual(payload["status"], "fail")
                self.assertIn("retired in v4.1.0", payload["error"])
                self.assertFalse(work_dir.exists())

    def test_release_readiness_top_level_help_lists_package_install_rehearsal(
        self,
    ) -> None:
        for flag in ("-h", "--help"):
            out = StringIO()
            with redirect_stdout(out), self.assertRaisesRegex(SystemExit, "^0$"):
                release_readiness.main([flag])
            help_text = out.getvalue()
            self.assertIn("release-readiness", help_text)
            self.assertIn("package-install-rehearsal", help_text)

    def test_package_install_rehearsal_resolves_python_command_from_path(self) -> None:
        with mock.patch("shutil.which", return_value="/opt/example/bin/python3.12"):
            self.assertEqual(
                code_mower_migration._resolve_python_executable(Path("python3.12")),
                Path("/opt/example/bin/python3.12"),
            )

    def test_package_install_rehearsal_rejects_missing_python_command(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "Python executable not found on PATH"):
                code_mower_migration._resolve_python_executable(Path("python3.12"))

    def test_release_readiness_reports_package_index_promotion_gate(self) -> None:
        payload = release_readiness.render_release_readiness(ROOT)

        self.assertEqual(payload["status"], "pass")
        self.assertEqual(payload["version"], CURRENT_VERSION)
        self.assertEqual(payload["release_tag"], CURRENT_TAG)
        self.assertEqual(payload["alpha_tag"], CURRENT_TAG)
        self.assertEqual(payload["package_index_spec"], CURRENT_SPEC)
        check_ids = {check["id"]: check for check in payload["checks"]}
        self.assertEqual(check_ids["package-version-consistency"]["status"], "pass")
        self.assertEqual(check_ids["policy-v2-valid"]["status"], "pass")
        self.assertEqual(check_ids["shipped-runtime-config-valid"]["status"], "pass")
        self.assertEqual(check_ids["testpypi-gate"]["status"], "pass")
        self.assertEqual(check_ids["pypi-gate"]["status"], "pass")
        self.assertEqual(check_ids["trusted-publishing-runbook"]["status"], "pass")
        self.assertEqual(check_ids["ci-package-install-rehearsal"]["status"], "pass")
        self.assertEqual(check_ids["public-maintainer-docs"]["status"], "pass")
        self.assertEqual(check_ids["public-docs-linked-from-readme"]["status"], "pass")
        self.assertEqual(check_ids["public-support-redaction-guidance"]["status"], "pass")
        commands = {action["id"]: action["command"] for action in payload["next_actions"]}
        urls = {action["id"]: action.get("url", "") for action in payload["next_actions"]}
        self.assertIn(f"--ref {CURRENT_TAG}", commands["dry-run-release-workflow"])
        self.assertNotIn("--ref main", commands["dry-run-release-workflow"])
        self.assertIn("publish-testpypi-candidate", commands)
        self.assertNotIn("testpypi-install-rehearsal", commands)
        self.assertIn("testpypi-source-exclusive-qualification", commands)
        actions = {action["id"]: action for action in payload["next_actions"]}
        self.assertIs(actions["publish-testpypi-candidate"]["optional"], True)
        self.assertIs(actions["testpypi-source-exclusive-qualification"]["optional"], True)
        self.assertTrue(actions["publish-testpypi-candidate"]["title"].startswith("Optional:"))
        release = commands["create-github-release"]
        self.assertNotIn("CODE_MOWER_CANDIDATE_RUN_ID", release)
        self.assertIn("scripts/release_candidate.py verify", release)
        self.assertIn("scripts/release_candidate.py resolve-run", release)
        self.assertIn("CODE_MOWER_TESTPYPI_PUBLISH", release)
        self.assertIn("CODE_MOWER_PYPI_PUBLISH", release)
        self.assertIn(f'--title "Code Mower {CURRENT_TAG}"', release)
        self.assertIn('--notes-file "$GITHUB_RELEASE_NOTES"', release)
        self.assertIn(f"$CANDIDATE_DIR/{CURRENT_WHEEL_NAME}", release)
        self.assertEqual(
            actions["create-github-release"]["required_env"],
            ["CANDIDATE_DIR", "CANDIDATE_RUN_ID", "RELEASE_SHA", "GITHUB_RELEASE_NOTES"],
        )
        self.assertEqual(
            check_ids["package-index-rehearsal-docs"]["status"], "pass"
        )
        self.assertEqual(
            check_ids["package-index-rehearsal-docs"]["detail"][
                "unsafe_multi_index_docs"
            ],
            [],
        )
        self.assertEqual(
            payload["setup_urls"]["github_environments"],
            "https://github.com/codemower-ai/code-mower/settings/environments",
        )
        self.assertEqual(
            payload["setup_urls"]["testpypi_trusted_publishers"],
            "https://test.pypi.org/manage/project/code-mower/settings/publishing/",
        )
        self.assertEqual(
            urls["dry-run-release-workflow"],
            "https://github.com/codemower-ai/code-mower/actions/workflows/release.yml",
        )

    def test_package_index_rehearsal_docs_rejects_unsafe_multi_index_pairing(
        self,
    ) -> None:
        def add_unsafe_pairing(docs: dict[str, str]) -> None:
            docs["docs/first-user-install-rehearsal.md"] += (
                "\n```bash\ncode-mower migration package-install-rehearsal "
                "--package-spec code-mower==1.4.2 --allow-package-index "
                "--pip-index-url https://test.pypi.org/simple/ "
                "--pip-extra-index-url https://pypi.org/simple/ --json\n```\n"
            )

        check = self._package_index_docs_check(add_unsafe_pairing)

        self.assertEqual(check["status"], "fail")
        self.assertEqual(
            check["detail"]["unsafe_multi_index_docs"],
            ["docs/first-user-install-rehearsal.md"],
        )

    def test_package_index_rehearsal_docs_requires_source_exclusive_contract(
        self,
    ) -> None:
        def drop_safe_marker(docs: dict[str, str]) -> None:
            for relative_path, text in docs.items():
                docs[relative_path] = text.replace("--package-source testpypi", "")

        check = self._package_index_docs_check(drop_safe_marker)

        self.assertEqual(check["status"], "fail")

    def test_package_index_rehearsal_docs_reject_qualification_doc_regression(
        self,
    ) -> None:
        for marker in release_readiness.UNSAFE_MULTI_INDEX_MARKERS:
            with self.subTest(marker=marker):

                def add_marker(docs: dict[str, str], marker: str = marker) -> None:
                    docs["docs/release-qualification.md"] += f"\n{marker}\n"

                check = self._package_index_docs_check(add_marker)

                self.assertEqual(check["status"], "fail")
                self.assertIn(
                    "docs/release-qualification.md",
                    check["detail"]["unsafe_multi_index_docs"],
                )

    def test_release_readiness_fails_on_invalid_policy_v2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            policy_path = repo / ".code-mower" / "policy.yml"
            policy_path.parent.mkdir(parents=True)
            policy_path.write_text("version: 2\npreset: nonexistent\n", encoding="utf-8")
            payload = release_readiness.render_release_readiness(repo)

        check_ids = {check["id"]: check for check in payload["checks"]}
        self.assertEqual(check_ids["policy-v2-valid"]["status"], "fail")
        self.assertTrue(check_ids["policy-v2-valid"]["detail"]["problems"])

    def test_release_readiness_fails_on_invalid_shipped_runtime_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            providers_path = repo / "src" / "code_mower" / "templates" / "providers.yml"
            providers_path.parent.mkdir(parents=True)
            providers_path.write_text("version: 99\nprovider_templates: {}\nprofiles: {}\n", encoding="utf-8")
            payload = release_readiness.render_release_readiness(repo)

        check_ids = {check["id"]: check for check in payload["checks"]}
        self.assertEqual(check_ids["shipped-runtime-config-valid"]["status"], "fail")
        self.assertTrue(check_ids["shipped-runtime-config-valid"]["detail"]["problems"])

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github" / "workflows").mkdir(parents=True)
            (repo / ".github" / "workflows" / "release-candidate.yml").write_text("name: rc\n", encoding="utf-8")
            payload = release_readiness.render_release_readiness(repo)
        missing_check = {c["id"]: c for c in payload["checks"]}["shipped-runtime-config-valid"]
        self.assertEqual(missing_check["status"], "fail")
        self.assertIn("missing src/code_mower/templates/code-mower.example.yml", missing_check["detail"]["problems"])

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            tpl_dir = repo / "src" / "code_mower" / "templates"
            tpl_dir.mkdir(parents=True)
            (tpl_dir / "providers.yml").write_text("version: 1\nprovider_templates: {}\nprofiles: {}\n", encoding="utf-8")
            (tpl_dir / "code-mower.example.yml").write_text(
                (ROOT / "src" / "code_mower" / "templates" / "code-mower.example.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            payload = release_readiness.render_release_readiness(repo)
        cov_check = {c["id"]: c for c in payload["checks"]}["shipped-runtime-config-valid"]
        self.assertEqual(cov_check["status"], "fail")
        self.assertTrue(any("starter lanes missing" in p for p in cov_check["detail"]["problems"]))

    def test_package_install_rehearsal_toy_repo_uses_shared_scratch_identity(
        self,
    ) -> None:
        git = shutil.which("git")
        if not git:
            self.skipTest("git is required for the scratch identity check")
        with tempfile.TemporaryDirectory() as tmp:
            toy_repo = Path(tmp) / "toy-repo"
            steps: list[dict[str, object]] = []
            code_mower_migration_install._write_public_rehearsal_toy_repo(
                toy_repo,
                steps=steps,
                env=os.environ.copy(),
                timeout=10,
            )

            name = subprocess.check_output(
                [git, "config", "user.name"],
                cwd=toy_repo,
                text=True,
            ).strip()
            email = subprocess.check_output(
                [git, "config", "user.email"],
                cwd=toy_repo,
                text=True,
            ).strip()

        self.assertEqual(name, code_mower_git_identity.SCRATCH_GIT_USER_NAME)
        self.assertEqual(email, code_mower_git_identity.SCRATCH_GIT_USER_EMAIL)

    def test_easy_mode_smoke_covers_dogfood_dry_run(self) -> None:
        smoke_text = (ROOT / "scripts/smoke_easy_mode.py").read_text(encoding="utf-8")
        self.assertIn('"dogfood"', smoke_text)
        self.assertIn('"--json"', smoke_text)
        self.assertIn("cloud-dogfood-dry-run.json", smoke_text)

    def test_fresh_clone_rehearsal_uses_venv_code_mower_for_smoke(self) -> None:
        rehearsal_text = (ROOT / "scripts/fresh_clone_rehearsal.py").read_text(
            encoding="utf-8"
        )

        self.assertIn('"scripts/smoke_easy_mode.py"', rehearsal_text)
        self.assertIn('"--code-mower-bin"', rehearsal_text)
        self.assertIn("str(_venv_code_mower(venv_dir))", rehearsal_text)


if __name__ == "__main__":
    unittest.main()
