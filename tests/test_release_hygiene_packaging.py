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
from code_mower import migration as code_mower_migration
from code_mower import migration_install as code_mower_migration_install
from code_mower import migration_readiness as code_mower_migration_readiness
from code_mower import next_steps
from code_mower import package as code_mower_package
from code_mower import package_content as code_mower_package_content
from code_mower import package_paths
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
        self.assertIs(
            code_mower_package.load_provider_templates,
            package_paths.load_provider_templates,
        )
        self.assertIs(
            code_mower_package.resolve_provider_templates_path,
            package_paths.resolve_provider_templates_path,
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
            "lanes/run_mac_lane.sh",
        ):
            with self.subTest(template=relative_path):
                self.assertTrue((template_root / relative_path).is_file())
        self.assertEqual(
            (ROOT / "tools/reviewer_value_report.example.md").read_text(
                encoding="utf-8"
            ),
            (template_root / "reviewer-value-report.example.md").read_text(
                encoding="utf-8"
            ),
        )

    def test_fresh_package_projects_authored_templates_without_drift(self) -> None:
        plan = code_mower_package.render_package_plan(
            code_mower_package.load_config(
                ROOT / "src/code_mower/templates/code-mower.example.yml"
            ),
            code_mower_package.load_provider_templates(
                ROOT / "src/code_mower/templates/providers.yml"
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "package"
            code_mower_package.materialize_package_plan(
                plan, output_dir=output, repo_root=ROOT
            )
            projected = 0
            for target in (output / "templates").rglob("*"):
                if not target.is_file():
                    continue
                authored = (
                    ROOT
                    / "src/code_mower/templates"
                    / target.relative_to(output / "templates")
                )
                if not authored.is_file() or target.name == "providers.yml":
                    continue
                self.assertEqual(target.read_bytes(), authored.read_bytes())
                projected += 1
            self.assertGreaterEqual(projected, 16)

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

    def test_package_manifest_has_no_local_output_path(self) -> None:
        manifest = json.loads(
            (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["output_dir"], "<generated-output-dir>")

    def test_package_manifest_version_matches_source_version(self) -> None:
        manifest = json.loads(
            (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8")
        )
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

        self.assertEqual(manifest["package"]["version"], __version__)
        self.assertIn(f'version = "{__version__}"', pyproject)

    def test_package_manifest_excludes_generated_cache_artifacts(self) -> None:
        forbidden_fragments = (
            "__pycache__",
            ".pytest_cache",
            ".ruff_cache",
            ".mypy_cache",
            ".egg-info",
        )
        forbidden_suffixes = (".pyc", ".pyo")

        package_entries = {
            value
            for source, target, _mode in code_mower_package.PACKAGE_FILES
            for value in (source, target)
        }
        bad_package_entries = sorted(
            entry
            for entry in package_entries
            if any(fragment in entry for fragment in forbidden_fragments)
            or entry.endswith(forbidden_suffixes)
        )
        self.assertEqual(bad_package_entries, [])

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

    def test_package_manifest_has_unique_targets_and_known_source_reuse(self) -> None:
        from collections import Counter

        sources = [source for source, _target, _mode in code_mower_package.PACKAGE_FILES]
        targets = [target for _source, target, _mode in code_mower_package.PACKAGE_FILES]
        self.assertEqual(len(targets), len(set(targets)))
        expected_source_reuse = {
            "src/code_mower/templates/builder-experiment.example.json",
            "src/code_mower/templates/calibration-corpus.example.json",
            "src/code_mower/templates/calibration-corpus.json",
            "src/code_mower/templates/context-packs.example.json",
            "src/code_mower/templates/lanes/lineage-producer.sh",
            "src/code_mower/templates/reviewer-spend.example.json",
            "src/code_mower/templates/reviewer-value-report.example.md",
            "src/code_mower/templates/slack/app-manifest.json",
        }
        repeated_sources = {
            source for source, count in Counter(sources).items() if count > 1
        }
        self.assertEqual(repeated_sources, expected_source_reuse)

    def test_package_materializer_includes_internal_package_seams(self) -> None:
        packaged_targets = {target for _, target, _ in code_mower_package.PACKAGE_FILES}
        expected_targets = {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / "src/code_mower").glob("*.py")
            if path.name != "__init__.py"
        }
        package_dirs = (
            "src/code_mower/calibration",
            "src/code_mower/cloud_client",
            "src/code_mower/doctor_checks",
            "src/code_mower/provider_runners",
        )
        for package_dir in package_dirs:
            expected_targets.update(
                path.relative_to(ROOT).as_posix()
                for path in (ROOT / package_dir).glob("*.py")
            )

        for target in sorted(expected_targets):
            with self.subTest(target=target):
                self.assertIn(target, packaged_targets)

    def test_package_helpers_use_existing_canonical_sources(self) -> None:
        packaged_sources_by_target = {
            target: source for source, target, _ in code_mower_package.PACKAGE_FILES
        }
        for source in packaged_sources_by_target.values():
            with self.subTest(source=source):
                self.assertTrue((ROOT / source).is_file())
        expected_sources = {
            "src/code_mower/package.py": "src/code_mower/package.py",
            "src/code_mower/package_content.py": "src/code_mower/package_content.py",
            "src/code_mower/package_manifest.py": "src/code_mower/package_manifest.py",
            "src/code_mower/package_rendering.py": "src/code_mower/package_rendering.py",
            "src/code_mower/package_static.py": "src/code_mower/package_static.py",
            "src/code_mower/prompts.py": "src/code_mower/prompts.py",
            "src/code_mower/versioning.py": "tools/code_mower_versioning.py",
        }
        for target, source in expected_sources.items():
            with self.subTest(target=target):
                self.assertEqual(packaged_sources_by_target[target], source)

        self.assertEqual(
            (ROOT / "src/code_mower/versioning.py").read_text(encoding="utf-8"),
            (ROOT / "tools/code_mower_versioning.py").read_text(encoding="utf-8"),
        )

    def test_package_content_legacy_tools_import_falls_back_without_tools_shim(self) -> None:
        original_path = list(sys.path)
        saved_modules = {
            key: sys.modules.get(key)
            for key in ("tools", "tools.code_mower_package_content")
            if key in sys.modules
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tools_dir = tmp_path / "tools"
            tools_dir.mkdir()
            tools_dir.joinpath("__init__.py").write_text("", encoding="utf-8")
            tools_dir.joinpath("code_mower_package_content.py").write_text(
                (ROOT / "src/code_mower/package_content.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            try:
                sys.path.insert(0, str(tmp_path))
                sys.modules.pop("tools", None)
                sys.modules.pop("tools.code_mower_package_content", None)
                legacy_module = __import__(
                    "tools.code_mower_package_content",
                    fromlist=["current_alpha_package_spec"],
                )
                self.assertEqual(
                    legacy_module.current_alpha_package_spec("0.6.0b3"),
                    "code-mower==0.6.0b3",
                )
            finally:
                sys.path[:] = original_path
                sys.modules.pop("tools", None)
                sys.modules.pop("tools.code_mower_package_content", None)
                for key, module in saved_modules.items():
                    if module is not None:
                        sys.modules[key] = module

    def test_package_content_legacy_tools_import_is_self_contained_with_tools_shim(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tools_dir = tmp_path / "tools"
            tools_dir.mkdir()
            tools_dir.joinpath("__init__.py").write_text("", encoding="utf-8")
            for filename in (
                "code_mower_package_content.py",
                "code_mower_versioning.py",
            ):
                tools_dir.joinpath(filename).write_text(
                    (ROOT / "tools" / filename).read_text(encoding="utf-8")
                    if (ROOT / "tools" / filename).is_file()
                    else (ROOT / "src/code_mower/package_content.py").read_text(
                        encoding="utf-8",
                    ),
                    encoding="utf-8",
                )

            completed = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "from tools import code_mower_package_content as c; "
                        "print(c.current_alpha_package_spec('0.6.0b3'))"
                    ),
                ],
                cwd=tmp_path,
                env={"PYTHONPATH": str(tmp_path), "PATH": os.environ.get("PATH", "")},
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            completed.stdout.strip(),
            "code-mower==0.6.0b3",
        )

    def test_package_rendering_legacy_fallback_stays_valid_yaml_subset(self) -> None:
        payload = {
            "providers": {
                "codex": {"enabled": True, "labels": ["needs-codex-audit"]},
                "local": {"enabled": False, "labels": []},
            }
        }

        rendered = code_mower_package._render_provider_catalog_json_fallback(payload)

        self.assertEqual(json.loads(rendered), payload)
        self.assertTrue(rendered.endswith("\n"))

    def test_package_materializer_prefers_loaded_checkout_before_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                code_mower_package.Path, "cwd", return_value=Path(tmp)
            ):
                roots = code_mower_package._candidate_package_source_roots()

        self.assertEqual(roots[0], ROOT)
        self.assertEqual(roots[-1], Path(tmp).resolve())

    def test_package_materializer_preserves_explicit_default_named_config(self) -> None:
        self.assertEqual(
            code_mower_package.resolve_package_config_path(
                code_mower_package.DEFAULT_PACKAGE_CONFIG,
                explicit=True,
            ),
            Path(code_mower_package.DEFAULT_PACKAGE_CONFIG),
        )
        self.assertIn(
            "src/code_mower/templates/code-mower.example.yml",
            code_mower_package.resolve_package_config_path(
                code_mower_package.DEFAULT_PACKAGE_CONFIG
            ).as_posix(),
        )

    def test_package_materializer_prefers_explicit_repo_root_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_path = root / "src/code_mower/__init__.py"
            init_path.parent.mkdir(parents=True)
            init_path.write_text(
                '"""Code Mower package."""\n\n__version__ = "9.9.9a1"\n',
                encoding="utf-8",
            )

            self.assertEqual(
                code_mower_package._running_code_mower_version(root),
                "9.9.9a1",
            )

    def test_package_materializer_can_run_from_extracted_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = code_mower_package.main(
                    [
                        str(ROOT / "src/code_mower/templates/code-mower.example.yml"),
                        "--output-dir",
                        tmp,
                        "--json",
                    ]
                )

            self.assertEqual(code, 0)
            output_dir = Path(tmp)
            self.assertTrue((output_dir / "pyproject.toml").is_file())
            self.assertTrue(
                (output_dir / "src/code_mower/cloud_client/dogfood.py").is_file()
            )
            self.assertIn(
                f'version = "{CURRENT_VERSION}"',
                (output_dir / "pyproject.toml").read_text(encoding="utf-8"),
            )
            self.assertIn(
                f'__version__ = "{CURRENT_VERSION}"',
                (output_dir / "src/code_mower/__init__.py").read_text(
                    encoding="utf-8"
                ),
            )
            manifest = json.loads(
                (output_dir / "code-mower-package-manifest.json").read_text(
                    encoding="utf-8"
                )
            )
            sources = {entry["source"] for entry in manifest["files_written"]}
            self.assertIn("src/code_mower/cloud_client/dogfood.py", sources)
            self.assertIn("src/code_mower/templates/code-mower.example.yml", sources)

    def test_package_materializer_resolves_default_config_from_extracted_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = code_mower_package.main(
                    [
                        "--output-dir",
                        tmp,
                        "--json",
                    ]
                )

            self.assertEqual(code, 0)
            output_dir = Path(tmp)
            self.assertTrue(
                (output_dir / "src/code_mower/templates/code-mower.example.yml").is_file()
            )

    def test_cli_package_resolves_default_config_from_extracted_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = code_mower_cli._package_main(
                    [
                        "--output-dir",
                        tmp,
                        "--json",
                    ]
                )

            self.assertEqual(code, 0)
            output_dir = Path(tmp)
            self.assertTrue(
                (output_dir / "src/code_mower/templates/code-mower.example.yml").is_file()
            )

    def test_package_install_rehearsal_covers_first_user_artifacts(self) -> None:
        migration_text = "\n".join(
            [
                (ROOT / "src/code_mower/migration.py").read_text(encoding="utf-8"),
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
        # The generated package tree must publish the same runtime contract.
        generated = tomllib.loads(
            code_mower_package_content._pyproject_text("code-mower", version=__version__)
        )
        self.assertEqual(generated["project"]["dependencies"], dependencies)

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
            code_mower_migration._resolve_command(
                "'/tmp/Code Mower/.venv/bin/code-mower' --example"
            ),
            ("/tmp/Code Mower/.venv/bin/code-mower", "--example"),
        )
        with tempfile.TemporaryDirectory(prefix="Code Mower ") as tmp:
            executable = Path(tmp) / "code-mower"
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            executable.chmod(0o755)

            self.assertEqual(
                code_mower_migration._resolve_command(str(executable)),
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
            status = code_mower_migration.main(["package-install-rehearsal", "--json"])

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
            status = code_mower_migration.main(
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
            status = code_mower_migration.main(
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
        self.assertEqual(
            check_ids["materialized-package-version-consistency"]["status"],
            "pass",
        )
        manifest_check = check_ids["committed-package-manifest-version"]
        self.assertEqual(manifest_check["status"], "pass")
        self.assertEqual(manifest_check["detail"]["manifest_version"], CURRENT_VERSION)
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

    def test_release_readiness_fails_on_materialized_package_version_drift(
        self,
    ) -> None:
        with mock.patch.object(
            release_readiness.package_module,
            "_init_py_text",
            return_value='"""Code Mower package."""\n\n__version__ = "0.0.0"\n',
        ):
            payload = release_readiness.render_release_readiness(ROOT)

        check_ids = {check["id"]: check for check in payload["checks"]}
        check = check_ids["materialized-package-version-consistency"]
        self.assertEqual(check["status"], "fail")
        self.assertEqual(check["detail"]["source_version"], CURRENT_VERSION)
        self.assertEqual(check["detail"]["generated_init_version"], "0.0.0")

    def test_release_readiness_fails_on_committed_manifest_version_drift(self) -> None:
        with mock.patch.object(
            release_readiness,
            "_committed_manifest_version",
            return_value="0.5.0b53",
        ):
            payload = release_readiness.render_release_readiness(ROOT)

        check_ids = {check["id"]: check for check in payload["checks"]}
        check = check_ids["committed-package-manifest-version"]
        self.assertEqual(payload["status"], "fail")
        self.assertEqual(check["status"], "fail")
        self.assertEqual(check["detail"]["manifest_version"], "0.5.0b53")
        self.assertEqual(check["detail"]["init_version"], CURRENT_VERSION)

    def test_committed_package_manifest_matches_freshly_generated_inventory(self) -> None:
        committed_text = (ROOT / "code-mower-package-manifest.json").read_text(
            encoding="utf-8"
        )
        generated = code_mower_package.generate_committed_package_manifest(ROOT)

        self.assertEqual(
            committed_text,
            code_mower_package.committed_package_manifest_text(generated),
        )
        self.assertEqual(generated["output_dir"], "<generated-output-dir>")
        self.assertEqual(generated["package"]["version"], __version__)
        targets = {entry["target"] for entry in generated["files_written"]}
        self.assertIn("docs/context-graph-lifecycle.md", targets)
        self.assertIn("docs/graphify-evaluation.md", targets)

    def test_release_readiness_accepts_the_exact_regenerated_manifest(self) -> None:
        check = self._manifest_drift_check(lambda manifest: None)

        self.assertEqual(check["status"], "pass")
        self.assertEqual(check["detail"]["missing_targets"], [])
        self.assertEqual(check["detail"]["unexpected_targets"], [])
        self.assertEqual(check["detail"]["changed_targets"], [])
        self.assertEqual(check["detail"]["malformed_rows"], [])
        self.assertEqual(check["detail"]["duplicate_targets"], [])
        self.assertEqual(
            check["detail"]["committed_row_count"],
            check["detail"]["generated_row_count"],
        )

    def test_committed_manifest_rejects_duplicate_object_keys(self) -> None:
        cases = {
            "top-level": ('"mode":', '"mode": "package", "mode":'),
            "nested package": ('"version":', '"version": "0.0.1", "version":'),
            "file row": ('"target":', '"target": "docs/other.md", "target":'),
            "deferred row": ('"reason":', '"reason": "other", "reason":'),
        }
        for label, (replace, duplicate) in cases.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                (repo / code_mower_package.COMMITTED_PACKAGE_MANIFEST).write_text(
                    self._duplicated_manifest_text(replace, duplicate),
                    encoding="utf-8",
                )

                self.assertIsNone(release_readiness._committed_manifest(repo))

                drift = release_readiness._committed_manifest_drift(repo)
                self.assertFalse(drift["matches"])
                self.assertIn("repeats an object key", drift["error"])

    def test_committed_manifest_accepts_reordered_keys_and_whitespace(self) -> None:
        manifest = json.loads(
            (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8")
        )
        reordered = dict(reversed(list(manifest.items())))
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / code_mower_package.COMMITTED_PACKAGE_MANIFEST).write_text(
                json.dumps(reordered, indent=4, sort_keys=False) + "\n\n",
                encoding="utf-8",
            )

            loaded = release_readiness._committed_manifest(repo)

        self.assertEqual(loaded, manifest)

    def test_release_readiness_fails_on_stale_committed_manifest(self) -> None:
        def truncate(manifest: dict) -> None:
            manifest["files_written"] = manifest["files_written"][:307]

        check = self._manifest_drift_check(truncate)

        self.assertEqual(check["status"], "fail")
        self.assertEqual(check["detail"]["committed_row_count"], 307)
        self.assertGreater(
            check["detail"]["generated_row_count"],
            check["detail"]["committed_row_count"],
        )
        self.assertTrue(check["detail"]["missing_targets"])

    def test_release_readiness_fails_on_missing_manifest_entry(self) -> None:
        def drop_lifecycle_doc(manifest: dict) -> None:
            manifest["files_written"] = [
                entry
                for entry in manifest["files_written"]
                if entry["target"] != "docs/context-graph-lifecycle.md"
            ]

        check = self._manifest_drift_check(drop_lifecycle_doc)

        self.assertEqual(check["status"], "fail")
        self.assertEqual(
            check["detail"]["missing_targets"], ["docs/context-graph-lifecycle.md"]
        )

    def test_release_readiness_fails_on_changed_manifest_source_mapping(self) -> None:
        def rewrite_source(manifest: dict) -> None:
            for entry in manifest["files_written"]:
                if entry["target"] == "docs/context-graph-lifecycle.md":
                    entry["source"] = "docs/graphify-evaluation.md"

        check = self._manifest_drift_check(rewrite_source)

        self.assertEqual(check["status"], "fail")
        self.assertEqual(
            check["detail"]["changed_targets"], ["docs/context-graph-lifecycle.md"]
        )

    def test_release_readiness_fails_on_changed_manifest_kind_mapping(self) -> None:
        def rewrite_kind(manifest: dict) -> None:
            for entry in manifest["files_written"]:
                if entry["target"] == "docs/context-graph-lifecycle.md":
                    entry["kind"] = "source"

        check = self._manifest_drift_check(rewrite_kind)

        self.assertEqual(check["status"], "fail")
        self.assertEqual(
            check["detail"]["changed_targets"], ["docs/context-graph-lifecycle.md"]
        )

    def test_release_readiness_fails_on_extra_manifest_entry(self) -> None:
        def add_unexpected(manifest: dict) -> None:
            manifest["files_written"].append(
                {
                    "target": "docs/not-packaged.md",
                    "source": "docs/not-packaged.md",
                    "kind": "doc",
                }
            )

        check = self._manifest_drift_check(add_unexpected)

        self.assertEqual(check["status"], "fail")
        self.assertEqual(check["detail"]["unexpected_targets"], ["docs/not-packaged.md"])

    def test_release_readiness_fails_on_duplicate_manifest_targets(self) -> None:
        def duplicate_row(manifest: dict) -> None:
            rows = manifest["files_written"]
            duplicated = next(
                row
                for row in rows
                if row["target"] == "docs/context-graph-lifecycle.md"
            )
            rows.append(dict(duplicated))

        check = self._manifest_drift_check(duplicate_row)

        self.assertEqual(check["status"], "fail")
        self.assertEqual(
            check["detail"]["duplicate_targets"], ["docs/context-graph-lifecycle.md"]
        )
        self.assertEqual(check["detail"]["missing_targets"], [])
        self.assertEqual(check["detail"]["unexpected_targets"], [])
        self.assertEqual(check["detail"]["changed_targets"], [])

    def test_release_readiness_fails_on_non_object_manifest_row(self) -> None:
        def replace_with_string(manifest: dict) -> None:
            manifest["files_written"][0] = "docs/context-graph-lifecycle.md"

        check = self._manifest_drift_check(replace_with_string)

        self.assertEqual(check["status"], "fail")
        self.assertIn("row 0 is not an object", check["detail"]["malformed_rows"])

    def test_release_readiness_fails_on_manifest_row_missing_keys(self) -> None:
        def drop_kind(manifest: dict) -> None:
            manifest["files_written"][0].pop("kind")

        check = self._manifest_drift_check(drop_kind)

        self.assertEqual(check["status"], "fail")
        self.assertIn("row 0 is missing kind", check["detail"]["malformed_rows"])

    def test_release_readiness_fails_on_unexpected_manifest_row_key(self) -> None:
        def add_key(manifest: dict) -> None:
            manifest["files_written"][0]["mode"] = "0644"

        check = self._manifest_drift_check(add_key)

        self.assertEqual(check["status"], "fail")
        self.assertIn("row 0 has unexpected mode", check["detail"]["malformed_rows"])

    def test_release_readiness_fails_on_non_string_manifest_value(self) -> None:
        def replace_kind(manifest: dict) -> None:
            manifest["files_written"][0]["kind"] = ["doc"]

        check = self._manifest_drift_check(replace_kind)

        self.assertEqual(check["status"], "fail")
        self.assertIn("row 0 has non-string kind", check["detail"]["malformed_rows"])

    def test_release_readiness_fails_on_unexpected_top_level_manifest_field(self) -> None:
        def add_field(manifest: dict) -> None:
            manifest["generated_at"] = "2026-09-13T00:00:00Z"

        check = self._manifest_drift_check(add_field)

        self.assertEqual(check["status"], "fail")
        self.assertIn("manifest has unexpected generated_at", check["detail"]["malformed_rows"])

    def test_release_readiness_fails_on_missing_top_level_manifest_field(self) -> None:
        def drop_output_dir(manifest: dict) -> None:
            del manifest["output_dir"]

        check = self._manifest_drift_check(drop_output_dir)

        self.assertEqual(check["status"], "fail")
        self.assertIn("manifest is missing output_dir", check["detail"]["malformed_rows"])

    def test_release_readiness_fails_on_non_list_manifest_fields(self) -> None:
        for field in ("files_written", "deferred_package_files"):
            with self.subTest(field=field):
                check = self._manifest_drift_check(
                    lambda manifest, field=field: manifest.__setitem__(field, "everything")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(f"{field} is not a list", check["detail"]["malformed_rows"])

    def test_release_readiness_fails_on_non_object_manifest_package_field(self) -> None:
        check = self._manifest_drift_check(
            lambda manifest: manifest.__setitem__("package", ["code-mower", "1.4.2"])
        )

        self.assertEqual(check["status"], "fail")
        self.assertIn("package is not an object", check["detail"]["malformed_rows"])

    def test_release_readiness_fails_on_malformed_deferred_manifest_rows(self) -> None:
        cases = {
            "deferred_package_files row 0 is not an object": "docs/missing.md",
            "deferred_package_files row 0 is missing reason": {
                "target": "docs/missing.md",
                "source": "docs/missing.md",
            },
            "deferred_package_files row 0 has unexpected kind": {
                "target": "docs/missing.md",
                "source": "docs/missing.md",
                "reason": "absent",
                "kind": "doc",
            },
            "deferred_package_files row 0 has non-string reason": {
                "target": "docs/missing.md",
                "source": "docs/missing.md",
                "reason": ["absent"],
            },
        }
        for problem, row in cases.items():
            with self.subTest(problem=problem):
                check = self._manifest_drift_check(
                    lambda manifest, row=row: manifest.__setitem__(
                        "deferred_package_files", [row]
                    )
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(problem, check["detail"]["malformed_rows"])

    def test_normalized_package_manifest_rejects_invalid_schemas(self) -> None:
        for manifest in (
            "not a manifest",
            {"mode": "standalone"},
            {
                "mode": "standalone",
                "package": {"version": 1},
                "output_dir": "<generated-output-dir>",
                "files_written": [],
                "deferred_package_files": [],
            },
        ):
            with self.subTest(manifest=manifest):
                with self.assertRaises(code_mower_package.PackageManifestError) as raised:
                    code_mower_package.normalized_package_manifest(manifest)
                self.assertTrue(raised.exception.problems)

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

    def test_package_command_inventory_derives_current_prerelease_spec(self) -> None:
        package_content_text = (ROOT / "src/code_mower/package_content.py").read_text(
            encoding="utf-8",
        )

        self.assertEqual(
            code_mower_package_content.current_alpha_package_spec(__version__),
            next_steps.current_alpha_package_spec(),
        )
        self.assertEqual(
            code_mower_package_content.current_alpha_package_spec("0.6.0b3"),
            "code-mower==0.6.0b3",
        )
        self.assertNotIn(next_steps.current_public_tag(), package_content_text)
        self.assertNotIn("v0.0.0", package_content_text)
        self.assertIn(
            (
                "code-mower migration package-install-rehearsal "
                f"--package-spec {next_steps.current_alpha_package_spec()} "
                "--allow-package-index --repo-path /path/to/product-repo --json"
            ),
            code_mower_package_content.cli_commands(__version__),
        )

        plan = code_mower_package.render_package_plan(
            code_mower_package.load_config(
                ROOT / "src/code_mower/templates/code-mower.example.yml",
            ),
            code_mower_package.load_provider_templates(
                ROOT / "src/code_mower/templates/providers.yml",
            ),
        )
        self.assertEqual(plan.data["package"]["version"], __version__)
        self.assertIn(
            next_steps.current_alpha_package_spec(),
            "\n".join(plan.data["cli_commands"]),
        )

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
