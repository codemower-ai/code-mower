from __future__ import annotations

import json
import copy
import hashlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
import urllib.error
from argparse import Namespace
from collections.abc import Callable
from contextlib import ExitStack, chdir, nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import yaml
from packaging import __version__ as packaging_version
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

CHECKOUT_V6_PIN = "actions/checkout@df4cb1c069e1874edd31b4311f1884172cec0e10"
CHECKOUT_V7_0_1_PIN = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"

from code_mower import __version__
from code_mower import audit_labeler_lib
from code_mower import audit_progress
from code_mower import board as code_mower_board
from code_mower import board_store as code_mower_board_store
from code_mower import bootstrap as code_mower_bootstrap
from code_mower import calibration as calibration_pkg
from code_mower import cloud as code_mower_cloud
from code_mower import code_mower_calibration
from code_mower import codex_audit_pr
from code_mower import cli as code_mower_cli
from code_mower import cloud_client
from code_mower import decisions as code_mower_decisions
from code_mower import doctor
from code_mower import doctor_checks
from code_mower import git_identity as code_mower_git_identity
from code_mower import init as code_mower_init
from code_mower import migration as code_mower_migration
from code_mower import migration_install as code_mower_migration_install
from code_mower import migration_readiness as code_mower_migration_readiness
from code_mower import next_steps
from code_mower import package as code_mower_package
from code_mower import package_content as code_mower_package_content
from code_mower import package_paths
from code_mower import release_readiness
from code_mower import secrets as code_mower_secrets
from code_mower import config as code_mower_config
from code_mower import provider_runners
from code_mower import versioning as code_mower_versioning
from code_mower.calibration import arms as calibration_arms
from code_mower.calibration import policy as calibration_policy
from code_mower.provider_registry import REFERENCE_PROVIDERS
from scripts import guard_package_workflows, privacy_scan
from tests.legacy_config_fixtures import materialize_workflows, write_dogfood_config

CLOUD_ENDPOINT = "https://cloud.example.invalid"
BOARD_GATE_PROVENANCE = {
    "available": True,
    "head_sha": "b" * 40,
    "clean": True,
    "dirty_entry_count": 0,
}


def _reported_manifest_identity(manifest_bytes: bytes) -> dict:
    """Mirror the producer-owned manifest identity for runbook gate fixtures."""

    manifest = json.loads(manifest_bytes.decode("utf-8"))
    rows = manifest.get("events")
    rows = rows if isinstance(rows, list) else []
    event_ids: list[str] = []
    event_type_counts: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        event_ids.append(str(row.get("event_id") or ""))
        event_type = str(row.get("event_type") or "")
        event_type_counts[event_type] = event_type_counts.get(event_type, 0) + 1
    return {
        "schema": "code_mower.cloudUploadIdentity.v1",
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "event_count": len(event_ids),
        "event_ids": event_ids,
        "event_type_counts": dict(sorted(event_type_counts.items())),
    }


class ReleaseHygieneTests(unittest.TestCase):
    def test_version_is_current_supervised_pilot_release(self) -> None:
        self.assertEqual(__version__, "2.3.0")

    def test_dogfood_fixture_config_and_dispatch_workflow_are_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            config_path = write_dogfood_config(tmp_root)

            self.assertTrue(config_path.is_file())
            config = code_mower_config.load_config(config_path)
            self.assertEqual(code_mower_config.validate_config(config), [])
            self.assertEqual(config["repositories"][0]["slug"], "codemower-ai/code-mower")
            self.assertEqual(config["owner_surface"]["owner_login"], "")
            self.assertEqual(config["owner_surface"]["status_issue"], "")
            self.assertEqual(config["decisions"]["authorities"], [])
            self.assertEqual(config["profiles"]["recommended"]["lanes"], ["codex", "claude_audit"])

            materialize_workflows(tmp_root, cfg=config)
            dispatch_workflow = yaml.safe_load(
                (tmp_root / ".github/workflows/dispatch-lanes.yml").read_text(encoding="utf-8")
            )
            trusted_authors = json.loads(
                dispatch_workflow["jobs"]["dispatch"]["env"]["CODE_MOWER_TRUSTED_AUTHORS_JSON"]
            )
            self.assertEqual(trusted_authors, [])
            dispatch_env = dispatch_workflow["jobs"]["dispatch"]["env"]
            self.assertEqual(
                dispatch_env["CODE_MOWER_TRUSTED_AUTHORS_JSON_OVERRIDE"],
                "${{ vars.CODE_MOWER_TRUSTED_AUTHORS_JSON || '' }}",
            )

            with chdir(tmp_root):
                report = doctor_checks.run_doctor(
                    config_path=config_path,
                    provider_templates_path=ROOT / "src/code_mower/templates/providers.yml",
                    profile="recommended",
                    repo_slug="codemower-ai/code-mower",
                    adoption=True,
                )
            source_check = next(
                check
                for check in report.checks
                if check.name == "doctor.adoption.config_source"
            )
            self.assertEqual(source_check.status, "pass")
            self.assertEqual(source_check.detail["config_source"], "repository_config")

    def test_release_workflow_verifies_downloaded_distributions_before_publish(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("  verify-distributions:\n", workflow)
        self.assertIn("    needs: build-distributions\n", workflow)
        self.assertIn(
            "        uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333\n",
            workflow,
        )
        self.assertIn("          python -m twine check dist/*\n", workflow)
        publish_job = workflow.split("  publish-pypi:\n", 1)[1]
        self.assertIn(
            "    needs: [release-identity, verify-distributions]\n", publish_job
        )

    def test_test_extra_matches_contributor_setup_docs(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        extras = pyproject["project"]["optional-dependencies"]
        self.assertIn("test", extras)
        self.assertIn("build>=1.2", extras["test"])
        self.assertIn("pytest>=8.0", extras["test"])
        self.assertIn("ruff>=0.8", extras["test"])
        self.assertIn("twine>=5.0", extras["test"])

    def test_public_package_metadata_points_to_the_oss_project(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        project = pyproject["project"]
        self.assertEqual(project["license"], "Apache-2.0")
        self.assertNotIn(
            "License :: OSI Approved :: Apache Software License",
            project["classifiers"],
        )
        self.assertFalse(
            any(value.startswith("Development Status ::") for value in project["classifiers"])
        )
        self.assertEqual(
            project["urls"],
            {
                "Homepage": "https://github.com/codemower-ai/code-mower",
                "Documentation": "https://github.com/codemower-ai/code-mower#readme",
                "Repository": "https://github.com/codemower-ai/code-mower",
                "Issues": "https://github.com/codemower-ai/code-mower/issues",
                "Changelog": (
                    "https://github.com/codemower-ai/code-mower/blob/main/CHANGELOG.md"
                ),
            },
        )

    def test_python_support_contract_is_312_plus(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        self.assertEqual(pyproject["project"]["requires-python"], ">=3.12")
        self.assertEqual(pyproject["tool"]["ruff"]["target-version"], "py312")
        self.assertEqual(code_mower_bootstrap.MIN_PYTHON, (3, 12))
        product_wrapper = (
            ROOT / "src/code_mower/templates/product-support/code_mower"
        ).read_text(encoding="utf-8")
        self.assertIn("sys.version_info >= (3, 12)", product_wrapper)
        stale_gate = "sys.version_info >= " + "(3, 11)"
        self.assertNotIn(stale_gate, product_wrapper)

    def test_ci_workflow_tests_supported_python_minors(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

        self.assertIn('tags: ["v*"]', workflow)
        self.assertIn(
            "python-version: ${{ fromJson((github.event_name == 'pull_request' && "
            "!(startsWith(github.head_ref, 'release/') || startsWith(github.head_ref, 'release-'))) "
            '&& \'["3.12"]\' || \'["3.12", "3.13", "3.14"]\') }}',
            workflow,
        )
        self.assertIn("python-version: ${{ matrix.python-version }}", workflow)
        self.assertIn("if: matrix.python-version == '3.12'", workflow)
        self.assertIn("  package:\n    name: package\n", workflow)
        jobs = yaml.safe_load(workflow)["jobs"]
        package = jobs["package"]
        self.assertCountEqual(package["needs"],
                              ["package_matrix", "board_qualification", "release_rehearsal"])
        self.assertEqual(package["if"], "always()")
        result_checks = "\n".join(step.get("run", "") for step in package["steps"])
        for dependency in package["needs"]:
            self.assertIn('test "${{ needs.' + dependency + '.result }}" = "success"', result_checks)
        self.assertNotIn("continue-on-error", package)
        self.assertTrue(all(not step.get("continue-on-error") for step in package["steps"]))
        qualification = jobs["board_qualification"]
        self.assertEqual(qualification["steps"][0]["with"]["ref"],
                         "${{ github.event.pull_request.head.sha || github.sha }}")
        self.assertNotIn("continue-on-error", qualification)
        self.assertIn("      - name: Unit tests\n        run: python scripts/run_unittest_parallel.py\n", workflow)
        self.assertIn("      - name: Compile sources\n", workflow)
        self.assertIn('          --package-spec "$GITHUB_WORKSPACE"\n', workflow)
        self.assertNotIn("--allow-package-index", workflow)
        self.assertNotIn("--upgrade-pip", workflow)

    def test_ci_docs_only_fast_path_is_fail_closed_and_preserves_doc_checks(self) -> None:
        parsed = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        triggers = parsed.get("on", parsed.get(True))
        self.assertNotIn("paths-ignore", triggers.get("pull_request") or {})
        jobs = parsed["jobs"]
        self.assertEqual(jobs["classify"]["outputs"]["docs_only"], "${{ steps.scope.outputs.docs_only }}")
        self.assertEqual(jobs["classify"]["steps"][0]["if"], "github.event_name == 'pull_request'")
        self.assertEqual(jobs["classify"]["steps"][0]["with"]["fetch-depth"], 2)
        self.assertIn('git show "$base_parent:scripts/classify_ci_scope.py"', jobs["classify"]["steps"][1]["run"])
        self.assertIn("python3 -I -", jobs["classify"]["steps"][1]["run"])
        for job_name in ("package_matrix", "release_rehearsal", "board_qualification", "graph_containment", "graph_containment_macos"):
            self.assertIn("classify", jobs[job_name]["needs"])
        for job_name in ("package_matrix", "release_rehearsal", "board_qualification"):
            self.assertEqual(jobs[job_name]["if"], "always() && !cancelled()")
        for job_name in ("graph_containment", "graph_containment_macos"):
            self.assertEqual(jobs[job_name]["if"], "always() && !cancelled() && needs.classify.outputs.docs_only != 'true'")
        for job_name in ("release_rehearsal", "board_qualification"):
            self.assertTrue(all("needs.classify.outputs.docs_only != 'true'" in str(s.get("if", "")) for s in jobs[job_name]["steps"]))
        steps_by_name = {s["name"]: s for s in jobs["package_matrix"]["steps"]}
        for kept in ("Privacy scan", "Documentation lifecycle", "Current release documentation", "Guard package workflow templates", "Release readiness"):
            self.assertNotIn("docs_only != 'true'", str(steps_by_name[kept].get("if", "")))
        doc_tests_run = steps_by_name["Documentation unit tests"]["run"]
        for expected in (
            "run_unittest_parallel.py --modules",
            "test_documentation.py",
            "test_docs_lifecycle.py",
            "test_documented_commands.py",
            "test_release_contract.py",
            "test_release_hygiene.py",
            "test_release_identity.py",
            "test_container_runtime.ContainerDocsAndPackagingTests",
            "test_devin_builder_lane.DevinLaneDocTests",
        ):
            self.assertIn(expected, doc_tests_run)
        for skipped in ("Unit tests", "Compile sources", "Fresh-clone rehearsal", "Package-install first-user rehearsal"):
            self.assertIn("needs.classify.outputs.docs_only != 'true'", str(steps_by_name[skipped].get("if", "")))

    def test_classify_ci_scope_script_is_fail_closed(self) -> None:
        spec = importlib.util.spec_from_file_location("classify_ci_scope", ROOT / "scripts/classify_ci_scope.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for ok in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md", "AGENTS.md", "LICENSE", "NOTICE", "docs/guide.md", "docs/a/b.md", "docs/docs-manifest.yml"):
            self.assertTrue(mod.is_docs_only_path(ok), ok)
        for bad in ("src/code_mower/templates/lane_prompts/base-audit.md", "integrations/devin-bot/playbook.md", ".github/PULL_REQUEST_TEMPLATE.md", "docs/script.py", "docs/../src/a.py", "docs/.hidden.md", ".md", ""):
            self.assertFalse(mod.is_docs_only_path(bad), bad)
        sha = "a" * 40
        self.assertFalse(mod.classify_raw_diff(b"")[0])
        self.assertTrue(mod.classify_raw_diff(f":100644 100644 {sha} {sha} M\0README.md\0:000000 100644 {'0'*40} {sha} A\0docs/docs-manifest.yml\0".encode())[0])
        for bad_raw in (
            f":100644 000000 {sha} {'0'*40} D\0docs/old.md\0",
            f":000000 120000 {'0'*40} {sha} A\0docs/link.md\0",
            f":100644 100755 {sha} {sha} M\0docs/guide.md\0",
            f":100644 100644 {sha} {sha} M\0README.md\0:100644 100644 {sha} {sha} M\0src/a.py\0",
        ):
            self.assertFalse(mod.classify_raw_diff(bad_raw.encode())[0], bad_raw)
        self.assertFalse(mod.classify_pull_request("push", "docs/x", sha)[0])
        self.assertFalse(mod.classify_pull_request("workflow_dispatch", "docs/x", sha)[0])
        self.assertFalse(mod.classify_pull_request("pull_request", "release/v2.2.0", sha)[0])
        self.assertFalse(mod.classify_pull_request("pull_request", "docs/x", sha, base_ref="release-2.2.0")[0])
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            def git(*args: str) -> str:
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()
            git("init", "-b", "main")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            (repo / "README.md").write_text("v1\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-m", "init")
            git("checkout", "-b", "docs/update")
            (repo / "README.md").write_text("v2\n", encoding="utf-8")
            git("commit", "-am", "docs edit")
            pr_sha = git("rev-parse", "HEAD")
            git("checkout", "main")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            git("add", "app.py")
            git("commit", "-m", "main code change")
            git("merge", "--no-ff", "docs/update", "-m", "merge pr")
            self.assertTrue(mod.classify_pull_request("pull_request", "docs/update", pr_sha, "main", repo)[0])
            self.assertFalse(mod.classify_pull_request("pull_request", "docs/update", "b" * 40, "main", repo)[0])

    def test_contributing_default_checks_are_offline_friendly(self) -> None:
        contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        contributing_flat = " ".join(contributing.split())

        self.assertIn("offline-friendly by default", contributing)
        self.assertIn("must not depend on PyPI", contributing)
        self.assertIn("live package-index propagation", contributing)
        self.assertIn("external provider network calls", contributing)
        self.assertIn("--package-spec .", contributing)
        self.assertIn("Add `--allow-package-index` only when deliberately", contributing_flat)
        self.assertIn("release/integration checks, not default unit tests", contributing_flat)

    def test_codex_smoke_docs_use_supported_flags(self) -> None:
        doc_paths = (
            ROOT / "docs/build-loop-in-30-minutes.md",
            ROOT / "docs/self-hosted-mac-runner.md",
        )

        for path in doc_paths:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("--ephemeral", text, msg=str(path))
            self.assertNotIn("--ask-for-approval", text, msg=str(path))
            self.assertIn("codex login --with-api-key", text, msg=str(path))

    def test_install_and_upgrade_docs_cover_agent_paths(self) -> None:
        install = (ROOT / "docs/install.md").read_text(encoding="utf-8")
        quickstart = (ROOT / "docs/quickstart.md").read_text(encoding="utf-8")
        try_in_10 = (ROOT / "docs/try-in-10-minutes.md").read_text(encoding="utf-8")
        troubleshooting = (ROOT / "docs/troubleshooting.md").read_text(encoding="utf-8")

        self.assertIn("Cold Install Vs Upgrade", install)
        self.assertIn("Switching Between pipx And uv", install)
        self.assertIn("uv tool install --python 3.12 --reinstall --refresh-package", install)
        self.assertIn("code-mower==2.3.0", troubleshooting)
        self.assertNotIn("code-mower==0.8.0b1", troubleshooting)
        self.assertIn("pipx uninstall code-mower", install)
        for env_name in ("PIPX_HOME", "PIPX_BIN_DIR", "PIPX_LOG_DIR"):
            self.assertIn(env_name, install)
            self.assertIn(env_name, troubleshooting)
        self.assertIn("[Install And Bootstrap](install.md)", try_in_10)
        self.assertIn("| Hosted agent, CI box, or minimal Linux VM |", install)
        self.assertIn("command -v code-mower", install)
        self.assertIn("command -v code-mower", quickstart)
        self.assertIn("codex login --with-api-key", quickstart)
        self.assertIn("codex exec --skip-git-repo-check --sandbox read-only", quickstart)
        self.assertIn("Board URL Does Not Open From Another Machine", troubleshooting)
        self.assertIn(
            "local to that laptop, runner, VM, or hosted-agent container",
            " ".join(troubleshooting.split()),
        )

    def test_ruff_static_rule_stage_is_intentional(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        lint = pyproject["tool"]["ruff"]["lint"]
        self.assertEqual(lint["select"], ["E", "F", "W", "B"])
        self.assertIn("E501", lint["ignore"])
        self.assertIn("B019", lint["ignore"])

    def _dispatch_sha_gate_check(self, mutate: Callable[[str], str]) -> dict:
        workflow_path = ROOT / ".github" / "workflows" / "release.yml"
        original = release_readiness._read_text_if_exists

        def read(path: Path) -> str:
            text = original(path)
            return mutate(text) if path == workflow_path else text

        with mock.patch.object(release_readiness, "_read_text_if_exists", read):
            payload = release_readiness.render_release_readiness(ROOT)
        checks = {check["id"]: check for check in payload["checks"]}
        return checks["release-dispatch-sha-gate"]

    def test_release_workflow_binds_every_dispatch_to_the_expected_commit(
        self,
    ) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        parsed = yaml.safe_load(workflow)
        triggers = parsed.get("on", parsed.get(True))
        inputs = triggers["workflow_dispatch"]["inputs"]
        jobs = parsed["jobs"]

        self.assertTrue(inputs["expected_sha"]["required"])
        self.assertEqual(inputs["expected_sha"]["type"], "string")
        self.assertTrue(inputs["candidate_run_id"]["required"])
        self.assertEqual(inputs["candidate_run_id"]["type"], "string")
        self.assertEqual(next(iter(jobs)), "release-identity")
        self.assertEqual(jobs["build-distributions"]["needs"], "release-identity")
        for job_name in ("publish-testpypi", "publish-pypi"):
            self.assertIn("release-identity", jobs[job_name]["needs"])
        self.assertEqual(self._dispatch_sha_gate_check(lambda text: text)["status"], "pass")

    def test_release_readiness_fails_when_the_dispatch_sha_gate_regresses(self) -> None:
        for old, new in (
            ("        required: true\n        type: string\n", "        type: string\n"),
            ("  release-identity:\n", "  release-identity-disabled:\n"),
            ("    needs: release-identity\n", "    needs: verify-distributions\n"),
            ("[release-identity, verify-distributions]", "[verify-distributions]"),
            ("grep -Eq '^[0-9a-f]{40}$'", "true"),
            ('test "$RESOLVED_SHA" = "$EXPECTED_SHA"', "true"),
            ('[[ "$ACTUAL_REF" == refs/tags/v* ]] || exit 1', "true"),
        ):
            with self.subTest(old=old):
                check = self._dispatch_sha_gate_check(
                    lambda text, old=old, new=new: text.replace(old, new)
                )

                self.assertEqual(check["status"], "fail")

    def test_release_identity_guard_requires_a_full_expected_sha_and_tag_ref(self) -> None:
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        )
        step = workflow["jobs"]["release-identity"]["steps"][0]
        release_sha = "a" * 40
        cases = (
            ("", "refs/tags/v1.4.2"),
            ("not-a-sha", "refs/tags/v1.4.2"),
            (release_sha, "refs/heads/main"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "identity.sh"
            script.write_text(step["run"], encoding="utf-8")
            for expected, ref in cases:
                with self.subTest(expected=expected, ref=ref):
                    result = subprocess.run(
                        ["bash", str(script)],
                        capture_output=True,
                        text=True,
                        env={
                            **os.environ,
                            "EXPECTED_SHA": expected,
                            "ACTUAL_REF": ref,
                        },
                    )

                    self.assertNotEqual(result.returncode, 0)
            ok = subprocess.run(
                ["bash", str(script)],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "EXPECTED_SHA": release_sha,
                    "ACTUAL_REF": "refs/tags/v1.4.2",
                },
            )

            self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_release_workflow_has_separate_testpypi_publish_gate(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("      publish_testpypi:\n", workflow)
        self.assertIn("  publish-testpypi:\n", workflow)
        testpypi_job = workflow.split("  publish-testpypi:\n", 1)[1].split(
            "  publish-pypi:\n",
            1,
        )[0]
        self.assertIn(
            "    needs: [release-identity, verify-distributions]\n", testpypi_job
        )
        self.assertIn("inputs.publish_testpypi", testpypi_job)
        self.assertIn("inputs.publish_testpypi == true", testpypi_job)
        self.assertIn("github.event_name == 'workflow_dispatch'", testpypi_job)
        self.assertIn("github.event_name == 'release'", testpypi_job)
        self.assertIn("CODE_MOWER_TESTPYPI_PUBLISH", testpypi_job)
        self.assertIn("    environment: testpypi\n", testpypi_job)
        self.assertIn("repository-url: https://test.pypi.org/legacy/", testpypi_job)
        self.assertIn(
            "uses: pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086",
            testpypi_job,
        )
        production_job = workflow.split("  publish-pypi:\n", 1)[1]
        self.assertIn("inputs.publish_pypi", production_job)
        self.assertIn("inputs.publish_pypi == true", production_job)
        self.assertIn("github.event_name == 'workflow_dispatch'", production_job)
        self.assertIn("github.event_name == 'release'", production_job)
        self.assertIn("CODE_MOWER_PYPI_PUBLISH", production_job)
        self.assertIn("    environment: pypi\n", production_job)
        self.assertNotIn("test.pypi.org", production_job)

    def test_release_workflow_variables_only_apply_to_release_events(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        testpypi_job = workflow.split("  publish-testpypi:\n", 1)[1].split(
            "  publish-pypi:\n",
            1,
        )[0]
        production_job = workflow.split("  publish-pypi:\n", 1)[1]

        self.assertIn(
            "(github.event_name == 'release' && vars.CODE_MOWER_TESTPYPI_PUBLISH == 'true')",
            testpypi_job,
        )
        self.assertIn(
            "(github.event_name == 'release' && vars.CODE_MOWER_PYPI_PUBLISH == 'true')",
            production_job,
        )
        self.assertNotIn(
            "(github.event_name == 'workflow_dispatch' && vars.CODE_MOWER_TESTPYPI_PUBLISH",
            testpypi_job,
        )
        self.assertNotIn(
            "(github.event_name == 'workflow_dispatch' && vars.CODE_MOWER_PYPI_PUBLISH",
            production_job,
        )

    def test_ci_workflow_runs_release_readiness_gate(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

        self.assertIn("      - name: Release readiness\n", workflow)
        self.assertIn(
            "        run: python -m code_mower.migration release-readiness --json\n",
            workflow,
        )
        self.assertIn("      - name: Package-install first-user rehearsal\n", workflow)
        self.assertIn(
            "          python -m code_mower.migration package-install-rehearsal\n",
            workflow,
        )
        self.assertIn('          --package-spec "$GITHUB_WORKSPACE"\n', workflow)
        self.assertIn(
            '          --work-dir "$RUNNER_TEMP/code-mower-package-install"\n',
            workflow,
        )
        self.assertIn('          --python "$(command -v python)"\n', workflow)
        self.assertNotIn("--allow-package-index", workflow)
        self.assertNotIn("--upgrade-pip", workflow)
        self.assertIn("          --json\n", workflow)

    def test_pypi_runbook_documents_latest_release_metadata(self) -> None:
        runbook = (ROOT / "docs/pypi-release.md").read_text(encoding="utf-8")
        rendered_text = re.sub(r"\s+", " ", runbook)

        self.assertIn("`DEC-427-LATEST` records the 2026-08-23 owner decision", runbook)
        self.assertIn(
            "https://github.com/codemower-ai/code-mower/pull/427#issuecomment-5388373205",
            runbook,
        )
        self.assertIn(
            "beta.52 through v0.9.4 were published as **regular releases** "
            "(prerelease flag off)",
            rendered_text,
        )
        self.assertIn("GitHub's `/releases/latest` endpoint resolved", rendered_text)
        self.assertIn(
            "prerelease-flagged release cannot be returned by that endpoint",
            rendered_text,
        )
        self.assertIn("For v1.0.0 and newer stable releases", rendered_text)
        self.assertIn("preserving the supervised-pilot caveat", rendered_text)
        self.assertNotIn("Do not manually mark beta releases", runbook)
        self.assertNotIn("newest beta release should be marked", runbook)
        self.assertNotIn("`/releases/latest` endpoint to return `404`", runbook)

    def test_ci_workflow_actionlints_generated_workflows(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

        self.assertIn("      - name: Install actionlint\n", workflow)
        self.assertIn(
            "go install github.com/rhysd/actionlint/cmd/actionlint@v1.7.12\n",
            workflow,
        )
        self.assertIn("      - name: Actionlint generated workflows\n", workflow)
        self.assertIn(
            "run: python scripts/actionlint_generated_workflows.py --code-mower-bin code-mower\n",
            workflow,
        )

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
                "clear-stale",
                "checks",
                "cloud",
                "companion",
                "config",
                "context",
                "context-graph",
                "context-packs",
                "controller",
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
                "plan",
                "policy",
                "preflight",
                "project-context",
                "prompts",
                "productivity",
                "providers",
                "release",
                "replay",
                "reviewer-metrics",
                "runners",
                "saas-reviewer-labeler",
                "self-update",
                "session",
                "slack",
                "smoke",
                "stats",
                "telemetry",
                "trailer-comment-labeler",
                "tracker",
                "upgrade",
                "work-order",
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
                "init", "doctor", "policy", "preflight", "upgrade", "gate",
                "replay", "runners", "board", "mcp", "smoke",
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
        self.assertIn("code-mower replay --last 5", help_text)
        self.assertIn("code-mower init --apply", help_text)
        self.assertIn("code-mower doctor --adoption --repo OWNER/REPO", help_text)
        self.assertIn("code-mower policy show", help_text)
        self.assertIn("code-mower preflight --builder BUILDER", help_text)
        self.assertIn("code-mower gate explain --pr NUMBER --repo OWNER/REPO", help_text)
        self.assertIn("code-mower smoke", help_text)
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
        package_targets = {target for _, target, _ in code_mower_package.PACKAGE_FILES}
        self.assertIn("src/code_mower/calibration/arms.py", package_targets)
        self.assertIn("src/code_mower/calibration/planning.py", package_targets)
        self.assertIn("src/code_mower/calibration/results.py", package_targets)
        self.assertIn("src/code_mower/calibration/run_results.py", package_targets)
        self.assertIn("src/code_mower/calibration/overlap.py", package_targets)
        self.assertIn("src/code_mower/calibration/effect_report.py", package_targets)
        self.assertIn("src/code_mower/calibration/run_status.py", package_targets)
        self.assertIn("src/code_mower/calibration/truth.py", package_targets)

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
        self.assertIn("pipx install code-mower==2.3.0", completed.stderr)
        self.assertIn("scripts/dev-python -m venv .venv", completed.stderr)
        self.assertIn(".venv/bin/code-mower", completed.stderr)
        self.assertNotIn("PYTHONPATH=src", completed.stderr)

    def test_public_source_checkout_guidance_uses_dev_wrapper_not_pythonpath(self) -> None:
        public_docs = [
            ROOT / "docs/install.md",
            ROOT / "docs/quickstart.md",
            ROOT / "docs/architecture.md",
            ROOT / "docs/public-release-checklist.md",
        ]

        for path in public_docs:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                text = path.read_text(encoding="utf-8")
                self.assertIn("scripts/dev-python", text)
                self.assertNotIn("PYTHONPATH=src", text)

    def test_provider_registry_uses_package_relative_profile_import(self) -> None:
        text = (ROOT / "src/code_mower/provider_registry.py").read_text(
            encoding="utf-8",
        )

        self.assertIn("from . import local_llm_profiles", text)
        self.assertNotIn("from tools import local_llm_profiles", text)
        self.assertNotIn("direct repo execution fallback", text)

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
            "workflows/code-mower-gate.yml.j2",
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
            self.assertGreaterEqual(projected, 32)

    def test_clear_stale_workflow_template_matches_package_generator(self) -> None:
        template = (
            ROOT / "src/code_mower/templates/workflows/review-clear-stale.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertEqual(
            template,
            code_mower_package_content._workflow_template_text(
                "templates/workflows/review-clear-stale.yml.j2"
            ),
        )
        self.assertIn(
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            template,
        )
        self.assertNotIn("actions/checkout@v4", template)
        self.assertIn(
            "{% raw %}${{ github.event.inputs.lane || 'devin' }}{% endraw %}",
            template,
        )
        self.assertIn("code-mower-clear-stale-", template)
        self.assertIn("cancel-in-progress: true", template)
        self.assertIn("No PR/head SHA available for stale-label cleanup", template)
        self.assertIn("{% raw %}${{ secrets.GITHUB_TOKEN }}{% endraw %}", template)
        self.assertIn("pull-requests: write", template)

    def test_reviewer_workflow_templates_are_real_and_packaged(self) -> None:
        workflow_templates = (
            "audit-label-cleanup.yml.j2",
            "code-mower-agent-pr-labeler.yml.j2",
            "code-mower-fix-round-dispatch.yml.j2",
            "code-mower-gate-health.yml.j2",
            "code-mower-gate.yml.j2",
            "dispatch-lanes.yml.j2",
            "hosted-bridge.yml.j2",
            "lane-mac-runner.yml.j2",
            "self-hosted-local-audit.yml.j2",
            "saas-reviewer-labeler.yml.j2",
            "trailer-comment-labeler.yml.j2",
        )
        for filename in workflow_templates:
            with self.subTest(workflow=filename):
                template = (
                    ROOT / "src/code_mower/templates/workflows" / filename
                ).read_text(encoding="utf-8")
                self.assertEqual(
                    template,
                    code_mower_package_content._workflow_template_text(
                        f"templates/workflows/{filename}"
                    ),
                )
                self.assertEqual(
                    template,
                    code_mower_package_content._workflow_template_text(
                        f"src/code_mower/templates/workflows/{filename}"
                    ),
                )
                self.assertNotIn("Replace placeholders", template)
                self.assertNotIn("Install this generated template", template)

    def test_generated_workflows_use_checkout_v7_pin(self) -> None:
        workflow_paths = [
            *sorted((ROOT / ".github/workflows").glob("*.yml")),
            *sorted((ROOT / "src/code_mower/templates/workflows").glob("*.yml.j2")),
            ROOT / "src/code_mower/package_content.py",
            ROOT / "src/code_mower/package_static.py",
        ]
        self.assertGreater(len(workflow_paths), 0)
        checkout_users = []
        for path in workflow_paths:
            text = path.read_text(encoding="utf-8")
            if "actions/checkout@" not in text:
                continue
            checkout_users.append(path.relative_to(ROOT).as_posix())
            self.assertNotIn(CHECKOUT_V6_PIN, text)
            self.assertIn(CHECKOUT_V7_0_1_PIN, text)
        self.assertGreater(len(checkout_users), 0)

    def test_generated_templates_do_not_inline_github_markdown_bodies(self) -> None:
        templates = [
            *sorted((ROOT / "src/code_mower/templates/workflows").glob("*.yml.j2")),
            *sorted((ROOT / "src/code_mower/templates/lanes").glob("*.sh")),
        ]
        self.assertGreater(len(templates), 0)
        for path in templates:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("--body ", text)

        trailer = (
            ROOT / "src/code_mower/templates/workflows/trailer-comment-labeler.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("tools/code_mower trailer-comment-labeler", trailer)
        self.assertIn("__TRAILER_LANE__", trailer)
        self.assertIn("__BOT_AUTHORS__", trailer)
        self.assertIn("CODE_MOWER_GITHUB_ACTIONS_WORKFLOWS", trailer)
        self.assertIn("actions: write", trailer)
        self.assertIn("pull-requests: write", trailer)
        self.assertIn("types: [created, edited, deleted]", trailer)
        self.assertIn("gh workflow run code-mower-gate.yml", trailer)
        self.assertIn('gh api "repos/${GITHUB_REPOSITORY}/pulls/${PR_NUMBER}"', trailer)
        self.assertIn("vars.__AUTHORS_ENV__", trailer)
        self.assertIn(
            "contains(github.event.comment.body, '__TRAILER_PREFIX__')",
            trailer,
        )
        self.assertNotIn("workflow_dispatch:", trailer)
        self.assertNotIn("github.event.inputs.lane", trailer)
        gate_template = (
            ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("actions: read", gate_template)
        self.assertIn("contents: read", gate_template)
        self.assertIn("issues: write", gate_template)
        self.assertIn("Check out Code Mower support files", gate_template)
        self.assertIn("CODE_MOWER_AUDIT_RUN", gate_template)
        self.assertIn("comment_id", gate_template)
        self.assertIn("body_sha256", gate_template)
        self.assertIn("github_actions_comment_attested", gate_template)
        self.assertIn("github_actions_workflows", gate_template)
        self.assertIn("Clear stale Code Mower gate override", gate_template)
        self.assertIn("audit in flight", gate_template)
        self.assertIn("workflow_run:", gate_template)
        self.assertIn('workflows: ["Code Mower Local CLI Audits"]', gate_template)
        self.assertIn("github.event.workflow_run.pull_requests[0].number", gate_template)
        self.assertIn("WORKFLOW_RUN_HEAD_SHA", gate_template)
        self.assertIn("commits/${WORKFLOW_RUN_HEAD_SHA}/pulls?per_page=100", gate_template)
        self.assertIn("WORKFLOW_RUN_HEAD_BRANCH", gate_template)
        self.assertIn('--method GET', gate_template)
        self.assertIn('gh api "repos/${GITHUB_REPOSITORY}/pulls/${PR_NUMBER}"', gate_template)
        self.assertIn("export HEAD_SHA", gate_template)
        self.assertNotIn("HEAD_SHA: ${{ github.event.pull_request.head.sha || github.event.inputs.head_sha || github.event.workflow_run.head_sha }}", gate_template)
        self.assertIn("CODE_MOWER_HISTORY_REWRITE_WARNING", gate_template)
        self.assertIn(
            "actions/runs?event=pull_request_target&status={status}&per_page=100",
            gate_template,
        )
        hosted = (
            ROOT / "src/code_mower/templates/workflows/hosted-bridge.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("gh issue edit", hosted)
        self.assertIn("pull-requests: write", hosted)
        saas = (
            ROOT / "src/code_mower/templates/workflows/saas-reviewer-labeler.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("tools/code_mower saas-reviewer-labeler", saas)
        self.assertIn("__BOT_AUTHORS__", saas)
        self.assertIn("pull-requests: write", saas)
        self.assertNotIn("workflow_dispatch:", saas)
        self.assertNotIn("github.event.inputs.adapter", saas)
        cleanup = (
            ROOT / "src/code_mower/templates/workflows/audit-label-cleanup.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("pull-requests: write", cleanup)
        local_audit = (
            ROOT / "src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("pull-requests: write", local_audit)
        self.assertIn("vars.__LOCAL_AUDIT_RUNNER_ENABLED_VAR__ == 'true'", local_audit)
        self.assertIn("Verify local runner environment", local_audit)
        self.assertIn("for name in USER LOGNAME SHELL LANG", local_audit)
        self.assertIn("CODE_MOWER_REVIEWER_SPEND_PATH", local_audit)
        self.assertNotIn("CODE_MOWER_REVIEWER_SPEND_PATH", local_audit.split("    steps:", 1)[0])
        self.assertIn("Reset pull request checkout path", local_audit)
        self.assertIn("${{ github.workflow }}-${{ needs.prepare.outputs.pr_number }}", local_audit)
        self.assertIn("${{ matrix.lane.lane }}", local_audit)
        self.assertIn("cancel-in-progress: false", local_audit)
        self.assertIn("id: run_audit", local_audit)
        self.assertIn("audited=false", local_audit)
        self.assertIn("audited=true", local_audit)
        self.assertIn("steps.run_audit.outputs.audited == 'true'", local_audit)
        self.assertIn("Upload Code Mower audit metadata", local_audit)
        self.assertIn("secrets.CODE_MOWER_CLOUD_TOKEN", local_audit)
        self.assertIn("cloud reviewer-runs", local_audit)
        self.assertIn("cloud dogfood", local_audit)
        self.assertIn("--event \"work_order=${event_file}\"", local_audit)
        self.assertIn('${event_args[@]+"${event_args[@]}"}', local_audit)
        self.assertNotIn('"${event_args[@]}" || upload_failed=1', local_audit)
        gate_health = (
            ROOT / "src/code_mower/templates/workflows/code-mower-gate-health.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("CODE_MOWER_GATE_HEALTH_LANES_JSON", gate_health)
        self.assertIn("tools/code_mower gate-health", gate_health)
        self.assertIn("--status-issue", gate_health)
        self.assertIn("--runner-label", gate_health)
        self.assertIn("--liveness-minutes", gate_health)
        self.assertIn("CODE_MOWER_GATE_HEALTH_RUNNER_TOKEN", gate_health)

    def test_dispatch_token_workflow_templates_use_pull_request_target_and_sandbox_pr_head(
        self,
    ) -> None:
        template_configs = (
            (
                "code-mower-agent-pr-labeler.yml.j2",
                ["opened", "reopened", "synchronize"],
                "label",
            ),
            (
                "code-mower-fix-round-dispatch.yml.j2",
                ["labeled"],
                "dispatch",
            ),
        )
        for rel_dir in ("src/code_mower/templates/workflows",):
            for filename, expected_types, job_name in template_configs:
                with self.subTest(directory=rel_dir, workflow=filename):
                    path = ROOT / rel_dir / filename
                    text = path.read_text(encoding="utf-8")
                    self.assertIn("pull_request_target:", text)
                    self.assertNotIn("pull_request:\n", text)
                    for expected_type in expected_types:
                        self.assertIn(expected_type, text)
                    self.assertIn(f"  {job_name}:", text)
                    self.assertIn(
                        "github.event.pull_request.head.repo.full_name == github.repository",
                        text,
                    )
                    self.assertIn("pull-requests: write", text)
                    self.assertIn("issues: write", text)
                    self.assertNotIn("actions/checkout", text)
                    self.assertNotIn("ref: ${{ github.event.pull_request.head.sha }}", text)
                    self.assertIn("secrets.__DISPATCH_TOKEN_ENV__", text)

    def test_local_audit_label_expression_uses_exact_label_membership(self) -> None:
        entries = ({"needs_label": "needs-codex-audit"},)

        expression = code_mower_init._local_audit_label_expression(
            entries,
            "pull_request",
        )

        self.assertIn(
            "contains(github.event.pull_request.labels.*.name, 'needs-codex-audit')",
            expression,
        )
        self.assertNotIn("join(", expression)

    def test_materialized_local_audit_workflows_and_wrappers_wire_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = materialize_workflows(Path(tmp))
            workflow = (tmp_root / ".github/workflows/local-cli-audit.yml").read_text(
                encoding="utf-8"
            )
            gate = (tmp_root / ".github/workflows/code-mower-gate.yml").read_text(
                encoding="utf-8"
            )

            self.assertIn("name: Code Mower Local CLI Audits", workflow)
            self.assertIn("vars.CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED == 'true'", workflow)
            self.assertIn("runs-on: [self-hosted, macOS, code-mower-audit]", workflow)
            self.assertIn(
                'export PYTHONPATH="${SUPPORT_PATH}/src${PYTHONPATH:+:${PYTHONPATH}}"',
                workflow,
            )
            self.assertIn("tools/run_codex_audit_pr.sh", workflow)
            self.assertIn("tools/run_claude_audit_pr.sh", workflow)
            self.assertIn(
                '"${SUPPORT_PATH}/tools/code_mower" cloud reviewer-runs',
                workflow,
            )
            self.assertIn(
                '"${SUPPORT_PATH}/tools/code_mower" cloud dogfood',
                workflow,
            )

            wrappers = {
                "tools/run_codex_audit_pr.sh": "codex-audit",
                "tools/run_claude_audit_pr.sh": "claude-audit",
            }
            for relative_path, command in wrappers.items():
                wrapper = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn("scripts/dev-python", wrapper)
                self.assertIn(f"code_mower.cli {command}", wrapper)
                self.assertIn(
                    'export PYTHONPATH="${repo_root}/src${PYTHONPATH:+:${PYTHONPATH}}"',
                    wrapper,
                )
                self.assertNotIn('${script_dir}/code_mower', wrapper)

            self.assertIn(
                "CODE_MOWER_OWNER_LOGIN_OVERRIDE: ${{ vars.CODE_MOWER_OWNER_LOGIN || '' }}",
                gate,
            )
            self.assertIn('CODE_MOWER_DECISION_AUTHORITIES: ""', gate)
            self.assertIn(
                "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE: "
                "${{ vars.CODE_MOWER_DECISION_AUTHORITIES || '' }}",
                gate,
            )
            self.assertIn(
                "CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN || secrets.DISPATCH_TOKEN || '' }}",
                gate,
            )
            self.assertIn('GH_TOKEN="${automerge_token}" gh pr merge', gate)
            self.assertNotIn("enablePullRequestAutoMerge", gate)

            workflow_commands = {
                ".github/workflows/claude-audit-labeler.yml": "trailer-comment-labeler",
                ".github/workflows/codex-audit-labeler.yml": "trailer-comment-labeler",
                ".github/workflows/claude-clear-stale.yml": "clear-stale",
                ".github/workflows/codex-clear-stale.yml": "clear-stale",
            }
            for relative_path, command in workflow_commands.items():
                installed = (tmp_root / relative_path).read_text(encoding="utf-8")
                self.assertIn(f"tools/code_mower {command}", installed)

    def test_package_workflow_guard_rejects_runner_context_in_job_env(self) -> None:
        bad_workflow = """
name: bad
jobs:
  audit:
    runs-on: ubuntu-latest
    env:
      BAD: ${{ runner.temp }}/spend.json
    steps:
      - name: ok
        env:
          OK: ${{ runner.temp }}/step.json
        run: true
"""

        errors = guard_package_workflows._job_env_runner_context_errors(
            "bad.yml",
            bad_workflow,
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("runner context is not valid in job-level env", errors[0])

    def test_gate_health_template_invokes_packaged_command(self) -> None:
        template = (
            ROOT / "src/code_mower/templates/workflows/code-mower-gate-health.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("tools/code_mower gate-health", template)
        self.assertIn("--repo \"{% raw %}${{ github.repository }}{% endraw %}\"", template)
        self.assertIn("--status-issue \"${STATUS_ISSUE}\"", template)
        self.assertIn("--runner-label \"${CODE_MOWER_LOCAL_AUDIT_RUNNER_LABEL}\"", template)
        self.assertIn(
            "--liveness-minutes \"${CODE_MOWER_GATE_HEALTH_LIVENESS_MINUTES}\"",
            template,
        )
        self.assertNotIn("python3 - <<'PY'", template)

    def test_provider_catalog_wires_merge_authority_stale_hygiene(self) -> None:
        for relative_path in ("src/code_mower/templates/providers.yml",):
            catalog = code_mower_config.load_config(ROOT / relative_path)
            providers = catalog["provider_templates"]
            self.assertEqual(
                providers["codex"]["review_hygiene"]["workflow"],
                ".github/workflows/codex-clear-stale.yml",
            )
            self.assertEqual(
                providers["claude_audit"]["review_hygiene"]["workflow"],
                ".github/workflows/claude-clear-stale.yml",
            )
            self.assertEqual(providers["acp_bridge"]["review_hygiene"], {})
            self.assertEqual(providers["aider"]["review_hygiene"], {})

    def _run_gate_template_decision(
        self,
        *,
        lanes: list[dict[str, str]],
        labels: set[str],
        comments: list[dict[str, object]] | None = None,
        events: list[dict[str, object]] | None = None,
        event_pages: list[list[dict[str, object]]] | None = None,
        head_sha: str = "a" * 40,
        pr_head_sha: str | None = None,
        pr_number: int = 7,
        actions_runs: dict[str, dict[str, object]] | None = None,
        audit_runs: list[dict[str, object]] | None = None,
        commit_pull_requests: dict[str, list[dict[str, object]]] | None = None,
        author_exclusion: dict[str, object] | None = None,
        owner_login: str = "owner",
        env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        template = (
            ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2"
        ).read_text(encoding="utf-8")
        script = template.split(
            'python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n',
            1,
        )[1].split("\n          PY", 1)[0]
        script = textwrap.dedent(script)

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump([{"name": label} for label in sorted(labels)], handle)
            labels_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump([comments or []], handle)
            comments_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump(event_pages if event_pages is not None else [events or []], handle)
            events_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            if __package__:
                from .lineage_consumer_fixtures import complete_pr
            else:
                from lineage_consumer_fixtures import complete_pr
            json.dump(complete_pr(number=pr_number, head=pr_head_sha or head_sha, labels=labels), handle)
            pr_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump(audit_runs or [], handle)
            audit_runs_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump([], handle)
            commits_path = handle.name

        stdout = StringIO()
        action_patch = nullcontext()
        if actions_runs is not None:
            def fake_github_request(
                method: str,
                path: str,
                *,
                tokens: object,
                body: object = None,
                allow_missing: bool = False,
            ) -> object:
                del body, allow_missing, tokens
                if method != "GET":
                    raise AssertionError(f"unexpected GitHub method: {method}")
                run_prefix = "/repos/owner/repo/actions/runs/"
                if path.startswith(run_prefix):
                    run_id = path.removeprefix(run_prefix)
                    return actions_runs.get(run_id) or {}
                commit_prefix = "/repos/owner/repo/commits/"
                if path.startswith(commit_prefix) and path.endswith("/pulls?per_page=100"):
                    head = path.removeprefix(commit_prefix).removesuffix("/pulls?per_page=100")
                    return (commit_pull_requests or {}).get(head) or []
                raise AssertionError(f"unexpected gh api endpoint: {path}")

            action_patch = ExitStack()
            action_patch.enter_context(
                mock.patch.object(
                    audit_labeler_lib,
                    "github_request_with_fallback",
                    fake_github_request,
                )
            )
            try:
                from tools import audit_labeler_lib as tools_audit_labeler_lib
            except ImportError:
                tools_audit_labeler_lib = None
            if tools_audit_labeler_lib is not None:
                action_patch.enter_context(
                    mock.patch.object(
                        tools_audit_labeler_lib,
                        "github_request_with_fallback",
                        fake_github_request,
                    )
                )
        try:
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "CODE_MOWER_GATE_LANES_JSON": json.dumps(lanes),
                        "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps(
                            {key: value for key, value in (author_exclusion or {"enabled": False}).items() if key != "trailers"}
                        ),
                        "CODE_MOWER_OWNER_LABEL": "needs-owner",
                        "CODE_MOWER_OWNER_SITTING_LABEL": "owner-sitting",
                        "CODE_MOWER_OWNER_LOGIN": owner_login,
                        "CODE_MOWER_GATE_OVERRIDE_LABEL": "gate:override",
                        "CODE_MOWER_DECISION_AUTHORITIES": owner_login,
                        "GITHUB_REPOSITORY": "owner/repo",
                        "GH_TOKEN": "test-token",
                        "HEAD_SHA": head_sha,
                        "PR_NUMBER": str(pr_number),
                        "COMMITS_FILE": commits_path,
                        **(env or {}),
                    },
                ),
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "gate-decision",
                        labels_path,
                        comments_path,
                        events_path,
                        pr_path,
                        audit_runs_path,
                    ],
                ),
                action_patch,
                redirect_stdout(stdout),
            ):
                try:
                    exec(compile(script, "code-mower-gate.yml.j2", "exec"), {})
                except SystemExit as exc:
                    if exc.code not in (0, None):
                        raise
        finally:
            Path(labels_path).unlink(missing_ok=True)
            Path(comments_path).unlink(missing_ok=True)
            Path(events_path).unlink(missing_ok=True)
            Path(pr_path).unlink(missing_ok=True)
            Path(audit_runs_path).unlink(missing_ok=True)
            Path(commits_path).unlink(missing_ok=True)

        result: dict[str, str] = {}
        for line in stdout.getvalue().splitlines():
            key, value = line.split("=", 1)
            result[key] = shlex.split(value)[0]
        return result

    def _bound_actions_body(self, body: str, *, comment_id: int = 1234) -> str:
        return provider_runners.bind_actions_run_comment_id(body, comment_id)

    def test_gate_decision_rejects_builder_exclusion_with_no_independent_lane(
        self,
    ) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "codex",
                    "display_name": "Codex",
                    "done": "codex-audit-done",
                    "blocked": "codex-audit-blocked",
                    "author_lane": "codex",
                    "builder_label": "builder:codex",
                    "bot_authors": "codex-audit-bot,codex-audit-bot[bot]",
                }
            ],
            labels={"builder:codex"},
            author_exclusion={
                "enabled": True,
                "labels": {"builder:codex": "codex"},
                "authors": {},
            },
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(
            result["gate_description"],
            "no independent Code Mower audit lane remains",
        )

    def test_gate_decision_allows_author_exclusion_with_peer_pass(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "codex",
                    "display_name": "Codex",
                    "done": "codex-audit-done",
                    "blocked": "codex-audit-blocked",
                    "author_lane": "codex",
                    "builder_label": "builder:codex",
                    "bot_authors": "codex-audit-bot,codex-audit-bot[bot]",
                },
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "author_lane": "claude",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                },
            ],
            labels={"builder:codex", "claude-audit-done"},
            author_exclusion={
                "enabled": True,
                "labels": {"builder:codex": "codex"},
                "authors": {},
            },
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_reads_required_policy_from_current_trusted_checkout(self) -> None:
        # Execute the shipped workflow decision with unchanged old review/head
        # while only trusted configuration changes, without regenerating it.
        lane = {"id": "claude", "display_name": "Claude", "done": "claude-audit-done",
                "blocked": "claude-audit-blocked", "bot_authors": "claude-audit-bot"}
        comments = [{"body": "Head SHA: `" + ("a" * 40) + "`\n"
                     "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                     "user": {"login": "claude-audit-bot"}}]
        previous_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "code-mower.yml"
            try:
                os.chdir(tmp)
                for required, expected in ((False, "success"), (True, "pending")):
                    config.write_text(f"context:\n  required: {str(required).lower()}\n")
                    result = self._run_gate_template_decision(
                        lanes=[lane], labels={"claude-audit-done"}, comments=comments,
                        env={"CODE_MOWER_CONTEXT_REQUIRED": "false"})
                    self.assertEqual(result["gate_state"], expected)
            finally:
                os.chdir(previous_cwd)

    def test_gate_decision_accepts_configured_lane_author_env(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                    "authors_env": "CLAUDE_AUDIT_BOT_AUTHORS",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "example-maintainer"},
                }
            ],
            env={"CLAUDE_AUDIT_BOT_AUTHORS": "example-maintainer,github-actions[bot]"},
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_requires_current_head_done_trailer(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + ("b" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(result["gate_description"], "waiting for audit: Claude")

    def test_gate_decision_pending_on_owner_sitting_label(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"owner-sitting", "claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(result["gate_description"], "owner-sitting: waiting on owner")

    def test_gate_decision_later_blocked_beats_earlier_done_label(self) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + head_sha + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                },
                {
                    "body": "Head SHA: `" + head_sha + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->",
                    "user": {"login": "claude-audit-bot"},
                },
            ],
            head_sha=head_sha,
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(result["gate_description"], "blocked audit: Claude")

    def test_gate_decision_treats_decision_covered_blocked_verdict_as_done(self) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "codex",
                    "display_name": "Codex",
                    "done": "codex-audit-done",
                    "blocked": "codex-audit-blocked",
                    "decision_coverage": True,
                    "builder_label": "builder:codex",
                    "bot_authors": "codex-audit-bot,codex-audit-bot[bot]",
                }
            ],
            labels={"codex-audit-done"},
            comments=[
                {
                    "id": 1,
                    "author_association": "MEMBER",
                    "body": (
                        '<!-- CODE_MOWER_DECISION: id=ADR-007 scope=finding '
                        'finding_id="codex:4c3d9d885482c8e63cca" by=owner ref=ADR-007 -->'
                    ),
                    "user": {"login": "owner"},
                },
                {
                    "id": 2,
                    "created_at": "2026-08-18T02:52:00Z",
                    "body": (
                        "Head SHA: `" + head_sha + "`\n"
                        "Findings:\n\n"
                        + code_mower_decisions.render_audit_findings_marker(
                            lane="codex",
                            findings=[
                                {
                                    "severity": "P2",
                                    "title": "HOST_DISPLAY_NAME class-B finding repeats",
                                    "file": "src/app.py",
                                    "line": 1,
                                }
                            ],
                            complete=True,
                        )
                        + "\n\n"
                        "- [P2] HOST_DISPLAY_NAME class-B finding repeats -- `src/app.py:1`\n"
                        "  ADR-007 already accepted this topic.\n\n"
                        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
                    ),
                    "user": {"login": "codex-audit-bot"},
                },
            ],
            head_sha=head_sha,
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_does_not_promote_free_text_findings(self) -> None:
        head_sha = "a" * 40
        title = "HOST_DISPLAY_NAME class-B finding repeats"
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "codex",
                    "display_name": "Codex",
                    "done": "codex-audit-done",
                    "blocked": "codex-audit-blocked",
                    "decision_coverage": True,
                    "builder_label": "builder:codex",
                    "bot_authors": "codex-audit-bot,codex-audit-bot[bot]",
                }
            ],
            labels={"codex-audit-done"},
            comments=[
                {
                    "id": 1,
                    "body": code_mower_decisions.render_decision_marker(
                        code_mower_decisions.DecisionRecord(
                            id="ADR-007",
                            scope="finding",
                            resolves="",
                            by="owner",
                            finding_id=code_mower_decisions.stable_finding_id(
                                "codex",
                                title,
                                "src/app.py",
                            ),
                            ref="ADR-007",
                        )
                    ),
                    "user": {"login": "owner"},
                },
                {
                    "id": 2,
                    "created_at": "2026-08-18T02:52:00Z",
                    "body": (
                        "Head SHA: `" + head_sha + "`\n"
                        "Findings:\n\n"
                        f"- [P2] {title} -- `src/app.py:1`\n"
                        "  ADR-007 already accepted this topic.\n\n"
                        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
                    ),
                    "user": {"login": "codex-audit-bot"},
                },
            ],
            head_sha=head_sha,
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(result["gate_description"], "blocked audit: Codex")

    def test_gate_decision_does_not_promote_unopted_lane_findings(self) -> None:
        head_sha = "a" * 40
        title = "HOST_DISPLAY_NAME class-B finding repeats"
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "devin",
                    "display_name": "Devin",
                    "done": "devin-audit-done",
                    "blocked": "devin-audit-blocked",
                    "builder_label": "builder:devin",
                    "bot_authors": "devin-ai-integration,devin-ai-integration[bot]",
                }
            ],
            labels={"devin-audit-done"},
            comments=[
                {
                    "id": 1,
                    "body": code_mower_decisions.render_decision_marker(
                        code_mower_decisions.DecisionRecord(
                            id="ADR-007",
                            scope="finding",
                            resolves="",
                            by="owner",
                            finding_id=code_mower_decisions.stable_finding_id(
                                "devin",
                                title,
                                "src/app.py",
                            ),
                            ref="ADR-007",
                        )
                    ),
                    "user": {"login": "owner"},
                },
                {
                    "id": 2,
                    "created_at": "2026-08-18T02:52:00Z",
                    "body": (
                        "Head SHA: `" + head_sha + "`\n"
                        "Findings:\n\n"
                        + code_mower_decisions.render_audit_findings_marker(
                            lane="devin",
                            findings=[
                                {
                                    "severity": "P2",
                                    "title": title,
                                    "file": "src/app.py",
                                    "line": 1,
                                }
                            ],
                            complete=True,
                        )
                        + "\n\n"
                        f"- [P2] {title} -- `src/app.py:1`\n"
                        "  ADR-007 already accepted this topic.\n\n"
                        "<!-- DEVIN_AUDIT_STATE: devin-audit-blocked -->"
                    ),
                    "user": {"login": "devin-ai-integration"},
                },
            ],
            head_sha=head_sha,
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(result["gate_description"], "blocked audit: Devin")

    def test_gate_decision_uses_updated_comment_order_for_latest_verdict(self) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "id": 10,
                    "created_at": "2026-08-18T02:52:00Z",
                    "updated_at": "2026-08-18T03:02:00Z",
                    "body": "Head SHA: `" + head_sha + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                },
                {
                    "id": 11,
                    "created_at": "2026-08-18T03:01:00Z",
                    "updated_at": "2026-08-18T03:01:00Z",
                    "body": "Head SHA: `" + head_sha + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->",
                    "user": {"login": "claude-audit-bot"},
                },
            ],
            head_sha=head_sha,
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_pending_when_required_audit_run_in_flight(self) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude_audit",
                    "author_lane": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + head_sha + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
            head_sha=head_sha,
            audit_runs=[
                {
                    "run": {
                        "id": 12345,
                        "status": "in_progress",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:18:09Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (claude)",
                            "status": "in_progress",
                            "conclusion": None,
                            "started_at": "2026-08-19T16:18:12Z",
                        }
                    ],
                }
            ],
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(
            result["gate_description"],
            "audit in flight: Claude (run 12345 job 'audit (claude)' queued since 2026-08-19T16:18:12Z)",
        )

    def test_gate_decision_done_verdict_older_than_in_flight_job_stays_pending(
        self,
    ) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude_audit",
                    "author_lane": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "id": 222,
                    "created_at": "2026-08-19T16:25:00Z",
                    "updated_at": "2026-08-19T16:25:00Z",
                    "body": "Head SHA: `" + head_sha + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
            head_sha=head_sha,
            audit_runs=[
                {
                    "run": {
                        "id": 12345,
                        "status": "in_progress",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:18:09Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (claude)",
                            "status": "in_progress",
                            "conclusion": None,
                            "started_at": "2026-08-19T16:30:00Z",
                        }
                    ],
                }
            ],
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(
            result["gate_description"],
            "audit in flight: Claude (run 12345 job 'audit (claude)' queued since 2026-08-19T16:30:00Z)",
        )

    def test_gate_decision_done_verdict_newer_than_in_flight_run_passes(self) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude_audit",
                    "author_lane": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "id": 222,
                    "created_at": "2026-08-19T16:25:00Z",
                    "updated_at": "2026-08-19T16:25:00Z",
                    "body": "Head SHA: `" + head_sha + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
            head_sha=head_sha,
            audit_runs=[
                {
                    "run": {
                        "id": 12345,
                        "status": "in_progress",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:18:09Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (claude)",
                            "status": "in_progress",
                            "conclusion": None,
                        }
                    ],
                }
            ],
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_equal_second_newer_verdict_run_passes(self) -> None:
        head_sha = "a" * 40
        body = self._bound_actions_body(
            "Head SHA: `" + head_sha + "`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=12346 -->\n"
            "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
            comment_id=222,
        )
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude_audit",
                    "author_lane": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "id": 222,
                    "created_at": "2026-08-19T16:25:00Z",
                    "updated_at": "2026-08-19T16:25:00Z",
                    "body": body,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            head_sha=head_sha,
            actions_runs={
                "12346": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "head_sha": head_sha,
                    "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                },
            },
            audit_runs=[
                {
                    "run": {
                        "id": 12345,
                        "status": "in_progress",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:25:00Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (claude)",
                            "status": "in_progress",
                            "conclusion": None,
                            "started_at": "2026-08-19T16:25:00Z",
                        }
                    ],
                }
            ],
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_equal_second_older_verdict_run_stays_pending(self) -> None:
        head_sha = "a" * 40
        body = self._bound_actions_body(
            "Head SHA: `" + head_sha + "`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
            "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
            comment_id=222,
        )
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude_audit",
                    "author_lane": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "id": 222,
                    "created_at": "2026-08-19T16:25:00Z",
                    "updated_at": "2026-08-19T16:25:00Z",
                    "body": body,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            head_sha=head_sha,
            actions_runs={
                "12345": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "head_sha": head_sha,
                    "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                },
            },
            audit_runs=[
                {
                    "run": {
                        "id": 12346,
                        "status": "in_progress",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:25:00Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (claude)",
                            "status": "in_progress",
                            "conclusion": None,
                            "started_at": "2026-08-19T16:25:00Z",
                        }
                    ],
                }
            ],
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(
            result["gate_description"],
            "audit in flight: Claude (run 12346 job 'audit (claude)' queued since 2026-08-19T16:25:00Z)",
        )

    def test_gate_decision_older_verdict_run_edited_after_in_flight_stays_pending(
        self,
    ) -> None:
        head_sha = "a" * 40
        body = self._bound_actions_body(
            "Head SHA: `" + head_sha + "`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
            "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
            comment_id=222,
        )
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude_audit",
                    "author_lane": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "id": 222,
                    "created_at": "2026-08-19T16:20:00Z",
                    "updated_at": "2026-08-19T16:35:00Z",
                    "body": body,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            head_sha=head_sha,
            actions_runs={
                "12345": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "head_sha": head_sha,
                    "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                },
            },
            audit_runs=[
                {
                    "run": {
                        "id": 12346,
                        "status": "in_progress",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:30:00Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (claude)",
                            "status": "in_progress",
                            "conclusion": None,
                            "started_at": "2026-08-19T16:30:00Z",
                        }
                    ],
                }
            ],
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(
            result["gate_description"],
            "audit in flight: Claude (run 12346 job 'audit (claude)' queued since 2026-08-19T16:30:00Z)",
        )

    def test_gate_decision_404_terminal_audit_runs_fixture_passes(self) -> None:
        head_sha = "7821693" + ("a" * 33)
        codex_body = self._bound_actions_body(
            "Head SHA: `" + head_sha + "`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=31101 -->\n"
            "<!-- CODEX_AUDIT_STATE: codex-audit-done -->",
            comment_id=501,
        )
        claude_body = self._bound_actions_body(
            "Head SHA: `" + head_sha + "`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=31102 -->\n"
            "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
            comment_id=502,
        )
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "codex",
                    "author_lane": "codex",
                    "display_name": "Codex",
                    "done": "codex-audit-done",
                    "blocked": "codex-audit-blocked",
                    "builder_label": "builder:codex",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                },
                {
                    "id": "claude_audit",
                    "author_lane": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                },
            ],
            labels={"codex-audit-done", "claude-audit-done"},
            comments=[
                {
                    "id": 501,
                    "created_at": "2026-08-19T16:25:00Z",
                    "updated_at": "2026-08-19T16:25:00Z",
                    "body": codex_body,
                    "user": {"login": "github-actions[bot]"},
                },
                {
                    "id": 502,
                    "created_at": "2026-08-19T16:26:00Z",
                    "updated_at": "2026-08-19T16:26:00Z",
                    "body": claude_body,
                    "user": {"login": "github-actions[bot]"},
                },
            ],
            head_sha=head_sha,
            actions_runs={
                "31101": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "head_sha": head_sha,
                    "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                },
                "31102": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "head_sha": head_sha,
                    "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                },
            },
            audit_runs=[
                {
                    "run": {
                        "id": 31101,
                        "status": "completed",
                        "conclusion": "cancelled",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:18:09Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (codex)",
                            "status": "in_progress",
                            "conclusion": None,
                        },
                        {
                            "name": "audit (claude)",
                            "status": "queued",
                            "conclusion": None,
                        },
                    ],
                },
                {
                    "run": {
                        "id": 31102,
                        "status": "completed",
                        "conclusion": "success",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:18:09Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (codex)",
                            "status": "completed",
                            "conclusion": "success",
                        },
                        {
                            "name": "audit (claude)",
                            "status": "completed",
                            "conclusion": "success",
                        },
                    ],
                },
                {
                    "run": {
                        "id": 31103,
                        "status": "completed",
                        "conclusion": "skipped",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "created_at": "2026-08-19T16:30:00Z",
                        "pull_requests": [{"number": 7, "head": {"sha": head_sha}}],
                    },
                    "jobs": [],
                },
            ],
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_ignores_in_flight_run_for_different_pr(self) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude_audit",
                    "author_lane": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + head_sha + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
            head_sha=head_sha,
            audit_runs=[
                {
                    "run": {
                        "id": 12345,
                        "status": "in_progress",
                        "path": ".github/workflows/local-cli-audit.yml",
                        "head_sha": head_sha,
                        "pull_requests": [{"number": 99, "head": {"sha": head_sha}}],
                    },
                    "jobs": [
                        {
                            "name": "audit (claude)",
                            "status": "in_progress",
                            "conclusion": None,
                        }
                    ],
                }
            ],
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_reports_attested_non_current_heads(self) -> None:
        head_sha = "a" * 40
        old_head = "b" * 40
        lanes = [
            {
                "id": "claude",
                "display_name": "Claude",
                "done": "claude-audit-done",
                "blocked": "claude-audit-blocked",
                "builder_label": "builder:claude",
                "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
            }
        ]
        comments = [
            {
                "body": "Head SHA: `" + old_head + "`\n"
                "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                "user": {"login": "claude-audit-bot"},
            },
            {
                "body": "Head SHA: `" + head_sha + "`\n"
                "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                "user": {"login": "claude-audit-bot"},
            },
        ]
        # Linear PR without force-push/restore skips non-current head warning checks.
        linear = self._run_gate_template_decision(
            lanes=lanes,
            labels={"claude-audit-done"},
            comments=comments,
            head_sha=head_sha,
        )
        self.assertEqual(json.loads(linear["history_warning_heads"]), [])
        self.assertEqual(linear["gate_state"], "success")

        # Force-pushed PR reports attested non-current heads for history-rewrite notice.
        result = self._run_gate_template_decision(
            lanes=lanes,
            labels={"claude-audit-done"},
            comments=comments,
            events=[{"event": "head_ref_force_pushed", "after_commit": {"sha": head_sha}}],
            head_sha=head_sha,
        )

        self.assertEqual(json.loads(result["history_warning_heads"]), [old_head])
        self.assertEqual(result["gate_state"], "success")

    def test_gate_decision_rejects_abbreviated_current_head_trailer(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 12) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(result["gate_description"], "waiting for audit: Claude")

    def test_gate_decision_rejects_dispatch_head_mismatch(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
            pr_head_sha="b" * 40,
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(
            result["gate_description"],
            "workflow head_sha does not match PR head",
        )

    def test_gate_decision_ignores_untrusted_trailer_comment(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "user": {"login": "drive-by-commenter"},
                }
            ],
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(result["gate_description"], "waiting for audit: Claude")

    def test_gate_decision_rejects_unattested_github_actions_comment(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                    "id": 1234,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            actions_runs={},
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(result["gate_description"], "waiting for audit: Claude")

    def test_gate_decision_accepts_attested_github_actions_comment(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": self._bound_actions_body(
                        "Head SHA: `" + ("a" * 40) + "`\n"
                        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
                        "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"
                    ),
                    "id": 1234,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            actions_runs={
                "12345": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "pull_requests": [
                        {
                            "number": 7,
                            "head": {"sha": "a" * 40},
                        }
                    ],
                }
            },
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_rejects_replayed_github_actions_comment(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": self._bound_actions_body(
                        "Head SHA: `" + ("a" * 40) + "`\n"
                        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
                        "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"
                    ),
                    "id": 9876,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            actions_runs={
                "12345": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "pull_requests": [
                        {
                            "number": 7,
                            "head": {"sha": "a" * 40},
                        }
                    ],
                }
            },
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(result["gate_description"], "waiting for audit: Claude")

    def test_gate_decision_rejects_tampered_github_actions_comment_body(self) -> None:
        bound_body = self._bound_actions_body(
            "Head SHA: `" + ("a" * 40) + "`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
            "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->"
        )
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": bound_body.replace(
                        "claude-audit-blocked",
                        "claude-audit-done",
                    ),
                    "id": 1234,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            actions_runs={
                "12345": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "pull_requests": [
                        {
                            "number": 7,
                            "head": {"sha": "a" * 40},
                        }
                    ],
                }
            },
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(result["gate_description"], "waiting for audit: Claude")

    def test_gate_decision_rejects_empty_run_prs_without_commit_fallback(self) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": self._bound_actions_body(
                        "Head SHA: `" + head_sha + "`\n"
                        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
                        "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"
                    ),
                    "id": 1234,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            head_sha=head_sha,
            actions_runs={
                "12345": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "head_sha": head_sha,
                    "pull_requests": [],
                }
            },
        )

        self.assertEqual(result["gate_state"], "pending")
        self.assertEqual(result["gate_description"], "waiting for audit: Claude")

    def test_gate_decision_accepts_empty_run_prs_with_commit_fallback(self) -> None:
        head_sha = "a" * 40
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "github-actions[bot]",
                    "github_actions_workflows": ".github/workflows/local-cli-audit.yml",
                }
            ],
            labels={"claude-audit-done"},
            comments=[
                {
                    "body": self._bound_actions_body(
                        "Head SHA: `" + head_sha + "`\n"
                        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
                        "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"
                    ),
                    "id": 1234,
                    "user": {"login": "github-actions[bot]"},
                }
            ],
            head_sha=head_sha,
            actions_runs={
                "12345": {
                    "path": ".github/workflows/local-cli-audit.yml",
                    "event": "pull_request_target",
                    "head_sha": head_sha,
                    "pull_requests": [],
                }
            },
            commit_pull_requests={
                head_sha: [
                    {
                        "number": 7,
                        "head": {"sha": head_sha},
                    }
                ]
            },
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "Code Mower merge gate passed")

    def test_gate_decision_allows_owner_applied_gate_override(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"gate:override", "claude-audit-blocked"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
            events=[
                {
                    "event": "committed",
                    "sha": "a" * 40,
                },
                {
                    "event": "labeled",
                    "label": {"name": "gate:override"},
                    "actor": {"login": "owner"},
                }
            ],
            owner_login="Owner",
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "owner gate override")

    def test_gate_decision_allows_owner_override_from_late_timeline_page(self) -> None:
        head_sha = "a" * 40
        event_pages = [
            [
                {
                    "event": "commented",
                    "created_at": f"2026-08-19T00:{page:02d}:{index % 60:02d}Z",
                }
                for index in range(100)
            ]
            for page in range(6)
        ]
        event_pages.append(
            [
                {
                    "event": "committed",
                    "sha": head_sha,
                    "created_at": "2026-08-19T16:00:00Z",
                },
                {
                    "event": "labeled",
                    "label": {"name": "gate:override"},
                    "actor": {"login": "owner"},
                    "created_at": "2026-08-19T16:01:00Z",
                },
            ]
        )

        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"gate:override"},
            event_pages=event_pages,
            head_sha=head_sha,
            owner_login="owner",
        )

        self.assertEqual(result["gate_state"], "success")
        self.assertEqual(result["gate_description"], "owner gate override")

    def test_gate_decision_rejects_stale_owner_gate_override(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"gate:override", "claude-audit-blocked"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
            events=[
                {
                    "event": "labeled",
                    "label": {"name": "gate:override"},
                    "actor": {"login": "owner"},
                },
                {
                    "event": "head_ref_force_pushed",
                    "after_commit": {"sha": "a" * 40},
                },
            ],
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(
            result["gate_description"],
            "gate:override is stale for current head",
        )

    def test_gate_decision_rejects_override_before_current_head_commit(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"gate:override", "claude-audit-blocked"},
            comments=[
                {
                    "body": "Head SHA: `" + ("a" * 40) + "`\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->",
                    "user": {"login": "claude-audit-bot"},
                }
            ],
            events=[
                {
                    "event": "labeled",
                    "label": {"name": "gate:override"},
                    "actor": {"login": "owner"},
                },
                {
                    "event": "committed",
                    "sha": "a" * 40,
                },
            ],
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(
            result["gate_description"],
            "gate:override is stale for current head",
        )

    def test_gate_decision_fails_when_stale_override_clear_failed(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"gate:override"},
            events=[
                {
                    "event": "committed",
                    "sha": "a" * 40,
                },
                {
                    "event": "labeled",
                    "label": {"name": "gate:override"},
                    "actor": {"login": "owner"},
                },
            ],
            env={"CODE_MOWER_GATE_OVERRIDE_CLEAR_FAILED": "true"},
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(
            result["gate_description"],
            "gate:override could not be cleared after head change",
        )

    def test_gate_decision_rejects_non_owner_gate_override(self) -> None:
        result = self._run_gate_template_decision(
            lanes=[
                {
                    "id": "claude",
                    "display_name": "Claude",
                    "done": "claude-audit-done",
                    "blocked": "claude-audit-blocked",
                    "builder_label": "builder:claude",
                    "bot_authors": "claude-audit-bot,claude-audit-bot[bot]",
                }
            ],
            labels={"gate:override"},
            events=[
                {
                    "event": "committed",
                    "sha": "a" * 40,
                },
                {
                    "event": "labeled",
                    "label": {"name": "gate:override"},
                    "actor": {"login": "contributor"},
                }
            ],
        )

        self.assertEqual(result["gate_state"], "failure")
        self.assertEqual(result["gate_description"], "gate:override was not owner-applied")

    def test_migration_cli_active_subcommands_without_migration_mirror(self) -> None:
        from code_mower import migration

        for argv, code in ((["mirror-removal-plan"], 2), (["runner-aliases"], 2), (["package-install-rehearsal", "--shadow-cycles", "1"], 2), (["package-install-rehearsal", "--standalone-default-cycles", "1"], 2), (["wrapper-rehearsal", "--help"], 0), (["setup-drift", "--help"], 0), (["release-readiness", "--help"], 0), (["package-install-rehearsal", "--help"], 0)):
            with redirect_stdout(StringIO()), mock.patch("sys.stderr", StringIO()), self.assertRaisesRegex(SystemExit, f"^{code}$"):
                migration.main(argv)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertEqual((importlib.util.find_spec("code_mower.migration_mirror"), migration._default_local_command(repo)), (None, None))
            for path, exp in ((repo / "tools" / "code_mower_cli.py", lambda p: (sys.executable, str(p))), (repo / "tools" / "code_mower", lambda p: (str(p),))):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
                self.assertEqual(migration._default_local_command(repo), exp(path))

    def test_setup_drift_reports_standalone_pin_states(self) -> None:
        from code_mower import migration

        cases = (
            (
                'CODE_MOWER_STANDALONE_REF="v1.4.2"\n',
                "pass",
                "matches_running_package",
                "v1.4.2",
            ),
            (
                'CODE_MOWER_STANDALONE_REF="v0.9.1-beta.1"\n',
                "warn",
                "pin_ref_differs",
                "v0.9.1-beta.1",
            ),
            (
                'CODE_MOWER_STANDALONE_REF="<pin-a-reviewed-code-mower-commit-or-tag>"\n',
                "warn",
                "pin_ref_placeholder",
                None,
            ),
            (
                'CODE_MOWER_STANDALONE_REF="token:value"\n',
                "warn",
                "pin_ref_differs",
                "<redacted-ref>",
            ),
        )
        for text, status, reason, current_ref in cases:
            with self.subTest(reason=reason):
                with tempfile.TemporaryDirectory() as tmp:
                    repo = Path(tmp)
                    pin = repo / "tools" / "code_mower_standalone_pin.env"
                    pin.parent.mkdir(parents=True)
                    pin.write_text(text, encoding="utf-8")

                    payload = migration._standalone_pin_drift_summary(
                        repo,
                        package_version="1.4.2",
                    )

            self.assertEqual(payload["status"], status)
            self.assertEqual(payload["reason"], reason)
            self.assertEqual(payload["expected_ref"], "v1.4.2")
            if current_ref is None:
                self.assertNotIn("current_ref", payload)
            else:
                self.assertEqual(payload["current_ref"], current_ref)
            self.assertNotIn(
                "pin-a-reviewed-code-mower-commit-or-tag",
                str(payload),
            )

    def test_setup_drift_warns_on_non_utf8_standalone_pin(self) -> None:
        from code_mower import migration

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            pin = repo / "tools" / "code_mower_standalone_pin.env"
            pin.parent.mkdir(parents=True)
            pin.write_bytes(b"\xff\xfe\x00")

            payload = migration._standalone_pin_drift_summary(
                repo,
                package_version="1.4.2",
            )

        self.assertEqual(payload["status"], "warn")
        self.assertEqual(payload["reason"], "pin_file_unreadable")
        self.assertEqual(payload["read_error"], "UnicodeDecodeError")
        self.assertNotIn("token:value", str(payload))

    def test_setup_drift_payload_includes_standalone_pin_summary(self) -> None:
        from code_mower import migration

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            config = repo / "code-mower.yml"
            config.write_text("repositories: []\nlanes: {}\n", encoding="utf-8")
            pin = repo / "tools" / "code_mower_standalone_pin.env"
            pin.parent.mkdir(parents=True)
            pin.write_text('CODE_MOWER_STANDALONE_REF="v0.9.1-beta.1"\n', encoding="utf-8")
            init_stub = mock.Mock()
            init_stub.load_config.return_value = {"repositories": [], "lanes": {}}
            init_stub.config_with_added_repositories.return_value = (
                {"repositories": [], "lanes": {}},
                (),
            )
            init_stub.render_init_plan.return_value = mock.Mock(data={"generated_files": []})
            init_stub._repo_root.return_value = ROOT
            init_stub._parse_builder_lanes.return_value = ()

            with (
                mock.patch.object(migration, "_load_init_module", return_value=init_stub),
                mock.patch.object(
                    migration,
                    "_setup_drift_config_path",
                    return_value=config,
                ),
                mock.patch.object(migration, "_git_tracked_files", return_value=(set(), True)),
            ):
                payload = migration.render_setup_drift_report(
                    repo_path=repo,
                )

        self.assertEqual(payload["status"], "warn")
        self.assertEqual(payload["changed_count"], 0)
        self.assertEqual(payload["standalone_pin"]["reason"], "pin_ref_differs")
        self.assertEqual(
            payload["next_action"],
            "review whether tools/code_mower_standalone_pin.env should move to the current release tag",
        )
        rendered = migration.render_setup_drift_text(payload)
        self.assertIn("Standalone pin: WARN pin_ref_differs", rendered)

    def test_setup_drift_text_prints_absent_standalone_pin_line(self) -> None:
        from code_mower import migration

        payload = {
            "status": "pass",
            "repo_path": "/tmp/repo",
            "profile": "recommended",
            "counts": {"same": 0, "differs": 0, "new": 0, "repo-only": 0, "missing-from-output": 0},
            "next_action": "generated setup matches tracked Code Mower files",
            "standalone_pin": {
                "status": "skip",
                "reason": "pin_file_absent",
                "expected_ref": "v1.4.2",
            },
            "builder_hint": {
                "status": "skip",
                "reason": "no_existing_builder_files",
                "next_action": "no builder-specific setup files detected",
            },
            "files": [],
        }

        rendered = migration.render_setup_drift_text(payload)

        self.assertIn("Standalone pin: SKIP pin_file_absent expected=v1.4.2", rendered)

    def test_setup_drift_reports_builder_hint_when_builders_omitted(self) -> None:
        from code_mower import migration

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            config = repo / "code-mower.yml"
            config.write_text("repositories: []\nlanes: {}\n", encoding="utf-8")
            init_stub = mock.Mock()
            init_stub.load_config.return_value = {"repositories": [], "lanes": {}}
            init_stub.config_with_added_repositories.return_value = (
                {"repositories": [], "lanes": {}},
                (),
            )
            init_stub.render_init_plan.return_value = mock.Mock(data={"generated_files": []})
            init_stub._repo_root.return_value = ROOT
            init_stub._parse_builder_lanes.return_value = ()
            tracked_files = {
                ".github/workflows/dispatch-lanes.yml",
                "docs/lanes/codex.md",
                "docs/lanes/cursor.md",
            }
            for relative_path in tracked_files:
                path = repo / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")

            with (
                mock.patch.object(migration, "_load_init_module", return_value=init_stub),
                mock.patch.object(
                    migration,
                    "_setup_drift_config_path",
                    return_value=config,
                ),
                mock.patch.object(
                    migration,
                    "_git_tracked_files",
                    return_value=(tracked_files, True),
                ),
            ):
                payload = migration.render_setup_drift_report(
                    repo_path=repo,
                )

        self.assertEqual(payload["status"], "warn")
        self.assertEqual(
            payload["builder_hint"]["reason"],
            "builders_omitted_with_existing_builder_files",
        )
        self.assertEqual(payload["builder_hint"]["suggested_builders"], ["codex", "cursor"])
        self.assertEqual(payload["builder_hint"]["suggested_option"], "--builders codex,cursor")
        self.assertIn("--builders codex,cursor", payload["next_action"])
        rendered = migration.render_setup_drift_text(payload)
        self.assertIn("Builder hint: WARN builders_omitted_with_existing_builder_files", rendered)
        self.assertIn("Builder hint paths:", rendered)

    def test_setup_drift_known_builder_paths_are_candidates(self) -> None:
        from code_mower import migration

        self.assertTrue(migration._is_setup_candidate_path(".github/workflows/lane-mac-runner.yml"))
        self.assertTrue(migration._is_setup_candidate_path("tools/lanes/run_mac_lane.sh"))

    def test_setup_drift_next_action_keeps_file_and_pin_drift(self) -> None:
        from code_mower import migration

        action = migration._setup_drift_next_action(
            changed_count=2,
            standalone_pin={
                "status": "warn",
                "next_action": "review whether tools/code_mower_standalone_pin.env should move to the current release tag",
            },
            builder_hint={
                "status": "skip",
                "next_action": "no builder-specific setup files detected",
            },
        )

        self.assertIn("review differs", action)
        self.assertIn("standalone_pin.env", action)

    def test_migration_script_entrypoint_runs_setup_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src/code_mower/migration.py"),
                    "setup-drift",
                    "--repo-path",
                    tmp,
                    "--json",
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=30,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["mode"], "setup-drift")
        self.assertEqual(payload["standalone_pin"]["status"], "skip")

    def test_init_apply_generates_real_reviewer_workflows(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        config = code_mower_config.load_config(config_path)
        # This renderer test explicitly opts into the advisory SaaS integration.
        config["profiles"]["recommended"]["lanes"].append("gitar")
        plan = code_mower_init.render_init_plan(
            config,
            package_mode=True,
            package_command="code-mower",
        )
        self.assertIn("CODE_MOWER_GATE_HEALTH_RUNNER_TOKEN", plan.data["required_secrets"])
        self.assertIn("DISPATCH_TOKEN", plan.data["required_secrets"])
        self.assertIn("DISPATCH_TOKEN_EXPIRES_AT", plan.data["required_variables"])
        self.assertIn(
            "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED",
            plan.data["required_variables"],
        )
        self.assertEqual(plan.data["human_automation_token"]["secret"], "DISPATCH_TOKEN")
        self.assertEqual(plan.data["audit"]["max_diff_bytes"], 180_000)
        self.assertEqual(plan.data["audit"]["max_diff_hard_limit_bytes"], 1_500_000)
        self.assertEqual(plan.data["audit"]["budget_usd"], "")
        self.assertIn("builder:cursor", plan.data["labels"])
        self.assertNotIn("builder:grok-bot", plan.data["labels"])
        self.assertIn("require `code-mower/gate` from Any source", plan.text)
        self.assertIn("Required setup next steps:", plan.text)
        self.assertIn("create human automation token secret DISPATCH_TOKEN", plan.text)
        self.assertIn("allow_auto_merge=true", plan.text)
        self.assertIn("Audit limits:", plan.text)
        self.assertIn("app_id: 15368", plan.text)
        self.assertIn("Editable adoption config:", plan.text)
        self.assertIn("owner_surface.owner_login", plan.text)
        self.assertEqual(plan.data["adoption_config"]["path"], "code-mower.yml")
        self.assertIn(
            "decisions.authorities",
            plan.data["adoption_config"]["fields_to_edit"],
        )
        self.assertIn(
            "CLAUDE_AUDIT_BOT_AUTHORS",
            plan.data["adoption_config"]["trusted_author_variables"],
        )
        self.assertIn(
            "CODEX_BOT_AUTHORS",
            plan.data["adoption_config"]["trusted_author_variables"],
        )
        self.assertIn(
            "GITAR_BOT_AUTHORS",
            plan.data["adoption_config"]["trusted_author_variables"],
        )
        generated_paths = {entry["path"] for entry in plan.data["generated_files"]}
        self.assertIn("code-mower.yml", generated_paths)

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / ".code-mower.generated"
            result = code_mower_init.apply_init_plan(plan, output_dir)
            placeholder_files = {
                str(Path(path).relative_to(output_dir))
                for path in result["placeholder_files"]
                if Path(path).is_relative_to(output_dir)
            }
            expected = {
                ".github/workflows/audit-label-cleanup.yml",
                ".github/workflows/claude-audit-labeler.yml",
                ".github/workflows/claude-clear-stale.yml",
                ".github/workflows/code-mower-agent-pr-labeler.yml",
                ".github/workflows/code-mower-fix-round-dispatch.yml",
                ".github/workflows/code-mower-gate-health.yml",
                ".github/workflows/code-mower-gate.yml",
                ".github/workflows/codex-audit-labeler.yml",
                ".github/workflows/codex-clear-stale.yml",
                ".github/workflows/gitar-audit-labeler.yml",
                ".github/workflows/local-audit-publication.yml",
                ".github/workflows/local-cli-audit.yml",
            }
            self.assertTrue(expected.isdisjoint(placeholder_files))
            required_variables = output_dir.joinpath("required-variables.txt").read_text(
                encoding="utf-8"
            )
            self.assertIn("DISPATCH_TOKEN_EXPIRES_AT", required_variables)
            self.assertIn("CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED", required_variables)
            adoption_config = output_dir.joinpath("code-mower.yml").read_text(
                encoding="utf-8"
            )
            self.assertIn("owner_surface:", adoption_config)
            self.assertIn("owner_login: TODO_OWNER_LOGIN", adoption_config)
            self.assertIn("decisions:", adoption_config)
            for rel_path in expected:
                text = output_dir.joinpath(rel_path).read_text(encoding="utf-8")
                self.assertNotIn("__WORKFLOW_NAME__", text)
                self.assertNotIn("{% raw %}", text)
                self.assertNotIn("{% endraw %}", text)
                self.assertNotIn("Install this generated template", text)

            claude = output_dir.joinpath(
                ".github/workflows/claude-audit-labeler.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("tools/code_mower trailer-comment-labeler --lane", claude)
            self.assertIn("TRAILER_LANE: claude", claude)
            self.assertIn("claude-audit-bot[bot]", claude)
            self.assertIn("DISPATCH_TOKEN", claude)
            self.assertIn("CLAUDE_AUDIT_BOT_AUTHORS", claude)
            self.assertIn("actions: write", claude)
            self.assertIn('CODE_MOWER_GITHUB_ACTIONS_WORKFLOWS: ".github/workflows/local-cli-audit.yml,.github/workflows/local-audit-publication.yml"', claude)
            self.assertIn("gh workflow run code-mower-gate.yml", claude)
            self.assertIn("repos/${GITHUB_REPOSITORY}/pulls/${PR_NUMBER}", claude)
            self.assertIn('-f "head_sha=${head_sha}"', claude)
            self.assertNotIn("github.event.inputs.lane", claude)
            self.assertNotIn("github.event.comment.user.type == 'Bot'", claude)

            codex_stale = output_dir.joinpath(
                ".github/workflows/codex-clear-stale.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("name: Code Mower Codex Clear Stale Audits", codex_stale)
            self.assertIn("tools/code_mower clear-stale", codex_stale)
            self.assertIn('default: "codex"', codex_stale)
            self.assertIn("github.event.inputs.lane || 'codex'", codex_stale)
            self.assertIn("code-mower-clear-stale-codex-${{", codex_stale)
            self.assertNotIn("code-mower-clear-stale-${{", codex_stale)

            claude_stale = output_dir.joinpath(
                ".github/workflows/claude-clear-stale.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("name: Code Mower Claude Clear Stale Audits", claude_stale)
            self.assertIn("code-mower-clear-stale-claude-${{", claude_stale)
            self.assertNotIn("code-mower-clear-stale-${{", claude_stale)

            local_cli_audit = output_dir.joinpath(
                ".github/workflows/local-cli-audit.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("repository_dispatch:\n    types: [code-mower-local-review]", local_cli_audit)
            request = output_dir.joinpath(".github/workflows/local-audit-request.yml").read_text()
            self.assertIn("pull_request_target:\n    types: [opened, reopened, synchronize, labeled]", request)
            self.assertIn("vars.CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED == 'true'", local_cli_audit)
            self.assertIn("runs-on: [self-hosted, macOS, code-mower-audit]", local_cli_audit)
            self.assertIn("pull-requests: write", local_cli_audit)
            self.assertIn("Verify local runner environment", local_cli_audit)
            self.assertIn("for name in USER LOGNAME SHELL LANG", local_cli_audit)
            self.assertIn("CODE_MOWER_REVIEWER_SPEND_PATH", local_cli_audit)
            self.assertIn("Reset pull request checkout path", local_cli_audit)
            self.assertIn("rm -rf \"${PR_HEAD_PATH}\"", local_cli_audit)
            self.assertIn("concurrency:\n      group:", local_cli_audit)

            agent_labeler = output_dir.joinpath(
                ".github/workflows/code-mower-agent-pr-labeler.yml"
            ).read_text(encoding="utf-8")
            agent_env = yaml.safe_load(agent_labeler)["env"]
            agent_rules = json.loads(agent_env["CODE_MOWER_AGENT_PR_RULES_JSON"])
            rules_by_lane = {rule["builder_lane"]: rule for rule in agent_rules}
            self.assertIn("CODE_MOWER_AGENT_PR_RULES_JSON", agent_labeler)
            self.assertEqual(rules_by_lane["antigravity"]["branch_prefixes"], ["antigravity/"])
            self.assertEqual(rules_by_lane["antigravity"]["builder_label"], "builder:antigravity")
            self.assertEqual(rules_by_lane["cursor"]["branch_prefixes"], ["cursor/"])
            self.assertEqual(rules_by_lane["cursor"]["builder_label"], "builder:cursor")
            self.assertEqual(
                rules_by_lane["cursor"]["builder_labels"],
                ["builder:cursor", "builder:grok-bot", "builder:grok-build"],
            )
            self.assertIn("secrets.DISPATCH_TOKEN", agent_labeler)
            self.assertIn("gh api --method DELETE", agent_labeler)
            self.assertIn("gh api --method POST", agent_labeler)
            self.assertNotIn("gh pr edit", agent_labeler)
            self.assertNotIn("gh pr view", agent_labeler)
            self.assertIn("CODE_MOWER_AGENT_PR_AUTHORS_JSON", agent_labeler)
            self.assertIn("code_mower_backoff_rate_limit", agent_labeler)
            self.assertIn("code_mower_pr_view_labels_retry", agent_labeler)
            self.assertIn("code_mower_pr_edit_retry", agent_labeler)
            self.assertIn('grep -Fixq -- "${label}"', agent_labeler)
            self.assertIn('code_mower_pr_edit_retry "add requested labels" add', agent_labeler)
            self.assertIn("Retrying ${description} after rate-limit backoff", agent_labeler)
            self.assertNotIn('gh pr edit "${PR_NUMBER}" --repo "${GITHUB_REPOSITORY}" "${remove_args[@]}" >/dev/null 2>&1 || true', agent_labeler)
            self.assertIn("GitHub API rate limit hit", agent_labeler)
            self.assertIn("needs-codex-audit", agent_labeler)
            self.assertIn("needs-claude-audit", agent_labeler)
            self.assertNotIn("__AGENT_PR", agent_labeler)
            agent_parsed = yaml.safe_load(agent_labeler)
            agent_on = agent_parsed.get("on") or agent_parsed[True]
            self.assertIn("pull_request_target", agent_on)
            self.assertNotIn("pull_request", agent_on)
            self.assertEqual(
                agent_on["pull_request_target"]["types"],
                ["opened", "reopened", "synchronize"],
            )
            self.assertEqual(
                agent_parsed["permissions"],
                {"actions": "read", "pull-requests": "write", "issues": "write"},
            )
            self.assertEqual(
                agent_parsed["jobs"]["label"]["if"],
                "github.event.pull_request.head.repo.full_name == github.repository",
            )
            self.assertNotIn("actions/checkout", agent_labeler)

            fix_round = output_dir.joinpath(
                ".github/workflows/code-mower-fix-round-dispatch.yml"
            ).read_text(encoding="utf-8")
            fix_env = yaml.safe_load(fix_round)["env"]
            fix_rules = json.loads(fix_env["CODE_MOWER_FIX_ROUND_RULES_JSON"])
            self.assertIn("CODE_MOWER_FIX_ROUND_RULES_JSON", fix_round)
            self.assertEqual(fix_rules[0]["mention"], "@cursor")
            self.assertEqual(fix_rules[0]["builder_label"], "builder:cursor")
            self.assertEqual(
                fix_rules[0]["builder_labels"],
                ["builder:cursor", "builder:grok-bot", "builder:grok-build"],
            )
            self.assertIn("CODE_MOWER_FIX_ROUND:", fix_round)
            self.assertIn("secrets.DISPATCH_TOKEN", fix_round)
            self.assertEqual(fix_env["NEEDS_OWNER_LABEL"], "needs-owner")
            self.assertIn("codex-audit-blocked", fix_round)
            self.assertIn("claude-audit-blocked", fix_round)
            self.assertIn("code_mower_handle_rate_limit", fix_round)
            self.assertIn("GitHub API rate limit hit", fix_round)
            self.assertIn("comments_output", fix_round)
            self.assertNotIn("__FIX_ROUND", fix_round)
            fix_parsed = yaml.safe_load(fix_round)
            fix_on = fix_parsed.get("on") or fix_parsed[True]
            self.assertIn("pull_request_target", fix_on)
            self.assertNotIn("pull_request", fix_on)
            self.assertEqual(
                fix_on["pull_request_target"]["types"],
                ["labeled"],
            )
            self.assertEqual(
                fix_parsed["permissions"],
                {"pull-requests": "write", "issues": "write"},
            )
            self.assertEqual(
                fix_parsed["jobs"]["dispatch"]["if"],
                "github.event.pull_request.head.repo.full_name == github.repository",
            )
            self.assertNotIn("actions/checkout", fix_round)
            self.assertIn("cancel-in-progress: false", local_cli_audit)
            self.assertIn("name: audit (${{ matrix.lane.lane }})", local_cli_audit)
            self.assertIn("strategy:\n      fail-fast: false", local_cli_audit)
            self.assertIn("path: code-mower-support", local_cli_audit)
            self.assertIn("path: pr-head", local_cli_audit)
            self.assertIn("fetch-depth: 0", local_cli_audit)
            self.assertIn("id: verify_pr_head", local_cli_audit)
            self.assertIn('export PATH="${CODE_MOWER_LOCAL_AUDIT_PATH}:${PATH}"', local_cli_audit)
            self.assertIn("if ! current_head=", local_cli_audit)
            self.assertIn('gh api "repos/${GITHUB_REPOSITORY}/pulls/${PR_NUMBER}"', local_cli_audit)
            self.assertIn("Unable to verify current PR head via gh api", local_cli_audit)
            self.assertIn('echo "superseded=true" >> "${GITHUB_OUTPUT}"', local_cli_audit)
            self.assertIn(
                "steps.verify_pr_head.outputs.superseded != 'true'",
                local_cli_audit,
            )
            self.assertIn(
                "steps.verify_pr_head.conclusion == 'success'",
                local_cli_audit,
            )
            self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", request)
            self.assertIn("CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED", local_cli_audit)
            self.assertIn("github.event.action != 'labeled'", request)
            self.assertIn("needs-codex-audit", local_cli_audit)
            self.assertIn("needs-claude-audit", local_cli_audit)
            self.assertIn("DISPATCH_TOKEN", local_cli_audit)
            self.assertIn("CODE_MOWER_DELTA_CONTEXT_VAR: ${{ vars.CODE_MOWER_DELTA_CONTEXT }}", local_cli_audit)
            self.assertIn('export CODE_MOWER_DELTA_CONTEXT="${CODE_MOWER_DELTA_CONTEXT_VAR}"', local_cli_audit)
            self.assertIn("CLAUDE_AUDIT_MAX_BUDGET_USD", local_cli_audit)
            self.assertIn("CLAUDE_AUDIT_MAX_DIFF_BYTES", local_cli_audit)
            self.assertIn("CLAUDE_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES", local_cli_audit)
            self.assertIn("CODEX_AUDIT_MAX_BUDGET_USD", local_cli_audit)
            self.assertIn("CODEX_AUDIT_MAX_DIFF_BYTES", local_cli_audit)
            self.assertIn("CODEX_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES", local_cli_audit)
            self.assertNotIn("CODEX_AUDIT_LABEL_TOKEN", local_cli_audit)
            self.assertNotIn("CLAUDE_AUDIT_LABEL_TOKEN", local_cli_audit)
            self.assertIn("tools/run_codex_audit_pr.sh", local_cli_audit)
            self.assertIn("tools/run_claude_audit_pr.sh", local_cli_audit)
            self.assertIn("--read-token-from-stdin", local_cli_audit)
            self.assertIn("--repo-paths", local_cli_audit)
            self.assertIn("PR_HEAD_PATH was checked out and verified", local_cli_audit)
            self.assertIn("skips the private pull/N/head", local_cli_audit)
            self.assertIn("Upload Code Mower audit metadata", local_cli_audit)
            self.assertIn("always() &&", local_cli_audit)
            self.assertIn("secrets.CODE_MOWER_CLOUD_TOKEN", local_cli_audit)
            self.assertIn("CODE_MOWER_CLOUD_TOKEN is not configured", local_cli_audit)
            self.assertIn("cloud reviewer-runs", local_cli_audit)
            self.assertIn("cloud dogfood", local_cli_audit)
            self.assertIn(
                '"${SUPPORT_PATH}/tools/code_mower" cloud reviewer-runs \\\n'
                '            --repo-path "${PR_HEAD_PATH}"',
                local_cli_audit,
            )
            self.assertIn(
                '--verdicts "${verdict_dir}" \\\n'
                '            --spend "${CODE_MOWER_REVIEWER_SPEND_PATH}"',
                local_cli_audit,
            )
            self.assertIn(
                '"${SUPPORT_PATH}/tools/code_mower" cloud dogfood \\\n'
                '            --repo-path "${SUPPORT_PATH}"',
                local_cli_audit,
            )
            self.assertIn("--spend \"${CODE_MOWER_REVIEWER_SPEND_PATH}\"", local_cli_audit)
            self.assertNotIn('--source local-cli-audit \\\n            --spend', local_cli_audit)
            self.assertIn("--event \"work_order=${event_file}\"", local_cli_audit)
            self.assertNotIn("__LOCAL_AUDIT_", local_cli_audit)
            parsed_local_cli = yaml.safe_load(local_cli_audit)
            audit_job = parsed_local_cli["jobs"]["audit"]
            self.assertNotIn("CODE_MOWER_REVIEWER_SPEND_PATH", audit_job["env"])
            run_step = next(
                step
                for step in audit_job["steps"]
                if step.get("name") == "Run matching local CLI audits"
            )
            upload_step = next(
                step
                for step in audit_job["steps"]
                if step.get("name") == "Upload Code Mower audit metadata"
            )
            self.assertEqual(
                run_step["env"]["CODE_MOWER_REVIEWER_SPEND_PATH"],
                "${{ runner.temp }}/code-mower-reviewer-spend.json",
            )
            self.assertEqual(
                upload_step["env"]["CODE_MOWER_REVIEWER_SPEND_PATH"],
                "${{ runner.temp }}/code-mower-reviewer-spend.json",
            )
            self.assertIn(
                "needs.prepare.outputs.ready == 'true'",
                audit_job["if"],
            )
            self.assertIn(
                "${{ needs.prepare.outputs.head_sha }}",
                audit_job["concurrency"]["group"],
            )
            self.assertIn(
                "${{ matrix.lane.lane }}",
                audit_job["concurrency"]["group"],
            )
            self.assertFalse(audit_job["concurrency"]["cancel-in-progress"])
            self.assertEqual(
                audit_job["strategy"]["matrix"]["lane"],
                "${{ fromJSON(needs.prepare.outputs.lanes_json) }}",
            )
            select_lanes_step = next(
                step
                for step in parsed_local_cli["jobs"]["prepare"]["steps"]
                if step.get("id") == "select_lanes"
            )
            first_lane = json.loads(select_lanes_step["env"]["LOCAL_AUDIT_LANES_JSON"])[0]
            self.assertEqual(first_lane["audit_budget_usd"], "")
            self.assertEqual(first_lane["audit_max_diff_bytes"], "180000")
            self.assertEqual(first_lane["audit_max_diff_hard_limit_bytes"], "1500000")
            run_step = next(
                step
                for step in audit_job["steps"]
                if step["name"] == "Run matching local CLI audits"
            )
            self.assertEqual(run_step["id"], "run_audit")
            self.assertEqual(
                run_step["env"]["CLAUDE_AUDIT_MAX_BUDGET_USD"],
                "${{ matrix.lane.audit_budget_usd }}",
            )
            self.assertEqual(
                run_step["env"]["CODEX_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES"],
                "${{ matrix.lane.audit_max_diff_hard_limit_bytes }}",
            )
            self.assertIn("audited=false", run_step["run"])
            self.assertIn("audited=true", run_step["run"])
            self.assertIn(
                "steps.run_audit.outputs.audited == 'true'",
                upload_step["if"],
            )

            gate = output_dir.joinpath(
                ".github/workflows/code-mower-gate.yml"
            ).read_text(encoding="utf-8")
            gate_env = yaml.safe_load(gate)["env"]
            gate_lanes = json.loads(gate_env["CODE_MOWER_GATE_LANES_JSON"])
            self.assertIn("CODE_MOWER_GATE_CONTEXT: code-mower/gate", gate)
            self.assertIn("name: publish Code Mower gate status", gate)
            self.assertNotIn("name: code-mower/gate", gate)
            self.assertIn("Check out Code Mower support files", gate)
            self.assertIn('CODE_MOWER_OWNER_LABEL: "needs-owner"', gate)
            self.assertIn("codex-audit-done", gate)
            self.assertIn("claude-audit-done", gate)
            self.assertIn("builder:codex", gate)
            self.assertIn("builder:claude", gate)
            self.assertNotIn("enablePullRequestAutoMerge", gate)
            self.assertIn("CODE_MOWER_GATE_AUTOMERGE_TOKEN", gate)
            self.assertIn("secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN", gate)
            self.assertIn("secrets.DISPATCH_TOKEN", gate)
            self.assertIn('automerge_token="${CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${GH_TOKEN:-}}"', gate)
            self.assertIn('GH_TOKEN="${automerge_token}" gh pr merge', gate)
            self.assertIn("--auto --squash --match-head-commit", gate)
            self.assertIn("gh api -X POST", gate)
            self.assertIn("CODE_MOWER_AUDIT_RUN", gate)
            self.assertIn("comment_id", gate)
            self.assertIn("body_sha256", gate)
            self.assertIn("  pull_request_target:", gate)
            self.assertNotIn("  pull_request:\n", gate)
            self.assertIn("github.event_name == 'pull_request_target'", gate)
            self.assertNotIn("github.event_name == 'pull_request' &&", gate)
            self.assertIn("Clear stale Code Mower gate override", gate)
            self.assertIn("github_actions_comment_attested", gate)
            self.assertIn("github_actions_workflows", gate)
            self.assertIn("CLAUDE_AUDIT_BOT_AUTHORS: ${{ vars.CLAUDE_AUDIT_BOT_AUTHORS || '' }}", gate)
            self.assertIn("CODEX_BOT_AUTHORS: ${{ vars.CODEX_BOT_AUTHORS || '' }}", gate)
            self.assertIn(".github/workflows/local-cli-audit.yml", gate)
            self.assertIn("CODE_MOWER_GATE_OVERRIDE_LABEL", gate)
            self.assertIn("issues/${PR_NUMBER}/timeline?per_page=100", gate)
            self.assertIn("gate:override", gate)
            self.assertIn("was not owner-applied", gate)
            self.assertIn("is stale for current head", gate)
            self.assertIn("owner gate override", gate)
            self.assertIn("audit in flight", gate)
            self.assertIn("workflow_run:", gate)
            self.assertIn("pending/failure verdicts", gate)
            self.assertIn('workflows: ["Code Mower Local CLI Audits"]', gate)
            self.assertIn("github.event.workflow_run.pull_requests[0].number", gate)
            self.assertIn("WORKFLOW_RUN_HEAD_SHA", gate)
            self.assertIn("commits/${WORKFLOW_RUN_HEAD_SHA}/pulls?per_page=100", gate)
            self.assertIn("WORKFLOW_RUN_HEAD_BRANCH", gate)
            self.assertIn("--method GET", gate)
            self.assertIn('gh api "repos/${GITHUB_REPOSITORY}/pulls/${PR_NUMBER}"', gate)
            self.assertIn("export HEAD_SHA", gate)
            self.assertNotIn("HEAD_SHA: ${{ github.event.pull_request.head.sha || github.event.inputs.head_sha || github.event.workflow_run.head_sha }}", gate)
            self.assertIn("commits may have been dropped", gate)
            self.assertIn(
                "actions/runs?event=pull_request_target&status={status}&per_page=100",
                gate,
            )
            self.assertTrue(all(lane["decision_coverage"] for lane in gate_lanes))
            self.assertNotIn("__GATE_LANES_JSON__", gate)

            gate_health = output_dir.joinpath(
                ".github/workflows/code-mower-gate-health.yml"
            ).read_text(encoding="utf-8")
            gate_health_env = yaml.safe_load(gate_health)["env"]
            gate_health_lanes = json.loads(
                gate_health_env["CODE_MOWER_GATE_HEALTH_LANES_JSON"]
            )
            self.assertIn("CODE_MOWER_GATE_HEALTH_LANES_JSON", gate_health)
            self.assertIn("CODE_MOWER_GATE_HEALTH_MAX_WAIT_MINUTES", gate_health)
            self.assertIn("CODE_MOWER_GATE_HEALTH_LIVENESS_MINUTES", gate_health)
            self.assertEqual(gate_health_env["NEEDS_OWNER_LABEL"], "needs-owner")
            self.assertIn("needs-codex-audit", gate_health)
            self.assertIn("needs-claude-audit", gate_health)
            codex_health = next(
                lane for lane in gate_health_lanes if lane["author_lane"] == "codex"
            )
            self.assertEqual(
                codex_health["builder_authors"],
                "chatgpt-codex-connector[bot]",
            )
            self.assertEqual(codex_health["builder_label"], "builder:codex")
            self.assertIn("github-actions[bot]", gate_health)
            self.assertIn("CLAUDE_AUDIT_BOT_AUTHORS: ${{ vars.CLAUDE_AUDIT_BOT_AUTHORS || '' }}", gate_health)
            self.assertIn("CODEX_BOT_AUTHORS: ${{ vars.CODEX_BOT_AUTHORS || '' }}", gate_health)
            self.assertIn("tools/code_mower gate-health", gate_health)
            self.assertIn("CODE_MOWER_GATE_HEALTH_RUNNER_TOKEN", gate_health)
            self.assertIn("github_actions_workflows", gate_health)
            self.assertNotIn("__GATE_HEALTH", gate_health)

            gitar = output_dir.joinpath(
                ".github/workflows/gitar-audit-labeler.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("tools/code_mower saas-reviewer-labeler --adapter", gitar)
            self.assertIn("REVIEWER_ADAPTER: gitar", gitar)
            self.assertIn("gitar-bot[bot]", gitar)
            self.assertIn("GITAR_AUDIT_LABEL_TOKEN", gitar)
            self.assertIn("GITAR_BOT_AUTHORS", gitar)
            self.assertNotIn("github.event.inputs.adapter", gitar)
            self.assertNotIn("github.event.comment.user.type == 'Bot'", gitar)
            self.assertTrue(
                any(
                    "github-actions[bot] requires an explicit *_BOT_AUTHORS" in warning
                    for warning in plan.data["warnings"]
                )
            )

    def test_init_apply_copies_relative_external_adoption_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            control_repo = root / "control-repo"
            target_repo = root / "target-repo"
            control_repo.mkdir()
            target_repo.mkdir()
            config_path = control_repo / "code-mower.yml"
            config_path.write_text(
                (ROOT / "src/code_mower/templates/code-mower.example.yml")
                .read_text(encoding="utf-8")
                .replace("owner/example", "acme/widget")
                .replace("TODO_OWNER_LOGIN", "alice"),
                encoding="utf-8",
            )
            config_arg = "../control-repo/code-mower.yml"
            original_cwd = Path.cwd()

            try:
                os.chdir(target_repo)
                config = code_mower_config.load_config(Path(config_arg))
                for package_mode in (True, False):
                    with self.subTest(package_mode=package_mode):
                        output_dir = (
                            target_repo / f".code-mower.generated-{package_mode}"
                        )
                        plan = code_mower_init.render_init_plan(
                            config,
                            config_path=config_arg,
                            package_mode=package_mode,
                            package_command="code-mower",
                        )
                        adoption_entry = next(
                            entry
                            for entry in plan.data["generated_files"]
                            if entry["path"] == "code-mower.yml"
                        )
                        self.assertIn("copy_from_path", adoption_entry)
                        self.assertNotIn("copy_from", adoption_entry)

                        result = code_mower_init.apply_init_plan(
                            plan,
                            output_dir,
                            source_root=target_repo,
                        )

                        generated_config = output_dir / "code-mower.yml"
                        self.assertNotIn(
                            str(generated_config),
                            result["placeholder_files"],
                        )
                        generated_text = generated_config.read_text(
                            encoding="utf-8"
                        )
                        self.assertIn("slug: acme/widget", generated_text)
                        self.assertIn("owner_login: alice", generated_text)
            finally:
                os.chdir(original_cwd)

    def test_generated_smoke_tests_do_not_write_python_bytecode(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "code-mower"
            fake_bin.write_text(
                "#!/usr/bin/env bash\nexit 0\n",
                encoding="utf-8",
            )
            fake_bin.chmod(0o755)
            output_dir = root / ".code-mower.generated"
            plan = code_mower_init.render_init_plan(
                code_mower_config.load_config(config_path),
                package_mode=True,
                package_command=str(fake_bin),
            )
            smoke_text = "\n".join(plan.data["smoke_tests"])
            self.assertIn("compile(path.read_text", smoke_text)
            self.assertNotIn("python3 -m py_compile", smoke_text)

            code_mower_init.apply_init_plan(plan, output_dir)
            subprocess.run(
                ["bash", str(output_dir / "smoke-tests.sh")],
                check=True,
                cwd=output_dir,
                text=True,
            )

            bytecode_dirs = [
                path
                for path in output_dir.rglob("__pycache__")
                if path.is_dir()
            ]
            self.assertEqual(bytecode_dirs, [])

    def test_init_warns_for_agent_pr_builder_identity_mismatches(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        config = copy.deepcopy(code_mower_config.load_config(config_path))
        config["builder_identity"]["labels"]["builder:grok-alt"] = "grok-bot"
        config["builder_identity"]["branch_prefixes"]["cursr/"] = "grok-boot"
        config["builder_identity"]["fix_round_mentions"]["grok-boot"] = "@cursor"

        plan = code_mower_init.render_init_plan(
            config,
            package_mode=True,
            package_command="code-mower",
        )

        warnings = "\n".join(plan.data["warnings"])
        self.assertIn("maps multiple builder labels", warnings)
        self.assertIn("lane 'grok-boot' has no matching builder label", warnings)

    def test_init_apply_generates_owner_surface_templates(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        config = dict(code_mower_config.load_config(config_path))
        config["owner_surface"] = {
            "owner_login": "example-maintainer",
            "needs_owner_label": "needs-maintainer",
            "owner_decision_label": "owner-decision",
            "owner_sitting_label": "owner-sitting",
            "gate_override_label": "gate:override",
            "status_issue": "6",
            "weekly_cron": "15 12 * * 1",
            "gate_health_cron": "*/15 * * * *",
            "gate_health_max_wait_minutes": "45",
            "gate_health_liveness_minutes": "60",
            "local_audit_runner_label": "sample-app-audit",
            "ready_label": "tier:R",
            "phase_labels": ["phase:0", "phase:1"],
            "reviewer_spend_path": ".code-mower/reviewer-spend.json",
            "reviewer_value_report_path": ".code-mower/reviewer-value-report.md",
        }
        plan = code_mower_init.render_init_plan(
            config,
            package_mode=True,
            package_command="code-mower",
        )

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / ".code-mower.generated"
            result = code_mower_init.apply_init_plan(plan, output_dir)
            generated = {
                ".github/workflows/code-mower-gate-health.yml",
                ".github/workflows/needs-owner-notify.yml",
                ".github/workflows/weekly-status.yml",
                "tools/status_report.py",
            }
            written = {
                str(Path(path).relative_to(output_dir))
                for path in result["written_files"]
                if Path(path).is_relative_to(output_dir)
            }
            placeholder_files = {
                str(Path(path).relative_to(output_dir))
                for path in result["placeholder_files"]
                if Path(path).is_relative_to(output_dir)
            }
            self.assertTrue(generated.issubset(written))
            self.assertTrue(generated.isdisjoint(placeholder_files))
            self.assertIn("needs-maintainer", plan.data["labels"])
            self.assertIn("owner-decision", plan.data["labels"])
            self.assertIn("owner-sitting", plan.data["labels"])
            self.assertIn("gate:override", plan.data["labels"])

            notify = output_dir.joinpath(
                ".github/workflows/needs-owner-notify.yml"
            ).read_text(encoding="utf-8")
            parsed_notify = yaml.safe_load(notify)
            self.assertIn('NEEDS_OWNER_LABEL: "needs-maintainer"', notify)
            self.assertIn('OWNER_DECISION_LABEL: "owner-decision"', notify)
            self.assertIn('OWNER_SITTING_LABEL: "owner-sitting"', notify)
            self.assertIn('OWNER_LOGIN: "example-maintainer"', notify)
            self.assertIn(
                "OWNER_LOGIN_OVERRIDE: ${{ vars.CODE_MOWER_OWNER_LOGIN || '' }}",
                notify,
            )
            self.assertIn('owner_login="${OWNER_LOGIN_OVERRIDE:-${OWNER_LOGIN}}"', notify)
            self.assertEqual(parsed_notify["env"]["NEEDS_OWNER_LABEL"], "needs-maintainer")
            self.assertEqual(parsed_notify["env"]["OWNER_DECISION_LABEL"], "owner-decision")
            self.assertEqual(parsed_notify["env"]["OWNER_SITTING_LABEL"], "owner-sitting")
            self.assertEqual(parsed_notify["env"]["GATE_OVERRIDE_LABEL"], "gate:override")
            notify_step = parsed_notify["jobs"]["notify"]["steps"][0]
            self.assertEqual(
                notify_step["if"],
                "github.event.label.name == env.NEEDS_OWNER_LABEL || "
                "github.event.label.name == env.OWNER_DECISION_LABEL || "
                "github.event.label.name == env.OWNER_SITTING_LABEL || "
                "github.event.label.name == env.GATE_OVERRIDE_LABEL",
            )
            self.assertNotIn("github.event.label.name == 'needs-maintainer'", notify)
            self.assertNotIn("github.event.label.name == 'gate:override'", notify)
            self.assertIn(
                'gh api -X POST "repos/${REPO}/issues/${NUM}/assignees"',
                notify,
            )
            self.assertIn(
                'gh api -X POST "repos/${REPO}/issues/${NUM}/comments"',
                notify,
            )
            self.assertNotIn('gh api -X PATCH "repos/${REPO}/issues/${NUM}"', notify)
            self.assertNotIn("gh issue comment", notify)
            self.assertIn("Options, Recommendation, and Existing decision touched", notify)
            self.assertIn("orchestration lane may resolve it here", notify)
            self.assertNotIn("__NEEDS_OWNER_LABEL__", notify)
            self.assertNotIn("{% raw %}", notify)

            weekly = output_dir.joinpath(
                ".github/workflows/weekly-status.yml"
            ).read_text(encoding="utf-8")
            self.assertIn('cron: "15 12 * * 1"', weekly)
            self.assertIn('STATUS_ISSUE: "6"', weekly)
            self.assertIn('NEEDS_OWNER_LABEL: "needs-maintainer"', weekly)
            self.assertIn('OWNER_DECISION_LABEL: "owner-decision"', weekly)
            self.assertIn('OWNER_SITTING_LABEL: "owner-sitting"', weekly)
            self.assertIn('PHASE_LABELS: "phase:0,phase:1"', weekly)
            self.assertIn("python3 tools/status_report.py", weekly)
            self.assertIn(
                "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                weekly,
            )
            self.assertIn(
                "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
                weekly,
            )
            self.assertNotIn("actions/checkout@v6", weekly)
            self.assertNotIn("actions/setup-python@v6", weekly)
            self.assertNotIn('STATUS_ISSUE: "TODO_STATUS_ISSUE"', weekly)
            self.assertNotIn("{% raw %}", weekly)

            gate_health = output_dir.joinpath(
                ".github/workflows/code-mower-gate-health.yml"
            ).read_text(encoding="utf-8")
            self.assertIn('NEEDS_OWNER_LABEL: "needs-maintainer"', gate_health)
            self.assertIn('OWNER_LOGIN: "example-maintainer"', gate_health)
            self.assertIn(
                "OWNER_LOGIN_OVERRIDE: ${{ vars.CODE_MOWER_OWNER_LOGIN || '' }}",
                gate_health,
            )
            self.assertIn(
                'owner_login="${OWNER_LOGIN_OVERRIDE:-${OWNER_LOGIN}}"',
                gate_health,
            )
            self.assertIn('STATUS_ISSUE: "6"', gate_health)
            self.assertIn('cron: "*/15 * * * *"', gate_health)
            self.assertIn('CODE_MOWER_GATE_HEALTH_MAX_WAIT_MINUTES: ${{ github.event.inputs.max_wait_minutes || \'45\' }}', gate_health)
            self.assertIn('CODE_MOWER_GATE_HEALTH_LIVENESS_MINUTES: ${{ github.event.inputs.liveness_minutes || \'60\' }}', gate_health)
            self.assertIn('CODE_MOWER_LOCAL_AUDIT_RUNNER_LABEL: "sample-app-audit"', gate_health)
            self.assertIn("tools/code_mower gate-health", gate_health)
            self.assertIn("needs-codex-audit", gate_health)
            self.assertIn("github-actions[bot]", gate_health)
            self.assertIn("CLAUDE_AUDIT_BOT_AUTHORS: ${{ vars.CLAUDE_AUDIT_BOT_AUTHORS || '' }}", gate_health)
            self.assertNotIn("__GATE_HEALTH", gate_health)

            gate = output_dir.joinpath(
                ".github/workflows/code-mower-gate.yml"
            ).read_text(encoding="utf-8")
            self.assertIn('CODE_MOWER_OWNER_LABEL: "needs-maintainer"', gate)
            self.assertIn('CODE_MOWER_OWNER_SITTING_LABEL: "owner-sitting"', gate)
            self.assertIn('CODE_MOWER_OWNER_LOGIN: "example-maintainer"', gate)
            self.assertIn('CODE_MOWER_GATE_OVERRIDE_LABEL: "gate:override"', gate)
            self.assertIn('CODE_MOWER_DECISION_AUTHORITIES: "example-maintainer"', gate)
            self.assertNotIn("permission=admin", gate)
            self.assertIn("override_actor != override_owner", gate)
            self.assertIn("Clear stale Code Mower gate override", gate)
            self.assertIn("CODE_MOWER_GATE_OVERRIDE_CLEAR_FAILED=true", gate)
            self.assertNotIn('CODE_MOWER_OWNER_LABEL: "needs-owner"', gate)
            codex_labeler = output_dir.joinpath(
                ".github/workflows/codex-audit-labeler.yml"
            ).read_text(encoding="utf-8")
            self.assertIn(
                'CODE_MOWER_DECISION_AUTHORITIES: "example-maintainer"',
                codex_labeler,
            )

            config["owner_surface"]["needs_owner_label"] = "needs: jeff # owner"
            special_plan = code_mower_init.render_init_plan(
                config,
                package_mode=True,
                package_command="code-mower",
            )
            special_output_dir = Path(tmp) / ".code-mower.generated-special"
            code_mower_init.apply_init_plan(special_plan, special_output_dir)
            special_gate = special_output_dir.joinpath(
                ".github/workflows/code-mower-gate.yml"
            ).read_text(encoding="utf-8")
            parsed_gate = yaml.safe_load(special_gate)
            self.assertEqual(
                parsed_gate["env"]["CODE_MOWER_OWNER_LABEL"],
                "needs: jeff # owner",
            )
            self.assertEqual(
                parsed_gate["env"]["CODE_MOWER_OWNER_SITTING_LABEL"],
                "owner-sitting",
            )
            self.assertEqual(
                parsed_gate["env"]["CODE_MOWER_OWNER_LOGIN"],
                "example-maintainer",
            )
            self.assertEqual(
                parsed_gate["env"]["CODE_MOWER_GATE_OVERRIDE_LABEL"],
                "gate:override",
            )
            special_notify = special_output_dir.joinpath(
                ".github/workflows/needs-owner-notify.yml"
            ).read_text(encoding="utf-8")
            parsed_special_notify = yaml.safe_load(special_notify)
            self.assertEqual(
                parsed_special_notify["env"]["NEEDS_OWNER_LABEL"],
                "needs: jeff # owner",
            )
            self.assertEqual(
                parsed_special_notify["env"]["OWNER_DECISION_LABEL"],
                "owner-decision",
            )
            self.assertEqual(
                parsed_special_notify["env"]["OWNER_SITTING_LABEL"],
                "owner-sitting",
            )
            self.assertEqual(
                parsed_special_notify["jobs"]["notify"]["steps"][0]["if"],
                "github.event.label.name == env.NEEDS_OWNER_LABEL || "
                "github.event.label.name == env.OWNER_DECISION_LABEL || "
                "github.event.label.name == env.OWNER_SITTING_LABEL || "
                "github.event.label.name == env.GATE_OVERRIDE_LABEL",
            )

            config["owner_surface"]["gate_override_label"] = ""
            disabled_override_plan = code_mower_init.render_init_plan(
                config,
                package_mode=True,
                package_command="code-mower",
            )
            self.assertNotIn("gate:override", disabled_override_plan.data["labels"])
            disabled_override_output_dir = (
                Path(tmp) / ".code-mower.generated-disabled-override"
            )
            code_mower_init.apply_init_plan(
                disabled_override_plan,
                disabled_override_output_dir,
            )
            disabled_override_gate = disabled_override_output_dir.joinpath(
                ".github/workflows/code-mower-gate.yml"
            ).read_text(encoding="utf-8")
            parsed_disabled_override_gate = yaml.safe_load(disabled_override_gate)
            self.assertEqual(
                parsed_disabled_override_gate["env"]["CODE_MOWER_GATE_OVERRIDE_LABEL"],
                "",
            )

            disabled_override_notify = disabled_override_output_dir.joinpath(
                ".github/workflows/needs-owner-notify.yml"
            ).read_text(encoding="utf-8")
            parsed_disabled_override_notify = yaml.safe_load(disabled_override_notify)
            self.assertEqual(
                parsed_disabled_override_notify["env"]["GATE_OVERRIDE_LABEL"],
                "",
            )
            self.assertEqual(
                parsed_disabled_override_notify["jobs"]["notify"]["steps"][0]["if"],
                "github.event.label.name == env.NEEDS_OWNER_LABEL || "
                "github.event.label.name == env.OWNER_DECISION_LABEL || "
                "github.event.label.name == env.OWNER_SITTING_LABEL || "
                "github.event.label.name == env.GATE_OVERRIDE_LABEL",
            )

            status_report = output_dir.joinpath("tools/status_report.py")
            self.assertTrue(status_report.stat().st_mode & 0o111)
            self.assertIn(
                "metadata only",
                status_report.read_text(encoding="utf-8"),
            )
            subprocess.run(
                [sys.executable, "-m", "py_compile", str(status_report)],
                check=True,
                text=True,
            )

    def test_init_renders_valid_decision_authorities_in_workflow_env(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        config = dict(code_mower_config.load_config(config_path))
        config["owner_surface"] = {"owner_login": "owner"}
        config["decisions"] = {
            "authorities": [
                "valid-maintainer",
                "ci-bot[bot]",
            ],
        }
        plan = code_mower_init.render_init_plan(
            config,
            package_mode=True,
            package_command="code-mower",
        )
        expected = "owner,valid-maintainer,ci-bot[bot]"

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / ".code-mower.generated"
            code_mower_init.apply_init_plan(plan, output_dir)
            gate = output_dir.joinpath(
                ".github/workflows/code-mower-gate.yml"
            ).read_text(encoding="utf-8")
            codex_labeler = output_dir.joinpath(
                ".github/workflows/codex-audit-labeler.yml"
            ).read_text(encoding="utf-8")

        self.assertEqual(
            yaml.safe_load(gate)["env"]["CODE_MOWER_DECISION_AUTHORITIES"],
            expected,
        )
        self.assertEqual(
            yaml.safe_load(codex_labeler)["env"]["CODE_MOWER_DECISION_AUTHORITIES"],
            expected,
        )

    def test_safe_gh_comment_reports_gh_streams_on_failure(self) -> None:
        module_path = ROOT / "src/code_mower/templates/product-support/safe_gh_comment.py"
        spec = importlib.util.spec_from_file_location("safe_gh_comment_template", module_path)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        exc = subprocess.CalledProcessError(
            1,
            ["gh", "api"],
            output="response body\n",
            stderr="permission denied\n",
        )

        formatted = module._format_error(exc)
        self.assertIn("error: Command '['gh', 'api']' returned non-zero exit status 1.", formatted)
        self.assertIn("stderr:\npermission denied", formatted)
        self.assertIn("stdout:\nresponse body", formatted)

    def test_gate_health_skips_runner_check_without_local_cli_lanes(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        config = copy.deepcopy(code_mower_config.load_config(config_path))
        config["profiles"]["hosted-only-audit"] = {
            "description": "Hosted audit lane without a local runner.",
            "lanes": ["gitar"],
        }
        plan = code_mower_init.render_init_plan(
            config,
            profile_id="hosted-only-audit",
            package_mode=True,
            package_command="code-mower",
        )
        self.assertNotIn(
            "CODE_MOWER_GATE_HEALTH_RUNNER_TOKEN",
            plan.data["required_secrets"],
        )
        gate_health_entry = next(
            entry
            for entry in plan.data["generated_files"]
            if entry["path"] == ".github/workflows/code-mower-gate-health.yml"
        )
        self.assertEqual(gate_health_entry["local_audit_runner_label"], "")

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / ".code-mower.generated"
            code_mower_init.apply_init_plan(plan, output_dir)
            gate_health = output_dir.joinpath(
                ".github/workflows/code-mower-gate-health.yml"
            ).read_text(encoding="utf-8")

        self.assertIn('CODE_MOWER_LOCAL_AUDIT_RUNNER_LABEL: ""', gate_health)
        self.assertIn("needs-gitar-audit", gate_health)

    def test_gate_health_defaults_to_hourly_schedule(self) -> None:
        # Each run bills a full hosted minute on private repos, so the default
        # stays hourly; owners opt into faster alerting explicitly.
        self.assertEqual(
            code_mower_init.OWNER_SURFACE_DEFAULTS["gate_health_cron"],
            "7 * * * *",
        )
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        config = copy.deepcopy(code_mower_config.load_config(config_path))
        self.assertEqual(
            config["owner_surface"]["gate_health_cron"],
            code_mower_init.OWNER_SURFACE_DEFAULTS["gate_health_cron"],
        )
        del config["owner_surface"]["gate_health_cron"]
        plan = code_mower_init.render_init_plan(
            config,
            package_mode=True,
            package_command="code-mower",
        )
        gate_health_entry = next(
            entry
            for entry in plan.data["generated_files"]
            if entry["path"] == ".github/workflows/code-mower-gate-health.yml"
        )
        self.assertEqual(gate_health_entry["gate_health_cron"], "7 * * * *")

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / ".code-mower.generated"
            code_mower_init.apply_init_plan(plan, output_dir)
            gate_health = output_dir.joinpath(
                ".github/workflows/code-mower-gate-health.yml"
            ).read_text(encoding="utf-8")

        self.assertIn('cron: "7 * * * *"', gate_health)
        self.assertNotIn("*/15", gate_health)

    def test_status_report_template_summarizes_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_gh = root / "gh"
            fake_gh.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
cmd="$1 $2"
state=""
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--state" ]; then state="$2"; fi
  shift || true
done
if [ "$cmd" = "issue list" ] && [ "$state" = "open" ]; then
  printf '%s\\n' '[{"number":1,"title":"Raw needs owner","labels":[{"name":"needs-maintainer"},{"name":"phase:0"}],"assignees":[]},{"number":2,"title":"Ready","labels":[{"name":"tier:R"},{"name":"phase:0"}],"assignees":[]},{"number":5,"title":"Owner sitting","labels":[{"name":"owner-sitting"},{"name":"tier:R"},{"name":"phase:0"}],"assignees":[]},{"number":7,"title":"Owner decision","labels":[{"name":"needs-maintainer"},{"name":"owner-decision"},{"name":"phase:0"}],"assignees":[]}]'
elif [ "$cmd" = "issue list" ] && [ "$state" = "closed" ]; then
  printf '%s\\n' '[{"number":4,"title":"Done","labels":[{"name":"phase:0"}],"closedAt":"2099-01-01T00:00:00Z","assignees":[]}]'
elif [ "$cmd" = "pr list" ] && [ "$state" = "open" ]; then
  printf '%s\\n' '[{"number":3,"title":"Builder PR","labels":[{"name":"builder:codex"},{"name":"needs-codex-audit"},{"name":"needs-maintainer"}],"author":{"login":"builder"},"isDraft":false},{"number":6,"title":"Owner sitting PR","labels":[{"name":"builder:claude"},{"name":"owner-sitting"}],"author":{"login":"builder"},"isDraft":false},{"number":8,"title":"Owner decision PR","labels":[{"name":"builder:claude"},{"name":"needs-maintainer"},{"name":"owner-decision"}],"author":{"login":"builder"},"isDraft":false}]'
elif [ "$cmd" = "pr list" ] && [ "$state" = "merged" ]; then
  printf '%s\\n' '[]'
else
  printf '%s\\n' '[]'
fi
""",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            spend_dir = root / ".code-mower"
            spend_dir.mkdir()
            (spend_dir / "reviewer-spend.json").write_text(
                json.dumps(
                    {
                        "runs": [
                            {
                                "lane": "codex",
                                "wall_seconds": 12,
                                "tokens": {"total": 34},
                                "cost_usd": 0.056,
                                "verdict": "pass",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src/code_mower/templates/product-support/status_report.py"),
                ],
                cwd=root,
                env={
                    **os.environ,
                    "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                    "REPO": "owner/repo",
                    "NEEDS_OWNER_LABEL": "needs-maintainer",
                    "OWNER_DECISION_LABEL": "owner-decision",
                    "OWNER_SITTING_LABEL": "owner-sitting",
                    "READY_LABEL": "tier:R",
                    "PHASE_LABELS": "phase:0",
                },
                text=True,
                capture_output=True,
                check=True,
            )

        self.assertIn("## Needs Owner (needs-maintainer)", completed.stdout)
        self.assertIn("`owner-decision` decisions that survived triage", completed.stdout)
        self.assertIn("`owner-sitting` physical-step sittings", completed.stdout)
        owner_section = completed.stdout.split("## Needs Owner", 1)[1].split(
            "## Open PRs",
            1,
        )[0]
        self.assertNotIn("- issue #1 Raw needs owner", owner_section)
        self.assertIn("- issue #5 Owner sitting", owner_section)
        self.assertIn("- issue #7 Owner decision", owner_section)
        self.assertNotIn("- PR #3 Builder PR", owner_section)
        self.assertIn("- PR #6 Owner sitting PR", owner_section)
        self.assertIn("- PR #8 Owner decision PR", owner_section)
        open_pr_section = completed.stdout.split("## Open PRs", 1)[1].split(
            "## Merged In The Last 7 Days",
            1,
        )[0]
        self.assertIn("- #3 Builder PR", open_pr_section)
        ready_section = completed.stdout.split("## Ready Queue", 1)[1].split("## Reviewer Spend", 1)[0]
        self.assertIn("- issue #2 Ready", ready_section)
        self.assertNotIn("Raw needs owner", ready_section)
        self.assertNotIn("Owner decision", ready_section)
        self.assertNotIn("Owner sitting", ready_section)
        self.assertIn("codex:pending", completed.stdout)
        self.assertIn("| codex | 1 | 12 | 34 | 0.0560 | pass |", completed.stdout)
        self.assertNotIn("body", completed.stdout.lower())

    def test_init_add_repo_records_sibling_repo_targets(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        config, added_repos = code_mower_init.config_with_added_repositories(
            code_mower_config.load_config(config_path),
            ("owner/sibling-one", "owner/sibling-two"),
        )
        plan = code_mower_init.render_init_plan(
            config,
            package_mode=True,
            package_command="code-mower",
            add_repositories=added_repos,
        )

        self.assertEqual(added_repos, ("owner/sibling-one", "owner/sibling-two"))
        self.assertIn("owner/sibling-one", plan.text)
        self.assertIn("Additional repository targets from --add-repo", plan.text)
        self.assertTrue(
            any(
                "--add-repo owner/sibling-one" in test
                for test in plan.data["smoke_tests"]
            )
        )
        self.assertEqual(
            plan.data["additional_repositories"],
            ["owner/sibling-one", "owner/sibling-two"],
        )
        self.assertIn(
            "owner/sibling-two",
            [repo["slug"] for repo in plan.data["repositories"]],
        )

    def test_init_add_repo_rejects_non_owner_repo_slug(self) -> None:
        with self.assertRaisesRegex(
            code_mower_config.ConfigError,
            "OWNER/REPO",
        ):
            code_mower_init.config_with_added_repositories(
                {"repositories": []},
                ("not/a/slug",),
            )

    def test_init_apply_generates_devin_bridge_labeler_and_stale_workflow(self) -> None:
        devin_config = {
            "version": 1,
            "project": {
                "name": "devin-generated-workflow-test",
                "state_dir": "~/.cache/code-mower",
            },
            "repositories": [{"slug": "owner/repo", "default_branch": "main"}],
            "lanes": {
                "devin": {
                    "type": "audit",
                    "driver": "hosted_bridge",
                    "provider": "devin",
                    # Informational hosted review still needs label lifecycle hygiene.
                    "product": "devin",
                    "transport": "devin_api_v3",
                    "merge_authority": False,
                    "trigger_policy": "manual",
                    "labels": {
                        "needs": "needs-devin-audit",
                        "done": "devin-audit-done",
                        "blocked": "devin-audit-blocked",
                    },
                    "token_env": ["DEVIN_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"],
                    "review_hygiene": {
                        "workflow": ".github/workflows/devin-clear-stale.yml",
                        "token_env": "GITHUB_TOKEN",
                    },
                }
            },
            "profiles": {
                "recommended": {
                    "description": "Devin generated workflow test",
                    "lanes": ["devin"],
                }
            },
        }
        plan = code_mower_init.render_init_plan(
            devin_config,
            package_mode=True,
            package_command="code-mower",
        )

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / ".code-mower.generated-devin"
            result = code_mower_init.apply_init_plan(plan, output_dir)
            placeholder_files = {
                str(Path(path).relative_to(output_dir))
                for path in result["placeholder_files"]
                if Path(path).is_relative_to(output_dir)
            }
            expected = {
                ".github/workflows/devin-audit-bridge.yml",
                ".github/workflows/devin-audit-labeler.yml",
                ".github/workflows/devin-clear-stale.yml",
            }
            self.assertTrue(expected.isdisjoint(placeholder_files))

            bridge = output_dir.joinpath(
                ".github/workflows/devin-audit-bridge.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("gh issue edit", bridge)
            self.assertIn("needs-devin-audit", bridge)
            self.assertIn("DEVIN_AUDIT_LABEL_TOKEN", bridge)

            labeler = output_dir.joinpath(
                ".github/workflows/devin-audit-labeler.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("tools/code_mower trailer-comment-labeler --lane", labeler)
            self.assertIn("TRAILER_LANE: devin", labeler)
            self.assertIn("devin-ai-integration[bot]", labeler)
            self.assertNotIn("devin-audit-bot[bot]", labeler)
            self.assertIn("DEVIN_AUDIT_LABEL_TOKEN", labeler)
            self.assertIn("DEVIN_BOT_AUTHORS", labeler)
            self.assertIn("CODE_MOWER_GITHUB_ACTIONS_WORKFLOWS", labeler)
            self.assertNotIn("__GITHUB_ACTIONS_WORKFLOWS__", labeler)
            self.assertNotIn("github.event.inputs.lane", labeler)
            self.assertNotIn("github.event.comment.user.type == 'Bot'", labeler)

            stale = output_dir.joinpath(
                ".github/workflows/devin-clear-stale.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("tools/code_mower clear-stale", stale)
            self.assertIn('default: "devin"', stale)

    def test_shipped_saas_event_lanes_have_bot_authors(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        cfg = code_mower_config.load_config(config_path)
        for lane_id, lane in cfg["lanes"].items():
            if lane.get("driver") != "saas_event":
                continue
            provider_config = lane.get("provider_config")
            self.assertIsInstance(provider_config, dict, lane_id)
            self.assertTrue(provider_config.get("bot_authors"), lane_id)

    def test_init_apply_generates_product_support_wrappers(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        plan = code_mower_init.render_init_plan(
            code_mower_config.load_config(config_path),
            package_mode=True,
            package_command="code-mower",
        )

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / ".code-mower.generated"
            result = code_mower_init.apply_init_plan(plan, output_dir)

            generated = {
                "reviewer-value-report.example.md",
                "tools/code_mower",
                "tools/code_mower_standalone_shadow.sh",
                "tools/code_mower_standalone_pin.env",
                "tools/run_codex_audit_pr.sh",
                "tools/run_claude_audit_pr.sh",
                "tools/run_devin_cli_audit_pr.sh",
                "tools/audit_labeler_lib.py",
                "tools/safe_gh_comment.py",
                "tools/status_report.py",
            }
            retired = {
                "tools/decisions.py",
                "tools/p2_cap.py",
                "tools/p2_graduation.py",
                "tools/p2_gate_bridge.py",
            }
            written = {
                str(Path(path).relative_to(output_dir))
                for path in result["written_files"]
                if Path(path).is_relative_to(output_dir)
            }
            self.assertTrue(generated.issubset(written))
            self.assertTrue(retired.isdisjoint(written))
            placeholder_files = {
                str(Path(path).relative_to(output_dir))
                for path in result["placeholder_files"]
                if Path(path).is_relative_to(output_dir)
            }
            self.assertTrue(generated.isdisjoint(placeholder_files))
            non_executable_generated = {
                "reviewer-value-report.example.md",
                "tools/audit_labeler_lib.py",
                "tools/code_mower_standalone_pin.env",
            }
            for rel_path in generated - non_executable_generated:
                self.assertTrue(output_dir.joinpath(rel_path).stat().st_mode & 0o111, rel_path)
            self.assertIn(
                "CODE_MOWER_STANDALONE_REF",
                output_dir.joinpath("tools/code_mower_standalone_pin.env").read_text(
                    encoding="utf-8"
                ),
            )
            self.assertIn(
                "Code Mower Reviewer Value Report",
                output_dir.joinpath("reviewer-value-report.example.md").read_text(
                    encoding="utf-8"
                ),
            )
            package_helper = ROOT / "src/code_mower/audit_labeler_lib.py"
            self.assertTrue(package_helper.is_file())
            self.assertEqual(
                output_dir.joinpath("tools/audit_labeler_lib.py").read_text(
                    encoding="utf-8"
                ),
                package_helper.read_text(encoding="utf-8"),
            )
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "py_compile",
                    str(output_dir / "tools/audit_labeler_lib.py"),
                ],
                check=True,
                text=True,
            )

            devin_config = {
                "version": 1,
                "project": {
                    "name": "devin-stale-test",
                    "state_dir": "~/.cache/code-mower",
                },
                "repositories": [{"slug": "owner/repo", "default_branch": "main"}],
                "lanes": {
                    "devin": {
                        "type": "audit",
                        "driver": "hosted_bridge",
                        "provider": "devin",
                        # Informational hosted review still exercises stale-label hygiene.
                        "product": "devin",
                        "transport": "devin_api_v3",
                        "merge_authority": False,
                        "trigger_policy": "manual",
                        "labels": {
                            "needs": "needs-devin-audit",
                            "done": "devin-audit-done",
                            "blocked": "devin-audit-blocked",
                        },
                        "token_env": ["DEVIN_AUDIT_LABEL_TOKEN", "GITHUB_TOKEN"],
                        "review_hygiene": {
                            "workflow": ".github/workflows/devin-clear-stale.yml",
                            "token_env": "GITHUB_TOKEN",
                        },
                    }
                },
                "profiles": {
                    "recommended": {
                        "description": "Devin stale workflow test",
                        "lanes": ["devin"],
                    }
                },
            }
            stale_plan = code_mower_init.render_init_plan(
                devin_config,
                package_mode=True,
                package_command="code-mower",
            )
            stale_generated = Path(tmp) / ".code-mower.generated-devin-stale"
            stale_apply = code_mower_init.apply_init_plan(stale_plan, stale_generated)
            stale_workflow = stale_generated / ".github/workflows/devin-clear-stale.yml"
            self.assertIn(str(stale_workflow), stale_apply["written_files"])
            self.assertNotIn(str(stale_workflow), stale_apply["placeholder_files"])
            stale_text = stale_workflow.read_text(encoding="utf-8")
            self.assertIn("name: Code Mower Devin Clear Stale Audits", stale_text)
            self.assertIn("tools/code_mower clear-stale", stale_text)
            self.assertIn("--dispatch-workflow", stale_text)
            self.assertIn("github.event.pull_request.head.sha", stale_text)
            self.assertIn("code-mower-clear-stale-devin-${{", stale_text)
            self.assertIn("cancel-in-progress: true", stale_text)
            self.assertIn("No PR/head SHA available for stale-label cleanup", stale_text)
            self.assertIn('default: "devin"', stale_text)
            self.assertIn("github.event.inputs.lane || 'devin'", stale_text)
            self.assertNotIn("{% raw %}", stale_text)
            self.assertNotIn("{% endraw %}", stale_text)

            custom_config = {
                **devin_config,
                "lanes": {
                    "custom": {
                        **devin_config["lanes"]["devin"],
                        "review_hygiene": {
                            "workflow": ".github/workflows/custom-clear-stale.yml",
                            "token_env": "GITHUB_TOKEN",
                        },
                    }
                },
                "profiles": {
                    "recommended": {
                        "description": "Custom stale workflow test",
                        "lanes": ["custom"],
                    }
                },
            }
            custom_plan = code_mower_init.render_init_plan(
                custom_config,
                package_mode=True,
                package_command="code-mower",
            )
            custom_generated = Path(tmp) / ".code-mower.generated-custom-stale"
            code_mower_init.apply_init_plan(custom_plan, custom_generated)
            custom_text = (
                custom_generated / ".github/workflows/custom-clear-stale.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("name: Code Mower Custom Clear Stale Audits", custom_text)
            self.assertIn('default: "custom"', custom_text)
            self.assertIn("github.event.inputs.lane || 'custom'", custom_text)
            self.assertIn("code-mower-clear-stale-custom-${{", custom_text)
            self.assertNotIn("{% raw %}", custom_text)

            disabled_hygiene_config = {
                **devin_config,
                "lanes": {
                    "manual_review": {
                        **{
                            key: value for key, value in devin_config["lanes"]["devin"].items()
                            if key not in {"product", "transport", "capabilities"}
                        },
                        "driver": "manual",
                        "provider": "manual-reviewer",
                        "merge_authority": False,
                        "review_hygiene": {},
                    }
                },
                "profiles": {
                    "recommended": {
                        "description": "Disabled stale workflow test",
                        "lanes": ["manual_review"],
                    }
                },
            }
            self.assertEqual(code_mower_config.validate_config(disabled_hygiene_config), [])
            disabled_plan = code_mower_init.render_init_plan(
                disabled_hygiene_config,
                package_mode=True,
                package_command="code-mower",
            )
            disabled_paths = {
                item["path"] for item in disabled_plan.data["generated_files"]
            }
            self.assertNotIn(".github/workflows/devin-clear-stale.yml", disabled_paths)

            result = subprocess.run(
                [str(output_dir / "tools/code_mower"), "--version"],
                cwd=output_dir,
                env={
                    "PATH": os.defpath,
                    "HOME": os.environ.get("HOME", ""),
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("replace the placeholder", result.stderr)
            source_root = Path(tmp) / "stale-product-repo"
            source_root.joinpath("tools").mkdir(parents=True)
            source_root.joinpath("tools/code_mower").write_text("stale local wrapper\n", encoding="utf-8")
            stale_output = Path(tmp) / ".code-mower.generated-stale-source"
            stale_result = code_mower_init.apply_init_plan(
                plan,
                stale_output,
                source_root=source_root,
            )
            self.assertIn(str(stale_output / "tools/code_mower"), stale_result["written_files"])
            self.assertNotEqual(
                stale_output.joinpath("tools/code_mower").read_text(encoding="utf-8"),
                "stale local wrapper\n",
            )
            removed_mirror_completed = subprocess.run(
                [str(output_dir / "tools/code_mower"), "providers", "list"],
                cwd=output_dir,
                env={
                    "PATH": os.environ.get("PATH", os.defpath),
                    "HOME": os.environ.get("HOME", ""),
                    "CODE_MOWER_USE_LOCAL": "1",
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(removed_mirror_completed.returncode, 0)
            self.assertIn(
                "repo-local Code Mower mirror is unavailable",
                removed_mirror_completed.stderr,
            )
            local_bootstrap = output_dir / "tools/code_mower_bootstrap.py"
            local_bootstrap.write_text(
                """#!/usr/bin/env python3
import sys
if "--print-python" in sys.argv:
    print(sys.executable)
else:
    raise SystemExit("unexpected bootstrap args: " + " ".join(sys.argv[1:]))
""",
                encoding="utf-8",
            )
            local_cli = output_dir / "tools/code_mower_cli.py"
            local_cli.write_text(
                """#!/usr/bin/env python3
import sys
print("local:" + " ".join(sys.argv[1:]))
""",
                encoding="utf-8",
            )
            local_completed = subprocess.run(
                [str(output_dir / "tools/code_mower"), "providers", "list"],
                cwd=output_dir,
                env={
                    "PATH": os.environ.get("PATH", os.defpath),
                    "HOME": os.environ.get("HOME", ""),
                    "CODE_MOWER_USE_LOCAL": "1",
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(local_completed.returncode, 0, local_completed.stderr)
            self.assertEqual(local_completed.stdout.strip(), "local:providers list")
            fake_code_mower = output_dir / "tools/code_mower"
            fake_code_mower.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
lane="$1"
stdin_flag="$2"
if [ -n "${GITHUB_TOKEN:-}" ] || [ -n "${GH_TOKEN:-}" ]; then
  echo "token leaked through environment" >&2
  exit 42
fi
read -r token
if [ "${stdin_flag}" != "--read-token-from-stdin" ]; then
  echo "missing stdin flag: ${stdin_flag}" >&2
  exit 43
fi
if [ "${token}" != "secret-token" ]; then
  echo "wrong token: ${token}" >&2
  exit 44
fi
printf '%s\\n' "${lane}"
""",
                encoding="utf-8",
            )
            fake_code_mower.chmod(0o755)
            for wrapper, lane in (
                ("tools/run_codex_audit_pr.sh", "codex-audit"),
                ("tools/run_claude_audit_pr.sh", "claude-audit"),
                ("tools/run_devin_cli_audit_pr.sh", "devin-cli-audit"),
            ):
                wrapper_text = output_dir.joinpath(wrapper).read_text(
                    encoding="utf-8"
                )
                # Generated wrappers run inside consumer repositories, which do
                # not ship the source checkout's scripts/dev-python helper.
                self.assertNotIn("scripts/dev-python", wrapper_text)
                self.assertIn("${script_dir}/code_mower", wrapper_text)
                completed = subprocess.run(
                    [str(output_dir / wrapper), "--repo", "owner/repo"],
                    cwd=output_dir,
                    env={
                        "PATH": os.defpath,
                        "HOME": os.environ.get("HOME", ""),
                        "GITHUB_TOKEN": "secret-token",
                    },
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(completed.stdout.strip(), lane)

    def test_audit_wrappers_fall_back_to_installed_cli_before_standalone_pin(
        self,
    ) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / ".code-mower.generated"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            installed_code_mower = bin_dir / "code-mower"
            installed_code_mower.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
lane="$1"
stdin_flag="$2"
if [ -n "${GITHUB_TOKEN:-}" ] || [ -n "${GH_TOKEN:-}" ]; then
  echo "token leaked through environment" >&2
  exit 42
fi
read -r token
if [ "${stdin_flag}" != "--read-token-from-stdin" ]; then
  echo "missing stdin flag: ${stdin_flag}" >&2
  exit 43
fi
if [ "${token}" != "secret-token" ]; then
  echo "wrong token: ${token}" >&2
  exit 44
fi
printf 'installed:%s\\n' "${lane}"
""",
                encoding="utf-8",
            )
            installed_code_mower.chmod(0o755)
            plan = code_mower_init.render_init_plan(
                code_mower_config.load_config(config_path),
                package_mode=True,
                package_command="code-mower",
            )
            code_mower_init.apply_init_plan(plan, output_dir)

            for wrapper, lane in (
                ("tools/run_codex_audit_pr.sh", "codex-audit"),
                ("tools/run_claude_audit_pr.sh", "claude-audit"),
                ("tools/run_devin_cli_audit_pr.sh", "devin-cli-audit"),
            ):
                with self.subTest(wrapper=wrapper):
                    completed = subprocess.run(
                        [str(output_dir / wrapper), "--repo", "owner/repo"],
                        cwd=output_dir,
                        env={
                            "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
                            "HOME": os.environ.get("HOME", ""),
                            "GITHUB_TOKEN": "secret-token",
                        },
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    self.assertEqual(completed.stdout.strip(), f"installed:{lane}")
                    self.assertIn("using installed code-mower", completed.stderr)

            repo_code_mower = output_dir / "tools/code_mower"
            repo_code_mower.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
lane="$1"
stdin_flag="$2"
read -r token
printf 'repo:%s:%s:%s\\n' "${lane}" "${stdin_flag}" "${token}"
""",
                encoding="utf-8",
            )
            repo_code_mower.chmod(0o755)
            completed = subprocess.run(
                [str(output_dir / "tools/run_codex_audit_pr.sh"), "--repo", "owner/repo"],
                cwd=output_dir,
                env={
                    "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
                    "HOME": os.environ.get("HOME", ""),
                    "GITHUB_TOKEN": "secret-token",
                    "CODE_MOWER_USE_STANDALONE": "1",
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(
                completed.stdout.strip(),
                "repo:codex-audit:--read-token-from-stdin:secret-token",
            )

    def test_privacy_scan_is_clean(self) -> None:
        self.assertEqual(privacy_scan.scan(ROOT), [])

    def test_privacy_scan_rejects_personal_and_private_project_markers(self) -> None:
        samples = (
            "jeff" + "huber",
            "bridge" + "-pro",
            "bridge" + "_pro",
            "/" + "Users/example/work",
        )
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(
                    privacy_scan._scan_text(
                        Path("sample.txt"),
                        "sample.txt",
                        sample,
                    )
                )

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

        report = code_mower_board_store.event_report(
            path=demo_dir / "board-events.jsonl",
            limit=10,
        )
        timelines = code_mower_board.timelines_payload(
            code_mower_board.BoardConfig(
                repo="example/widget-service",
                store_path=str(demo_dir / "board-events.jsonl"),
                spend_path=str(demo_dir / "reviewer-spend.json"),
            )
        )
        spend = json.loads((demo_dir / "reviewer-spend.json").read_text(encoding="utf-8"))
        public_text = "\n".join(path.read_text(encoding="utf-8") for path in sorted(demo_dir.iterdir()))

        self.assertEqual(report["schema"], code_mower_board_store.BOARD_EVENT_STORE_SCHEMA)
        self.assertEqual(report["event_count"], 2)
        self.assertEqual(report["malformed"], 0)
        self.assertEqual(spend["schema"], "code_mower.reviewerSpend.v1")
        self.assertIn(
            ("codex-audit", "BLOCKED"),
            {(entry["lane"], entry["verdict"]) for entry in timelines["verdicts"]["entries"]},
        )
        self.assertEqual(timelines["spend"]["groups"][0]["lane"], "claude-audit")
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

    def test_package_materializer_includes_product_support_templates(self) -> None:
        packaged_sources = {source for _, source, _ in code_mower_package.PACKAGE_FILES}
        packaged_sources_by_target = {
            target: source for source, target, _ in code_mower_package.PACKAGE_FILES
        }
        for source in (
            "src/code_mower/templates/product-support/code_mower",
            "src/code_mower/templates/product-support/code_mower_standalone_pin.env",
            "src/code_mower/templates/product-support/code_mower_standalone_shadow.sh",
            "src/code_mower/templates/product-support/run_claude_audit_pr.sh",
            "src/code_mower/templates/product-support/run_codex_audit_pr.sh",
            "src/code_mower/templates/product-support/run_devin_cli_audit_pr.sh",
            "src/code_mower/audit_labeler_lib.py",
            "src/code_mower/decisions.py",
            "src/code_mower/templates/product-support/safe_gh_comment.py",
            "src/code_mower/templates/product-support/status_report.py",
        ):
            self.assertIn(source, packaged_sources)
        self.assertEqual(
            packaged_sources_by_target["src/code_mower/audit_labeler_lib.py"],
            "tools/audit_labeler_lib.py",
        )

        packaged_template_targets = {
            target for _kind, target in code_mower_package.TEMPLATE_FILES
        }
        self.assertIn(
            "src/code_mower/templates/workflows/review-clear-stale.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/workflows/needs-owner-notify.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/workflows/weekly-status.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/workflows/code-mower-gate-health.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/workflows/code-mower-agent-pr-labeler.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/workflows/code-mower-fix-round-dispatch.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/workflows/dispatch-lanes.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/workflows/lane-mac-runner.yml.j2",
            packaged_template_targets,
        )
        self.assertIn(
            "src/code_mower/templates/lanes/run_mac_lane.sh",
            packaged_template_targets,
        )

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
            "src/code_mower/templates/workflows/builder-lineage-producer.yml.j2",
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
                'version = "2.3.0"',
                (output_dir / "pyproject.toml").read_text(encoding="utf-8"),
            )
            self.assertIn(
                '__version__ = "2.3.0"',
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

    def test_standalone_shadow_holds_checkout_lock_through_delegation(self) -> None:
        text = (
            ROOT
            / "src/code_mower/templates/product-support/code_mower_standalone_shadow.sh"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'CODE_MOWER_STANDALONE_CHECKOUT_LOCK_TIMEOUT_SECONDS:-7200',
            text,
        )
        release_index = text.rfind("release_checkout_lock")
        delegate_index = text.rfind('"${script_dir}/code_mower" "$@"')
        self.assertGreaterEqual(release_index, 0)
        self.assertGreater(delegate_index, release_index)
        self.assertNotIn(
            'release_checkout_lock\nset +e\n"${script_dir}/code_mower" "$@"',
            text,
        )

    def test_dead_legacy_workflow_templates_are_removed(self) -> None:
        removed_templates = (
            "blind-review-artifacts-dry-run.yml.j2",
            "builder-provenance.yml.j2",
            "local-cli-audit.yml.j2",
            "private-standalone-shadow.yml.j2",
        )
        packaged_template_targets = {
            target for _kind, target in code_mower_package.TEMPLATE_FILES
        }
        baselines = json.loads(
            (ROOT / "src/code_mower/templates/upgrade_workflow_baselines.json").read_text(
                encoding="utf-8"
            )
        )
        baseline_templates = set(baselines.get("templates", {}))
        for filename in removed_templates:
            with self.subTest(template=filename):
                self.assertFalse(
                    (ROOT / "src/code_mower/templates/workflows" / filename).exists()
                )
                self.assertNotIn(
                    f"templates/workflows/{filename}",
                    packaged_template_targets,
                )
                self.assertNotIn(
                    f"src/code_mower/templates/workflows/{filename}",
                    packaged_template_targets,
                )
                self.assertNotIn(filename, baseline_templates)

        package_content_text = (
            ROOT / "src/code_mower/package_content.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn(
            "CODE_MOWER_STANDALONE_PACKAGE_REPO_URL",
            package_content_text,
        )

    def test_claude_diff_builder_does_not_use_fetch_head_for_pr_head(self) -> None:
        text = (ROOT / "src/code_mower/claude_audit_pr.py").read_text(
            encoding="utf-8"
        )
        helper_text = (
            ROOT / "src/code_mower/provider_runners/pr_worktree.py"
        ).read_text(encoding="utf-8")
        self.assertIn("def _fetch_base_sha_for_diff", text)
        self.assertIn("def _fetch_pr_head_sha_for_diff", text)
        self.assertIn("return _shared_fetch_base_ref_sha", text)
        self.assertIn("return _shared_fetch_pr_head_sha", text)
        self.assertIn('fetch_refspec = f"+{base_ref}:{local_ref}"', helper_text)
        self.assertIn('f"+pull/{pr_number}/head:{local_ref}"', helper_text)
        self.assertIn('["update-ref", "-d", local_ref]', helper_text)
        self.assertIn("fetched_base_ref = _fetch_base_sha_for_diff", text)
        self.assertIn("fetched_head_ref = _fetch_pr_head_sha_for_diff", text)
        self.assertNotIn('["rev-parse", "FETCH_HEAD"]', text)

    def test_standalone_wrapper_reinstalls_into_custom_venv_without_deleting_it(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        plan = code_mower_init.render_init_plan(
            code_mower_config.load_config(config_path),
            package_mode=True,
            package_command="code-mower",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "generated"
            code_mower_init.apply_init_plan(plan, output_dir)

            fake_package = root / "fake-code-mower"
            fake_package.mkdir()
            # Offline-friendly fixture: the in-tree backend below needs no
            # build requirements, so pip installs without package-index
            # access (PIP_NO_INDEX below proves it).
            fake_package.joinpath("pyproject.toml").write_text(
                """[build-system]
requires = []
build-backend = "fake_backend"
backend-path = ["."]

[project]
name = "fake-code-mower-wrapper-test"
version = "0.0.0"

[project.scripts]
code-mower = "fake_code_mower:main"
""",
                encoding="utf-8",
            )
            fake_package.joinpath("fake_backend.py").write_text(
                '''"""Minimal stdlib-only PEP 517/660 backend for the offline fixture."""

import base64
import csv
import hashlib
import io
import zipfile
from pathlib import Path

NAME = "fake-code-mower-wrapper-test"
VERSION = "0.0.0"
SOURCE_DIR = Path(__file__).resolve().parent


def _dist_info_name() -> str:
    # PEP 427: dashes become underscores in wheel filenames and dist-info dirs.
    return f"{NAME.replace('-', '_')}-{VERSION}.dist-info"


def _wheel_name() -> str:
    return f"{NAME.replace('-', '_')}-{VERSION}-py3-none-any.whl"


def get_requires_for_build_wheel(config_settings=None):  # noqa: ANN001, ANN202
    return []


def get_requires_for_build_editable(config_settings=None):  # noqa: ANN001, ANN202
    return []


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):  # noqa: ANN001, ANN202
    dist_info = _dist_info_name()
    wheel_name = _wheel_name()
    pth_name = f"__editable__.{NAME.replace('-', '_')}-{VERSION}.pth"
    files = {
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\\nName: {NAME}\\nVersion: {VERSION}\\n",
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\\nGenerator: fake-backend (offline fixture)\\n"
            "Root-Is-Purelib: true\\nTag: py3-none-any\\n"
        ),
        f"{dist_info}/entry_points.txt": "[console_scripts]\\ncode-mower = fake_code_mower:main\\n",
        pth_name: str(SOURCE_DIR) + "\\n",
    }
    wheel_path = Path(wheel_directory) / wheel_name
    with zipfile.ZipFile(wheel_path, "w", zipfile.ZIP_DEFLATED) as handle:
        rows: list[tuple[str, str, str]] = []
        for arcname, text in files.items():
            data = text.encode("utf-8")
            handle.writestr(arcname, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
            rows.append((arcname, f"sha256={digest}", str(len(data))))
        rows.append((f"{dist_info}/RECORD", "", ""))
        buffer = io.StringIO()
        csv.writer(buffer, lineterminator="\\n").writerows(rows)
        handle.writestr(f"{dist_info}/RECORD", buffer.getvalue().encode("utf-8"))
    return wheel_name
''',
                encoding="utf-8",
            )
            fake_package.joinpath("fake_code_mower.py").write_text(
                """import sys


def main():
    print("fake-code-mower " + " ".join(sys.argv[1:]))
    return 0
""",
                encoding="utf-8",
            )
            custom_venv = root / "custom-standalone-venv"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": os.environ.get("HOME", ""),
                # Keep the default contributor path offline-friendly: the
                # reinstall must not touch a package index or the network.
                "PIP_NO_INDEX": "1",
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "CODE_MOWER_BOOTSTRAP_PYTHON": sys.executable,
                "CODE_MOWER_STANDALONE_PATH": str(fake_package),
                "CODE_MOWER_STANDALONE_VENV": str(custom_venv),
            }
            first = subprocess.run(
                [str(output_dir / "tools/code_mower"), "--version"],
                cwd=output_dir,
                env=env,
                text=True,
                capture_output=True,
                check=False,
                timeout=120,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("fake-code-mower --version", first.stdout)
            self.assertTrue(custom_venv.joinpath("bin/python").is_file())

            second_env = dict(env)
            second_env["CODE_MOWER_STANDALONE_REINSTALL"] = "1"
            second = subprocess.run(
                [str(output_dir / "tools/code_mower"), "providers", "list"],
                cwd=output_dir,
                env=second_env,
                text=True,
                capture_output=True,
                check=False,
                timeout=120,
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn("fake-code-mower providers list", second.stdout)
            self.assertNotIn("refusing to recreate unsafe standalone venv", second.stderr)

    def test_wrapper_ignores_missing_absolute_python_candidates(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        plan = code_mower_init.render_init_plan(
            code_mower_config.load_config(config_path),
            package_mode=True,
            package_command="code-mower",
        )

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / "generated"
            code_mower_init.apply_init_plan(plan, output_dir)
            missing_python = Path(tmp) / "definitely-missing-python"
            completed = subprocess.run(
                [str(output_dir / "tools/code_mower"), "providers", "list"],
                cwd=output_dir,
                env={
                    "PATH": os.environ.get("PATH", os.defpath),
                    "HOME": os.environ.get("HOME", ""),
                    "CODE_MOWER_BOOTSTRAP_PYTHON_CANDIDATES": (
                        f"{missing_python} {sys.executable}"
                    ),
                    "CODE_MOWER_USE_LOCAL": "1",
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn(
                "repo-local Code Mower mirror is unavailable",
                completed.stderr,
            )

    def test_shadow_default_checkout_directory_is_ref_scoped(self) -> None:
        text = (
            ROOT
            / "src/code_mower/templates/product-support/code_mower_standalone_shadow.sh"
        ).read_text(encoding="utf-8")
        self.assertIn("ref_slug=", text)
        self.assertIn("cut -c1-48", text)
        self.assertIn("hash_ref_name()", text)
        self.assertIn("sha256sum", text)
        self.assertIn("shasum -a 256", text)
        self.assertIn("openssl dgst -sha256", text)
        self.assertIn('ref_hash="$(hash_ref_name "${ref}" | cut -c1-12)"', text)
        self.assertIn('code-mower-${ref_slug}-${ref_hash}', text)
        self.assertIn("CODE_MOWER_STANDALONE_VENV", text)
        self.assertIn("standalone-venvs/code-mower-${ref_slug}-${ref_hash}", text)
        self.assertIn('CODE_MOWER_STANDALONE_SOURCE_DIR:-}', text)
        wrapper_text = (
            ROOT / "src/code_mower/templates/product-support/code_mower"
        ).read_text(encoding="utf-8")
        self.assertIn('allowed_managed_venv_root="${repo_root}/.code-mower/standalone-venvs"', wrapper_text)
        self.assertIn('"${allowed_managed_venv_root}"/*', wrapper_text)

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
        package_text = "\n".join(
            [
                (ROOT / "src/code_mower/package.py").read_text(encoding="utf-8"),
                (ROOT / "src/code_mower/package_static.py").read_text(
                    encoding="utf-8"
                ),
            ]
        )
        migration_rehearsal_text = (
            ROOT / "src/code_mower/migration_rehearsal.py"
        ).read_text(encoding="utf-8")
        for text in (smoke_text, package_text, migration_rehearsal_text):
            with self.subTest():
                self.assertIn("lane-policy=lane-policy.json", text)
                self.assertIn("cloud-upload-dry-run.json", text)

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
            (generated / "tools").mkdir(parents=True)
            outputs.mkdir()
            for path in (
                generated / "code-mower-init-plan.json",
                generated / "smoke-tests.sh",
                generated / "tools" / "code_mower",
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
            (generated / "tools").mkdir(parents=True)
            outputs.mkdir()
            for path in (
                generated / "code-mower-init-plan.json",
                generated / "smoke-tests.sh",
                generated / "tools" / "code_mower",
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
            (generated / "tools").mkdir(parents=True)
            outputs.mkdir()
            for path in (
                generated / "code-mower-init-plan.json",
                generated / "smoke-tests.sh",
                generated / "tools" / "code_mower",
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
            (generated / "tools").mkdir(parents=True)
            outputs.mkdir()
            for path in (
                generated / "code-mower-init-plan.json",
                generated / "smoke-tests.sh",
                generated / "tools" / "code_mower",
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

    def _run_mocked_pip_install(
        self,
        returncodes: list[int | str],
        *,
        steps: list[dict[str, object]],
        retry_delay_seconds: float = 0,
    ) -> mock.Mock:
        command = [
            "/tmp/venv/bin/python",
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "code-mower==1.4.2",
        ]

        def fake_run_step(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            result = returncodes.pop(0)
            if result == "timeout":
                raise subprocess.TimeoutExpired(
                    command,
                    180,
                    output="waiting for index",
                    stderr="index timeout",
                )
            returncode = int(result)
            step = {
                "command": list(command),
                "cwd": "/tmp",
                "returncode": returncode,
                "stdout_preview": "",
                "stderr_preview": "No matching distribution found",
            }
            steps.append(step)
            if returncode:
                raise code_mower_migration.RehearsalError("pip lag", steps)
            return subprocess.CompletedProcess(command, 0, "", "")

        with (
            mock.patch.object(
                code_mower_migration_install,
                "_run_rehearsal_step",
                side_effect=fake_run_step,
            ),
            mock.patch("code_mower.migration_install.time.sleep") as sleep,
        ):
            code_mower_migration_install._run_pip_install_with_retries(
                command,
                cwd=Path("/tmp"),
                env=None,
                steps=steps,
                timeout=180,
                attempts=2,
                retry_delay_seconds=retry_delay_seconds,
                package_index=True,
            )
        return sleep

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
        self.assertEqual(payload["version"], "2.3.0")
        self.assertEqual(payload["release_tag"], "v2.3.0")
        self.assertEqual(payload["alpha_tag"], "v2.3.0")
        self.assertEqual(payload["package_index_spec"], "code-mower==2.3.0")
        check_ids = {check["id"]: check for check in payload["checks"]}
        self.assertEqual(check_ids["package-version-consistency"]["status"], "pass")
        self.assertEqual(
            check_ids["materialized-package-version-consistency"]["status"],
            "pass",
        )
        manifest_check = check_ids["committed-package-manifest-version"]
        self.assertEqual(manifest_check["status"], "pass")
        self.assertEqual(manifest_check["detail"]["manifest_version"], "2.3.0")
        self.assertEqual(check_ids["testpypi-gate"]["status"], "pass")
        self.assertEqual(check_ids["pypi-gate"]["status"], "pass")
        self.assertEqual(check_ids["trusted-publishing-runbook"]["status"], "pass")
        self.assertEqual(check_ids["ci-package-install-rehearsal"]["status"], "pass")
        self.assertEqual(check_ids["public-maintainer-docs"]["status"], "pass")
        self.assertEqual(check_ids["public-docs-linked-from-readme"]["status"], "pass")
        self.assertEqual(check_ids["public-support-redaction-guidance"]["status"], "pass")
        commands = {action["id"]: action["command"] for action in payload["next_actions"]}
        urls = {action["id"]: action.get("url", "") for action in payload["next_actions"]}
        self.assertIn("--ref v2.3.0", commands["dry-run-release-workflow"])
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
        self.assertIn('--title "Code Mower v2.3.0"', release)
        self.assertIn('--notes-file "$GITHUB_RELEASE_NOTES"', release)
        self.assertIn('$CANDIDATE_DIR/code_mower-2.3.0-py3-none-any.whl', release)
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

    def _package_index_docs_check(
        self, mutate: Callable[[dict[str, str]], None]
    ) -> dict:
        docs = release_readiness._release_docs(ROOT)
        mutate(docs)
        with mock.patch.object(release_readiness, "_release_docs", return_value=docs):
            payload = release_readiness.render_release_readiness(ROOT)
        checks = {check["id"]: check for check in payload["checks"]}
        return checks["package-index-rehearsal-docs"]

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

    def test_release_qualification_doc_documents_the_source_exclusive_flow(
        self,
    ) -> None:
        doc = (ROOT / "docs" / "release-qualification.md").read_text(encoding="utf-8")

        self.assertIn("docs/release-qualification.md", release_readiness.RELEASE_DOC_PATHS)
        self.assertIn(
            "docs/release-qualification.md",
            release_readiness.CURRENT_PACKAGE_INDEX_GUIDANCE_DOC_PATHS,
        )
        for marker in release_readiness.UNSAFE_MULTI_INDEX_MARKERS:
            self.assertNotIn(marker, doc)
        self.assertIn("--no-deps", doc)
        self.assertIn("the only configured index", doc)
        self.assertIn("never\n  combined in one command", doc)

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

    def test_public_first_user_docs_omit_unsafe_testpypi_candidate_command(
        self,
    ) -> None:
        doc = (ROOT / "docs" / "first-user-install-rehearsal.md").read_text(
            encoding="utf-8"
        )

        self.assertNotIn(release_readiness.UNSAFE_MULTI_INDEX_MARKER, doc)
        self.assertNotIn("--pip-index-url https://test.pypi.org/simple/", doc)
        self.assertIn("code-mower release qualify", doc)
        self.assertIn("--package-source testpypi", doc)
        # Ordinary production-PyPI rehearsal guidance stays intact.
        self.assertIn("code-mower migration package-install-rehearsal", doc)
        self.assertIn("--allow-package-index", doc)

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
        self.assertEqual(check["detail"]["source_version"], "2.3.0")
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
        self.assertEqual(check["detail"]["init_version"], "2.3.0")

    def _manifest_drift_check(self, mutate: Callable[[dict], None]) -> dict:
        committed = json.loads(
            (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8")
        )
        generated = code_mower_package.normalized_package_manifest(committed)
        mutate(committed)
        with mock.patch.object(
            release_readiness, "_committed_manifest", return_value=committed
        ), mock.patch.object(
            release_readiness.package_module,
            "generate_committed_package_manifest",
            return_value=generated,
        ):
            payload = release_readiness.render_release_readiness(ROOT)
        checks = {check["id"]: check for check in payload["checks"]}
        return checks["committed-package-manifest-matches-generated"]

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

    def _duplicated_manifest_text(self, replace: str, duplicate: str) -> str:
        text = (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8")
        self.assertIn(replace, text)
        return text.replace(replace, duplicate, 1)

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

    def test_packaged_graph_docs_link_target_is_packaged(self) -> None:
        packaged = {target for _source, target, _kind in code_mower_package.PACKAGE_FILES}

        self.assertIn("docs/context-graph-lifecycle.md", packaged)
        self.assertTrue((ROOT / "docs" / "context-graph-lifecycle.md").is_file())
        for doc in ("docs/graphify-evaluation.md", "docs/context-provider-contract.md"):
            text = (ROOT / doc).read_text(encoding="utf-8")
            if "context-graph-lifecycle.md" in text:
                self.assertIn(doc, packaged)

    def _historical_release_readiness(self, docs: dict[str, str] | None = None) -> dict:
        # A historical checkout has no candidate workflow or publication consumer.
        # Changing only its version would still select the current workflow contract.
        docs = release_readiness._release_docs(ROOT) if docs is None else docs
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pyproject.toml").write_text('[project]\nversion = "1.4.2"\n')
            for relative_path, text in docs.items():
                path = repo / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            return release_readiness.render_release_readiness(repo)

    def test_release_readiness_requires_the_ordered_post_merge_runbook(self) -> None:
        payload = self._historical_release_readiness()
        checks = {check["id"]: check for check in payload["checks"]}
        runbook = checks["post-merge-release-runbook-ordered"]

        self.assertEqual(runbook["status"], "pass")
        self.assertEqual(runbook["detail"]["missing_or_out_of_order"], [])
        self.assertIn(
            "-f publish_testpypi=false -f publish_pypi=true",
            runbook["detail"]["required_commands"],
        )
        self.assertIn("gh release create v1.4.2", runbook["detail"]["required_commands"])
        commands = {action["id"]: action["command"] for action in payload["next_actions"]}
        self.assertIn("publish_pypi=true", commands["publish-pypi-release"])
        self.assertIn("--name code-mower-dist", commands["compare-artifact-digests"])
        self.assertIn("--verify-tag", commands["create-github-release"])
        self.assertNotIn("immutable-candidate-first", commands)
        self.assertNotIn("candidate_run_id", commands["publish-pypi-release"])

    def test_release_readiness_fails_when_the_runbook_stops_at_testpypi(self) -> None:
        docs = release_readiness._release_docs(ROOT)
        docs["docs/pypi-release.md"] = docs["docs/pypi-release.md"].partition(
            "### 7. Publish production PyPI only"
        )[0]

        payload = self._historical_release_readiness(docs)

        checks = {check["id"]: check for check in payload["checks"]}
        runbook = checks["post-merge-release-runbook-ordered"]
        self.assertEqual(payload["status"], "fail")
        self.assertEqual(runbook["status"], "fail")
        self.assertIn(
            "gh release create v1.4.2", runbook["detail"]["missing_or_out_of_order"]
        )

    def _runbook_section(self) -> str:
        return release_readiness._document_section(
            (ROOT / "docs" / "pypi-release.md").read_text(encoding="utf-8"),
            f"## v1.4.2 {release_readiness.POST_MERGE_RUNBOOK_HEADING}",
        )

    def _asserted_runbook_check(self, mutate: Callable[[str], str]) -> dict:
        docs = release_readiness._release_docs(ROOT)
        docs["docs/pypi-release.md"] = mutate(docs["docs/pypi-release.md"])
        payload = self._historical_release_readiness(docs)
        checks = {check["id"]: check for check in payload["checks"]}
        return checks["post-merge-release-runbook-asserted"]

    def test_release_readiness_requires_asserted_release_gates(self) -> None:
        payload = self._historical_release_readiness()
        checks = {check["id"]: check for check in payload["checks"]}
        asserted = checks["post-merge-release-runbook-asserted"]
        required = asserted["detail"]["required_assertions"]

        self.assertEqual(asserted["status"], "pass")
        self.assertEqual(asserted["detail"]["missing_assertions"], [])
        self.assertEqual(asserted["detail"]["forbidden_commands"], [])
        self.assertIn("--json mergeCommit --jq '.mergeCommit.oid'", required)
        self.assertIn('test "$(git rev-list -n 1 v1.4.2)" = "$RELEASE_SHA"', required)
        self.assertIn('if run.get("headSha") != head_sha:', required)
        self.assertIn('if result.get("provider") != name:', required)

    def test_runbook_fetches_the_release_tag_into_the_release_checkout(self) -> None:
        doc = (ROOT / "docs" / "pypi-release.md").read_text(encoding="utf-8")
        fetch = (
            'git -C "$RELEASE_CHECKOUT" fetch --no-tags origin '
            '"+refs/tags/v1.4.2:refs/tags/v1.4.2"'
        )
        assertion = 'test "$(git -C "$RELEASE_CHECKOUT" rev-list -n 1 v1.4.2)" = "$RELEASE_SHA"'

        self.assertIn(fetch, doc)
        self.assertLess(doc.index(fetch), doc.index(assertion))

    def test_release_readiness_rejects_a_missing_release_tag_fetch(self) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                'git -C "$RELEASE_CHECKOUT" fetch --no-tags origin '
                '"+refs/tags/v1.4.2:refs/tags/v1.4.2"\n',
                "",
            )
        )

        self.assertEqual(check["status"], "fail")

    def test_release_readiness_rejects_mutable_main_release_binding(self) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                "RELEASE_SHA=\"$(gh pr view \"$RELEASE_PR\" --repo \"$REPO\" \\\n"
                "  --json mergeCommit --jq '.mergeCommit.oid')\"",
                'RELEASE_SHA="$(git rev-parse origin/main)"',
            )
        )

        self.assertEqual(check["status"], "fail")
        self.assertIn(
            'RELEASE_SHA="$(git rev-parse origin/main)"',
            check["detail"]["forbidden_commands"],
        )

    def test_release_readiness_fails_when_job_posture_assertions_are_deleted(self) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                'problems.append(f"{job_name} is {actual}, expected skipped")',
                "pass",
            )
        )

        self.assertEqual(check["status"], "fail")
        self.assertIn(
            'problems.append(f"{job_name} is {actual}, expected skipped")',
            check["detail"]["missing_assertions"],
        )

    def test_release_readiness_fails_when_a_run_assertion_is_dropped(self) -> None:
        for removed in (
            '"$NO_PUBLISH_RUN_ID" workflow_dispatch "$RELEASE_SHA" v1.4.2 skipped skipped',
            '"$TESTPYPI_RUN_ID" workflow_dispatch "$RELEASE_SHA" v1.4.2 success skipped',
            '"$PYPI_RUN_ID" workflow_dispatch "$RELEASE_SHA" v1.4.2 skipped success',
            '"$RELEASE_EVENT_RUN_ID" release "$RELEASE_SHA" v1.4.2 skipped skipped',
        ):
            with self.subTest(removed=removed):
                check = self._asserted_runbook_check(
                    lambda doc, removed=removed: doc.replace(removed, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(removed, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_release_asset_gate_is_deleted(self) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                'problems.append("release asset SHA-256 values differ from the '
                'PyPI-verified map")',
                "pass",
            )
        )

        self.assertEqual(check["status"], "fail")
        self.assertIn(
            'problems.append("release asset SHA-256 values differ from the '
            'PyPI-verified map")',
            check["detail"]["missing_assertions"],
        )

    def test_release_readiness_fails_when_republish_guard_is_deleted(self) -> None:
        for assertion in (
            '["gh", "api", f"repos/{repo}/actions/variables/{name}"]',
            'if value is None or value.strip().lower() != "false"',
            '"repository-scope publish variables must exist and equal false: "',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "pass")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_a_workflow_identity_assertion_is_deleted(
        self,
    ) -> None:
        for assertion in (
            'BUILD_JOBS = ("release-identity", "build-distributions", '
            '"verify-distributions")',
            'if str(run.get("databaseId")) != run_id:',
            'if run.get("workflowName") != EXPECTED_WORKFLOW:',
            'if run.get("event") != event:',
            'if run.get("headSha") != head_sha:',
            'if run.get("headBranch") != head_branch:',
            'if run.get("status") != "completed" or run.get("conclusion") != "success":',
            'problems.append(f"{job_name} is {actual}, expected success")',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "pass")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_requires_a_clean_release_sha_checkout(self) -> None:
        for assertion in (
            'git clone --no-checkout "https://github.com/$REPO.git" "$RELEASE_CHECKOUT"',
            'test "$(git -C "$RELEASE_CHECKOUT" rev-parse HEAD)" = "$RELEASE_SHA"',
            'test -z "$(git -C "$RELEASE_CHECKOUT" status --porcelain --untracked-files=all)"',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "true")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_a_board_doctor_assertion_is_deleted(self) -> None:
        for assertion in (
            '--json >"$BOARD_DOCTOR_DIR/5332.json"',
            '--json >"$BOARD_DOCTOR_DIR/5333.json"',
            'if report.get("status") != owner_queue:',
            'raise SystemExit(f"restarted Board doctors are not release-ready:'
            ' {problems}")',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "--json")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_the_campaign_gate_is_print_only(self) -> None:
        for assertion in (
            '>"$CAMPAIGN_DIR/watch.json"',
            '>"$CAMPAIGN_DIR/status.json"',
            'if required != REQUIRED_PROVIDERS:',
            'if outcome not in PASSING_OUTCOMES:',
            'raise SystemExit(f"release qualification campaign is not a pass: {problems}")',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_a_metadata_upload_gate_is_deleted(self) -> None:
        for assertion in (
            '--team-id "$CODE_MOWER_CLOUD_TEAM_ID" --yes --json',
            'if preview.get("status") != "dry_run" or preview.get("would_upload") is not False:',
            'if preview_upload.get("report_count") != 0:',
            'if applied.get("counts") != preview.get("counts"):',
            'raise SystemExit(f"campaign metadata upload is not a verified gate: {problems}")',
            '--install-id "$CODE_MOWER_INSTALL_ID" --yes --json',
            'if event_types != ["board_snapshot"] or len(events) != 1:',
            'if manifest.get("included_reports"):',
            'raise SystemExit(f"board snapshot upload is not a verified gate: {problems}")',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_without_post_create_asset_verification(self) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace('assert_release_assets.py" created', "true")
        )

        self.assertEqual(check["status"], "fail")
        self.assertIn(
            'assert_release_assets.py" created', check["detail"]["missing_assertions"]
        )

    def test_current_runbook_does_not_authorize_hosted_devin_creation(self) -> None:
        runbook = self._runbook_section()
        self.assertIn("--required-providers claude,codex", runbook)
        self.assertNotIn("--required-providers claude,codex,devin", runbook)
        self.assertNotIn("DEVIN_PERMISSIONS_OWNER_CONFIRMED=", runbook)
        self.assertIn("No paid hosted Devin creation is authorized", runbook)

    def test_release_readiness_requires_an_isolated_fresh_source_install(self) -> None:
        for assertion in (
            "env -u PIP_INDEX_URL -u PIP_EXTRA_INDEX_URL -u PIP_FIND_LINKS",
            "-u PIP_NO_INDEX",
            "--pip-args='--isolated --no-cache-dir'",
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_requires_board_port_repository_binding(self) -> None:
        for assertion in (
            'and row.get("repo") == expected_repo',
            'raise SystemExit("serving mode requires PORT=REPO for every port")',
            '"5332=codemower-ai/code-mower" "5333=$BOARD_5333_REPO"',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_requires_board_doctor_schema_and_identity(self) -> None:
        for assertion in (
            'BOARD_DOCTOR_SCHEMA = "code_mower.boardDoctor.v1"',
            'if report.get("schema") != BOARD_DOCTOR_SCHEMA:',
            'if report.get("repo") != expected_repo:',
            "missing = sorted(EXPECTED_CHECK_IDS - set(indexed))",
            'failing = sorted(name for name in REQUIRED_PASS_CHECK_IDS'
            ' if checks[name] != "pass")',
            "owner_queue = checks[OWNER_QUEUE_CHECK_ID]",
            "if owner_queue not in OWNER_QUEUE_STATUSES:",
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_requires_campaign_schema_and_identity(self) -> None:
        for assertion in (
            'WATCH_SCHEMA = "code_mower.releaseCampaignWatch.v1"',
            'if watch.get("schema") != WATCH_SCHEMA'
            ' or watch.get("mode") != "release-campaign-watch":',
            'if watch.get("status") != "complete"'
            ' or watch.get("stop_reason") != "complete":',
            'problems.append(f"watch {key} is {watch.get(key)!r},'
            ' expected {expected!r}")',
            'watch_lanes, watch_row_problems = exact_provider_rows('
            'watch.get("providers"), "watch")',
            'if watch_lanes is not None and set(watch_lanes) != REQUIRED_PROVIDERS:',
            'CAMPAIGN_SCHEMA = "code_mower.releaseCampaign.v1"',
            'if status.get("schema") != CAMPAIGN_SCHEMA:',
            'if status.get("status") != "complete":',
            'if status.get("dry_run") is not False:',
            'lanes, lane_row_problems = exact_provider_rows('
            'status.get("providers"), "campaign")',
            'if lane.get("state") != "complete":',
            'ADOPTION_RESULT_SCHEMA = "code_mower.adoptionResult.v1"',
            'if result.get("schema") != ADOPTION_RESULT_SCHEMA:',
            'problems.append(f"{name} lane result is not bound to {RELEASE_TAG}")',
            'if result.get("provider") != name:',
            'if result.get("qualification_context") != "cold_install":',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_requires_upload_schema_counts_and_correlation(self) -> None:
        for assertion in (
            'CAMPAIGN_UPLOAD_SCHEMA = "code_mower.releaseCampaignUpload.v1"',
            'if payload.get("schema") != CAMPAIGN_UPLOAD_SCHEMA:',
            'if payload.get("mode") != "release-campaign-upload":',
            'problems.append(f"{name} campaign identity is not the v1.4.2 campaign")',
            'if payload.get("provider_postures") != EXPECTED_POSTURES:',
            'if payload.get("counts") != EXPECTED_COUNTS:',
            "if len(ids) != 2 or len(set(ids)) != 2 or not all(ids):",
            'if preview_upload.get("event_types") != {"adoption_run": 2}:',
            'if applied.get("requires_yes") is not False:',
            'if not 200 <= int(applied_upload.get("status") or 0) < 300:',
            'if [str(value) for value in applied.get("event_ids") or []]'
            " != preview_events:",
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_requires_board_snapshot_schema_assertions(self) -> None:
        for assertion in (
            'BUNDLE_SCHEMA = "code_mower.cloudBenchmarkBundle.v1"',
            'if snapshot.get("mode") != "cloud-board-snapshot"'
            ' or snapshot.get("status") != "dry_run":',
            'EXPECTED_REPO_SLUG = "codemower-ai/code-mower"',
            'if snapshot.get("repo_slug") != EXPECTED_REPO_SLUG:',
            'if snapshot.get("event_count") != 1:',
            'if export.get("event_types") != EXPECTED_EVENT_TYPES'
            ' or export.get("included_reports"):',
            'if manifest.get("schema") != BUNDLE_SCHEMA:',
            'if manifest.get("repo_slug") != EXPECTED_REPO_SLUG:',
            'if event.get("repo_slug") != EXPECTED_REPO_SLUG:',
            'if preview.get("event_count") != len(events)'
            ' or preview.get("event_count") != 1:',
            # Generic `cloud upload --dry-run` emits no event-type map, so the
            # exact event types come from the digest-bound manifest.
            "if event_type_counts != EXPECTED_EVENT_TYPES:",
            "current_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()",
            "or current_digest != previewed_digest",
            'before_preview = digest_of(cloud_dir / "board-bundle-before-preview.sha256")',
            "if before_preview != after_preview or previewed_digest != before_preview:",
            'SNAPSHOT_DOCTOR_PASSING = ("endpoint", "token", "bundle", "model-provenance")',
            'if doctor_statuses.get("service") != "skip":',
            'if event.get("schema") != EVENT_SCHEMA'
            ' or not str(event.get("event_id") or ""):',
            'if dimensions.get("snapshot_schema") != SNAPSHOT_SCHEMA:',
            'if not 200 <= int(applied.get("status") or 0) < 300:',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_rejects_release_asset_clobbering(self) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                'assert_release_assets.py" existing',
                'assert_release_assets.py" existing\ngh release upload v1.4.2 --clobber',
            )
        )

        self.assertEqual(check["status"], "fail")
        self.assertIn("gh release upload", check["detail"]["forbidden_commands"])

    def test_runbook_proves_testpypi_is_the_exclusive_candidate_source(self) -> None:
        runbook = self._runbook_section()

        self.assertIn(
            "env -u PIP_INDEX_URL -u PIP_EXTRA_INDEX_URL -u PIP_FIND_LINKS",
            runbook,
        )
        self.assertIn("PIP_CONFIG_FILE=/dev/null", runbook)
        self.assertIn(
            "--index-url https://test.pypi.org/simple/ --dest \"$TESTPYPI_DIST_DIR\"",
            runbook,
        )
        self.assertIn('--package-spec "$TESTPYPI_WHEEL"', runbook)
        self.assertNotIn("--pip-extra-index-url https://pypi.org/simple/", runbook)

    def test_runbook_testpypi_runtime_download_is_wheel_only(self) -> None:
        runbook = self._runbook_section()
        testpypi = runbook.partition("### 7. Publish production PyPI only")[0]
        downloads = [
            command
            for command in release_readiness._shell_commands(testpypi)
            if " download" in command
            and "--index-url https://test.pypi.org/simple/" in command
        ]

        self.assertEqual(len(downloads), 2, downloads)
        wheel_downloads = [c for c in downloads if "--only-binary :all:" in c]
        sdist_downloads = [c for c in downloads if "--no-binary :all:" in c]
        self.assertEqual(len(wheel_downloads), 1, downloads)
        self.assertEqual(len(sdist_downloads), 1, downloads)
        self.assertIn("--no-deps", wheel_downloads[0])
        self.assertNotIn("--no-build-isolation", wheel_downloads[0])
        for argument in (
            "--no-deps",
            "--no-cache-dir",
            "--no-build-isolation",
            "--check-build-dependencies",
        ):
            self.assertIn(argument, sdist_downloads[0])
        self.assertNotIn("--extra-index-url", sdist_downloads[0])

    def test_runbook_installs_the_sdist_build_backend_from_canonical_pypi_first(
        self,
    ) -> None:
        runbook = self._runbook_section()
        backend = '--no-cache-dir --index-url https://pypi.org/simple/ "setuptools>=77"'
        sdist = "--no-build-isolation --check-build-dependencies"

        self.assertIn(backend, runbook)
        self.assertLess(runbook.index(backend), runbook.index(sdist))
        self.assertLess(runbook.index(sdist), runbook.index('--package-spec "$TESTPYPI_WHEEL"'))
        self.assertNotIn('--index-url https://test.pypi.org/simple/ "setuptools', runbook)
        with open(ROOT / "pyproject.toml", encoding="utf-8") as handle:
            self.assertIn('requires = ["setuptools>=77"]', handle.read())

    def test_release_readiness_requires_each_testpypi_sdist_safety_marker(self) -> None:
        runbook = self._runbook_section()
        for assertion in (
            "--no-cache-dir --no-deps --only-binary :all:",
            '--no-cache-dir --index-url https://pypi.org/simple/ "setuptools>=77"',
            '"$RELEASE_PYTHON" -m pip --isolated download code-mower==1.4.2',
            "--no-cache-dir --no-deps --no-binary :all:",
            "--no-build-isolation --check-build-dependencies",
        ):
            with self.subTest(assertion=assertion):
                self.assertIn(assertion, runbook)
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_a_testpypi_download_loses_its_boundary(
        self,
    ) -> None:
        mutations = (
            (
                "--no-cache-dir --no-deps --only-binary :all:",
                "--no-cache-dir --no-deps",
                "does not download the TestPyPI candidate wheel-only",
            ),
            (
                "--no-build-isolation --check-build-dependencies",
                "--check-build-dependencies",
                "downloads the TestPyPI sdist without --no-build-isolation",
            ),
            (
                "--no-build-isolation --check-build-dependencies",
                "--no-build-isolation",
                "downloads the TestPyPI sdist without --check-build-dependencies",
            ),
            (
                "--no-cache-dir --no-deps --no-binary :all:",
                "--no-cache-dir --no-binary :all:",
                "resolves dependencies from TestPyPI",
            ),
        )
        for old, new, expected in mutations:
            with self.subTest(expected=expected):
                check = self._asserted_runbook_check(
                    lambda doc, old=old, new=new: doc.replace(old, new)
                )
                problems = check["detail"]["pip_isolation_problems"]

                self.assertEqual(check["status"], "fail")
                self.assertTrue(
                    any(problem.endswith(expected) for problem in problems), problems
                )

    def test_release_readiness_fails_when_the_build_backend_install_moves_after_the_sdist(
        self,
    ) -> None:
        backend = (
            "env -u PIP_INDEX_URL -u PIP_EXTRA_INDEX_URL -u PIP_FIND_LINKS -u PIP_NO_INDEX \\\n"
            '  PIP_CONFIG_FILE=/dev/null "$RELEASE_PYTHON" -m pip --isolated install \\\n'
            '  --no-cache-dir --index-url https://pypi.org/simple/ "setuptools>=77"\n'
        )
        anchor = 'TESTPYPI_WHEEL="$TESTPYPI_DIST_DIR/'
        self.assertIn(backend, self._runbook_section())
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(backend, "").replace(anchor, backend + anchor)
        )

        self.assertEqual(check["status"], "fail")
        self.assertTrue(
            any(
                "testpypi-sdist-build-backend-before-download" in problem
                for problem in check["detail"]["gate_order_problems"]
            ),
            check["detail"]["gate_order_problems"],
        )

    def test_runbook_production_steps_use_canonical_pypi_only(self) -> None:
        runbook = self._runbook_section()
        production = runbook.partition("### 7. Publish production PyPI only")[2]

        self.assertIn("--pip-index-url https://pypi.org/simple/", production)
        self.assertIn("--pip-no-cache", production)
        self.assertIn(
            "--index-url https://pypi.org/simple/ --dest \"$PYPI_DOWNLOAD_DIR\"",
            production,
        )
        self.assertNotIn("test.pypi.org", production.partition("### 10.")[0])

    def test_runbook_rehearsal_flags_exist_on_the_migration_cli(self) -> None:
        runbook = self._runbook_section()
        stream = StringIO()
        with redirect_stdout(stream), self.assertRaises(SystemExit):
            code_mower_migration.main(["package-install-rehearsal", "--help"])
        help_text = stream.getvalue()

        flags = {
            token
            for line in runbook.splitlines()
            for token in line.split()
            if token.startswith("--")
        }
        rehearsal_flags = {
            flag
            for flag in flags
            if flag.startswith(("--package-spec", "--pip-", "--work-dir", "--python"))
            # `--pip-args` belongs to pipx, not the rehearsal CLI.
            and not flag.startswith("--pip-args")
        }
        self.assertIn("--package-spec", rehearsal_flags)
        for flag in sorted(rehearsal_flags):
            with self.subTest(flag=flag):
                self.assertIn(flag, help_text)

    def test_historical_runbook_retains_hosted_devin_readiness_checks(self) -> None:
        runbook = (ROOT / "docs/v140-release-runbook.md").read_text()
        required = {
            "provider.devin.selection",
            "provider.devin.capabilities",
            "provider.devin.hosted_credentials",
            "provider.devin.repository_scope",
            "provider.devin.lifecycle",
        }

        self.assertIn("--set-transport devin=devin_api_v3", runbook)
        self.assertIn(
            'problems.append(f"Devin check {name!r} is {statuses.get(name)!r}")',
            runbook,
        )
        self.assertIn(
            'raise SystemExit(f"hosted Devin readiness is blocked: {problems}")',
            runbook,
        )
        for check_id in sorted(required):
            with self.subTest(check_id=check_id):
                self.assertIn(check_id, runbook)
        for private in ("provider-config-dir\"", "DEVIN_API_KEY="):
            self.assertNotIn(private, runbook)

    def test_runbook_board_restart_waits_and_polls_every_port(self) -> None:
        runbook = self._runbook_section()
        boards = runbook.partition("### 15. Restart the reconciled Board inventory")[2]

        self.assertIn(
            'test "$(git -C "$RELEASE_CHECKOUT" rev-parse HEAD)"'
            ' = "$RELEASE_SHA"',
            boards,
        )
        # A transient stop is bound by both --repo and --port, so a reused
        # port cannot make it stop a different repository's listener.
        self.assertIn(
            "code-mower board stop --repo codemower-ai/code-mower --port 5332 --yes --json",
            boards,
        )
        self.assertIn(
            'code-mower board stop --repo "$BOARD_5333_REPO" --port 5333 --yes --json',
            boards,
        )
        self.assertIn('board_wait.py" gone 5332', boards)
        self.assertIn('board_wait.py" gone 5333', boards)
        self.assertIn('board_wait.py" serving \\', boards)
        self.assertIn(
            '"5332=codemower-ai/code-mower" "5333=$BOARD_5333_REPO"',
            boards,
        )
        self.assertIn('and row.get("repo") == expected_repo', boards)
        self.assertIn(
            'raise SystemExit("serving mode requires PORT=REPO for every port")',
            boards,
        )
        # A managed port is restarted in place, never replaced by a transient
        # `nohup ... serve`, and its status is verified before and after.
        self.assertIn("code-mower board service restart --repo codemower-ai/code-mower", boards)
        self.assertIn('code-mower board service restart --repo "$BOARD_5333_REPO"', boards)
        self.assertIn("--replace --json", boards)
        self.assertIn("code-mower board service status --port 5332 --json", boards)
        self.assertIn("code-mower board service status --port 5333 --json", boards)
        self.assertIn('test "$BOARD_5332_MODE_AFTER" = "$BOARD_5332_MODE"', boards)
        self.assertIn('test "$BOARD_5333_MODE_AFTER" = "$BOARD_5333_MODE"', boards)
        self.assertIn("code-mower board doctor", boards)
        self.assertNotIn("board reset --", boards)
        self.assertNotIn("pkill", boards)
        for port in ("5332", "5333"):
            with self.subTest(port=port):
                self.assertIn(port, boards)
        self.assertNotIn("5342", boards)
        self.assertNotIn("5344", boards)

    def test_runbook_board_service_mode_fails_closed_on_unclassifiable_status(self) -> None:
        runbook = self._runbook_section()
        boards = runbook.partition("### 15. Restart the reconciled Board inventory")[2]
        snippet = boards.partition('cat >"$RELEASE_ENV/board_service_mode.py" <<\'PY\'')[2]
        snippet = snippet.partition("\nPY\n")[0]
        snippet = snippet.rpartition("\nmain()")[0]
        namespace: dict[str, object] = {}
        exec(compile(snippet, "board_service_mode.py", "exec"), namespace)  # noqa: S102
        classify = namespace["main"]

        def run(port: str, payload: object) -> tuple[int, str]:
            out = StringIO()
            with mock.patch.object(sys, "argv", ["board_service_mode.py", port]), \
                mock.patch.object(sys, "stdin", StringIO(json.dumps(payload))), \
                redirect_stdout(out):
                try:
                    classify()
                    return 0, out.getvalue().strip()
                except SystemExit as exc:
                    return 1, str(exc)

        SCHEMA = "code_mower.boardServiceStatus.v1"

        code, result = run(
            "5332", {"schema": SCHEMA, "status": "not_installed", "services": []}
        )
        self.assertEqual((code, result), (0, "transient"))

        code, result = run(
            "5332",
            {"schema": SCHEMA, "status": "ok", "services": [{"port": 5332}]},
        )
        self.assertEqual((code, result), (0, "managed"))

        # A stale-but-installed binding is still managed; restart heals it.
        code, result = run(
            "5332",
            {"schema": SCHEMA, "status": "delayed_health_failed", "services": [{"port": 5332}]},
        )
        self.assertEqual((code, result), (0, "managed"))

        for label, payload in (
            ("unsupported_platform", {
                "schema": SCHEMA, "status": "unsupported_platform", "services": [],
            }),
            ("wrong_port_row", {
                "schema": SCHEMA, "status": "ok", "services": [{"port": 5333}],
            }),
            ("ambiguous_extra_row", {
                "schema": SCHEMA,
                "status": "ok",
                "services": [{"port": 5332}, {"port": 5332}],
            }),
            ("not_installed_with_a_row", {
                "schema": SCHEMA,
                "status": "not_installed",
                "services": [{"port": 5332}],
            }),
            # Unrelated or changed JSON must not be accepted just because it
            # happens to carry a matching status/services shape.
            ("wrong_schema", {
                "schema": "code_mower.somethingElse.v1",
                "status": "ok",
                "services": [{"port": 5332}],
            }),
            ("missing_schema", {"status": "ok", "services": [{"port": 5332}]}),
            # A non-dict row must not raise AttributeError from `.get`.
            ("non_dict_row", {"schema": SCHEMA, "status": "ok", "services": ["not-a-row"]}),
            ("non_dict_payload", ["not-an-object"]),
        ):
            with self.subTest(case=label):
                code, _ = run("5332", payload)
                self.assertEqual(code, 1)

    def test_release_readiness_requires_duplicate_identity_rejection(self) -> None:
        for assertion in (
            'if name in indexed:',
            'if check_id in indexed:',
            'if name in statuses:',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "if False:")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_requires_the_cloud_doctor_probe(self) -> None:
        for assertion in (
            'code-mower cloud doctor "$CLOUD_DOCTOR_BUNDLE_DIR"',
            '--probe-service --json >"$CLOUD_DIR/doctor.json"',
            'PASSING_CLOUD_CHECKS = ("endpoint", "service", "token")',
            'EXPECTED_CLOUD_CHECKS = frozenset(PASSING_CLOUD_CHECKS) | {"bundle"}',
            'if report.get("mode") != "cloud-doctor":',
            'if report.get("failures") != 0:',
            'problems.append(f"cloud doctor {name} check is {statuses.get(name)!r}")',
            'raise SystemExit(f"cloud service readiness is not a pass: {problems}")',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_requires_private_cloud_identifiers(self) -> None:
        runbook = self._runbook_section()

        self.assertNotIn("jeff-internal", runbook)
        self.assertNotIn("--install-id codex-code-mower", runbook)
        for assertion in (
            'test -n "$CODE_MOWER_CLOUD_TEAM_ID"',
            'test -n "$CODE_MOWER_INSTALL_ID"',
            '--install-id "$CODE_MOWER_INSTALL_ID"',
            '--team-id "$CODE_MOWER_CLOUD_TEAM_ID"',
        ):
            with self.subTest(assertion=assertion):
                self.assertIn(assertion, runbook)
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_rejects_printed_cloud_identifiers(self) -> None:
        for printed in (
            'echo "$CODE_MOWER_CLOUD_TEAM_ID"',
            'echo "$CODE_MOWER_INSTALL_ID"',
        ):
            with self.subTest(printed=printed):
                check = self._asserted_runbook_check(
                    lambda doc, printed=printed: doc.replace(
                        'test -n "$CODE_MOWER_INSTALL_ID"',
                        f'test -n "$CODE_MOWER_INSTALL_ID"\n{printed}',
                    )
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(printed, check["detail"]["forbidden_commands"])

    def test_release_readiness_requires_isolation_at_every_pip_site(self) -> None:
        runbook = self._runbook_section()
        sites = [
            (release_readiness._pip_command_kind(command), command)
            for command in release_readiness._shell_commands(runbook)
            if release_readiness._pip_command_kind(command)
        ]
        kinds = sorted(kind for kind, _ in sites)

        self.assertEqual(
            len(sites), release_readiness.PIP_ISOLATION_SITE_COUNT, sites
        )
        self.assertEqual(
            kinds, ["pip"] * 6 + ["pipx"] + ["rehearsal"] * 2
        )
        self.assertEqual(
            release_readiness._post_merge_pip_isolation_problems(runbook), []
        )

    def test_release_readiness_fails_when_a_pip_site_loses_isolation(self) -> None:
        mutations = (
            ("-u PIP_NO_INDEX", "", "does not set -u PIP_NO_INDEX"),
            ("PIP_CONFIG_FILE=/dev/null", "", "does not set PIP_CONFIG_FILE=/dev/null"),
            ("-m pip --isolated", "-m pip", "does not run an isolated pip"),
            ("--backend pip", "", "does not use the pip backend"),
            ("--pip-no-cache", "", "does not bypass the pip cache"),
        )
        for old, new, expected in mutations:
            with self.subTest(expected=expected):
                check = self._asserted_runbook_check(
                    lambda doc, old=old, new=new: doc.replace(old, new)
                )
                problems = check["detail"]["pip_isolation_problems"]

                self.assertEqual(check["status"], "fail")
                self.assertTrue(
                    any(problem.endswith(expected) for problem in problems), problems
                )

    def test_release_readiness_fails_when_a_pip_site_disappears(self) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                "PIP_CONFIG_FILE=/dev/null pipx install --force --backend pip",
                "PIP_CONFIG_FILE=/dev/null true",
            )
        )

        self.assertEqual(check["status"], "fail")
        self.assertIn(
            "expected 9 pip-backed commands, found 8",
            check["detail"]["pip_isolation_problems"],
        )

    def test_ordered_runbook_bash_blocks_declare_the_fail_fast_contract(self) -> None:
        blocks = re.findall(r"```bash\n(.*?)```", self._runbook_section(), flags=re.DOTALL)

        self.assertTrue(blocks)
        for index, block in enumerate(blocks, start=1):
            with self.subTest(block=index):
                self.assertEqual(block.splitlines()[0], "set -euo pipefail")

    def test_the_fail_fast_contract_stops_a_masked_assertion(self) -> None:
        script = 'test "a" = "b"\necho reached\n'
        masked = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        guarded = subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{script}"],
            capture_output=True,
            text=True,
        )

        self.assertEqual(masked.returncode, 0)
        self.assertNotEqual(guarded.returncode, 0)
        self.assertNotIn("reached", guarded.stdout)

    def test_release_readiness_fails_when_a_bash_block_loses_fail_fast(self) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                "set -euo pipefail\nRELEASE_EVENT_RUN_ID=",
                "RELEASE_EVENT_RUN_ID=",
            )
        )

        self.assertEqual(check["status"], "fail")
        self.assertTrue(
            any(
                "does not set -euo pipefail" in problem
                for problem in check["detail"]["gate_order_problems"]
            ),
            check["detail"]["gate_order_problems"],
        )

    def test_release_readiness_fails_when_release_notes_are_not_checkout_bound(
        self,
    ) -> None:
        for old, new in (
            (
                '--notes-file "$RELEASE_CHECKOUT/docs/v142-release-notes.md"',
                "--notes-file docs/v142-release-notes.md",
            ),
            (
                'problems.append("release body does not match the exact checkout release notes")',
                "pass",
            ),
            (
                'problems.append("release title is not the expected v1.4.2 title")',
                "pass",
            ),
        ):
            with self.subTest(old=old):
                check = self._asserted_runbook_check(
                    lambda doc, old=old, new=new: doc.replace(old, new)
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(old, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_cloud_identity_binding_is_deleted(
        self,
    ) -> None:
        for assertion in (
            ': "${CODE_MOWER_CLOUD_TEAM_ID:?private cloud team id is required}"',
            ': "${CODE_MOWER_INSTALL_ID:?private cloud install id is required}"',
            'case "$CODE_MOWER_CLOUD_TEAM_ID" in REPLACE_WITH_*) exit 1 ;; esac',
            'case "$CODE_MOWER_INSTALL_ID" in REPLACE_WITH_*) exit 1 ;; esac',
            'problems.append("the selected install profile stores a different install identity")',
            'problems.append("the selected install profile stores a different team identity")',
            'grep -q \'"cloud_identity": "bound"\' "$CLOUD_DIR/identity.json"',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "true")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_runbook_defines_every_variable_before_it_is_used(self) -> None:
        runbook = self._runbook_section()

        self.assertEqual(
            release_readiness._post_merge_variable_flow_problems(runbook), []
        )
        self.assertNotIn("CODE_MOWER_RELEASE_CHECKOUT", runbook)

    def test_release_readiness_fails_on_a_variable_used_before_assignment(
        self,
    ) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                '"$RELEASE_CHECKOUT/docs/v142-release-notes.md"',
                '"$CODE_MOWER_RELEASE_CHECKOUT/docs/v142-release-notes.md"',
            )
        )

        self.assertEqual(check["status"], "fail")
        self.assertTrue(
            any(
                "CODE_MOWER_RELEASE_CHECKOUT is used before" in problem
                for problem in check["detail"]["gate_order_problems"]
            ),
            check["detail"]["gate_order_problems"],
        )

    def test_release_readiness_fails_when_the_verified_artifact_map_is_bypassed(
        self,
    ) -> None:
        for assertion in (
            'PYPI_VERIFIED_MAP="$RELEASE_ENV/pypi-verified-artifacts.json"',
            'test ! -e "$PYPI_VERIFIED_MAP"',
            'problems.append("local artifacts differ from the PyPI-verified map")',
            'problems.append("release asset SHA-256 values differ from the PyPI-verified map")',
            "if remote_peeled_tag_sha(repo) != release_sha:",
            'problems.append("remote v1.4.2 tag does not peel to the exact release commit")',
            'assert_release_assets.py" pre-create',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "true")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_producer_owned_board_evidence_is_deleted(
        self,
    ) -> None:
        for assertion in (
            'problems.append("board snapshot does not report the inspected manifest identity")',
            'problems.append("board upload preview does not report the inspected manifest identity")',
            'problems.append("board applied upload does not report the previewed manifest identity")',
            '--require-head-sha "$RELEASE_SHA" --require-clean',
            'problems.append("board snapshot was not collected from the exact clean release checkout")',
            'problems.append("board event does not carry the release checkout provenance")',
            'raise SystemExit("a Board repository path does not match its paired slug")',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "true")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_ambient_cloud_overrides_are_kept(
        self,
    ) -> None:
        for assertion in (
            "env -u CODE_MOWER_CLOUD_TOKEN -u CODE_MOWER_CLOUD_ENDPOINT",
            'if resolution.source != "install_id":',
            'grep -q \'"source": "install_id"\' "$CLOUD_DIR/identity.json"',
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "true")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_runbook_dispatches_name_the_expected_release_commit(self) -> None:
        runbook = self._runbook_section()

        self.assertEqual(
            runbook.count('\n  -f expected_sha="$RELEASE_SHA"\n'),
            3,
            "every workflow_dispatch must name the exact release commit",
        )

    def test_release_readiness_fails_when_a_dispatch_drops_the_expected_sha(
        self,
    ) -> None:
        check = self._asserted_runbook_check(
            lambda doc: doc.replace('-f expected_sha="$RELEASE_SHA"', "")
        )

        self.assertEqual(check["status"], "fail")
        self.assertIn(
            '-f expected_sha="$RELEASE_SHA"', check["detail"]["missing_assertions"]
        )

    def _run_release_run_gate(self, run: dict, head_branch: str) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet("BUILD_JOBS")
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            stub = scratch / "gh"
            stub.write_text(
                "#!/bin/sh\n"
                f"cat {shlex.quote(str(scratch / 'run.json'))}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            (scratch / "run.json").write_text(json.dumps(run), encoding="utf-8")
            script = scratch / "assert_release_run.py"
            script.write_text(snippet, encoding="utf-8")
            return subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "codemower-ai/code-mower",
                    "4242",
                    "workflow_dispatch",
                    "c0ffee",
                    head_branch,
                    "success",
                    "skipped",
                ],
                capture_output=True,
                text=True,
                env={**os.environ, "PATH": f"{scratch}{os.pathsep}{os.environ['PATH']}"},
            )

    def _release_run_payload(self, head_branch: str) -> dict:
        return {
            "databaseId": 4242,
            "workflowName": "Code Mower Release",
            "headSha": "c0ffee",
            "headBranch": head_branch,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "url": "https://example.invalid/run/4242",
            "jobs": [
                {"name": "release-identity", "conclusion": "success"},
                {"name": "build-distributions", "conclusion": "success"},
                {"name": "verify-distributions", "conclusion": "success"},
                {"name": "publish-testpypi", "conclusion": "success"},
                {"name": "publish-pypi", "conclusion": "skipped"},
            ],
        }

    def test_release_run_gate_accepts_the_expected_tag_branch(self) -> None:
        completed = self._run_release_run_gate(
            self._release_run_payload("v1.4.2"), "v1.4.2"
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["head_branch"], "v1.4.2")

    def test_release_run_gate_rejects_another_tag_on_the_same_commit(self) -> None:
        completed = self._run_release_run_gate(
            self._release_run_payload("v1.4.2rc1"), "v1.4.2"
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("head branch is v1.4.2rc1, not v1.4.2", completed.stderr)

    def test_release_readiness_next_actions_supply_the_required_dispatch_sha(
        self,
    ) -> None:
        payload = release_readiness.render_release_readiness(ROOT)
        checks = {check["id"]: check for check in payload["checks"]}
        commands = {
            action["id"]: action["command"] for action in payload["next_actions"]
        }
        dispatches = [
            action
            for action in payload["next_actions"]
            if "gh workflow run release.yml" in action["command"]
        ]

        self.assertEqual(
            checks["release-workflow-next-actions-dispatchable"]["status"], "pass"
        )
        self.assertEqual(len(dispatches), 3)
        for action_id in (
            "dry-run-release-workflow",
            "publish-testpypi-candidate",
            "publish-pypi-release",
        ):
            with self.subTest(action=action_id):
                self.assertIn('-f expected_sha="$RELEASE_SHA"', commands[action_id])

    def test_release_readiness_rejects_a_dispatch_action_without_the_expected_sha(
        self,
    ) -> None:
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8"
        )
        payload = release_readiness.render_release_readiness(ROOT)

        for action in payload["next_actions"]:
            if "gh workflow run release.yml" not in action["command"]:
                continue
            with self.subTest(action=action["id"]):
                stripped = [
                    {
                        **action,
                        "command": action["command"].replace(
                            ' -f expected_sha="$RELEASE_SHA"', ""
                        ),
                    }
                ]

                self.assertEqual(
                    release_readiness._incomplete_dispatch_actions(workflow, stripped),
                    [f"{action['id']} omits -f expected_sha="],
                )

    def test_public_release_docs_dispatch_every_required_workflow_input(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8"
        )
        docs = {
            relative_path: (ROOT / relative_path).read_text(encoding="utf-8")
            for relative_path in release_readiness.RELEASE_DOC_PATHS
        }
        documented = {
            relative_path: release_readiness._documented_dispatch_commands(doc)
            for relative_path, doc in docs.items()
        }

        self.assertEqual(
            release_readiness._required_dispatch_inputs(workflow),
            ["candidate_run_id", "expected_sha"],
        )
        self.assertEqual(len(documented["docs/first-user-install-rehearsal.md"]), 2)
        self.assertEqual(len(documented["docs/pypi-release.md"]), 3)
        self.assertEqual(
            release_readiness._incomplete_documented_dispatches(workflow, docs), []
        )
        for relative_path, commands in documented.items():
            for position, command in enumerate(commands, start=1):
                with self.subTest(doc=relative_path, dispatch=position):
                    self.assertIn('-f expected_sha="$RELEASE_SHA"', command)

    def test_install_rehearsal_binds_the_exact_release_sha_before_dispatching(
        self,
    ) -> None:
        doc = (ROOT / "docs" / "first-user-install-rehearsal.md").read_text(
            encoding="utf-8"
        )
        binding = "RELEASE_SHA=\"$(git ls-remote \"https://github.com/$RELEASE_REPO.git\" \\"
        assertion = "printf '%s' \"$RELEASE_SHA\" | grep -Eq '^[0-9a-f]{40}$'"

        self.assertIn(binding, doc)
        self.assertIn(assertion, doc)
        self.assertLess(doc.index(assertion), doc.index("gh workflow run release.yml"))

    def test_release_readiness_rejects_documented_dispatches_without_expected_sha(
        self,
    ) -> None:
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8"
        )
        for relative_path in (
            "docs/first-user-install-rehearsal.md",
            "docs/pypi-release.md",
        ):
            with self.subTest(doc=relative_path):
                docs = {
                    path: (ROOT / path).read_text(encoding="utf-8")
                    for path in release_readiness.RELEASE_DOC_PATHS
                }
                for pattern in (
                    ' \\\n  -f expected_sha="$RELEASE_SHA"',
                    ' -f expected_sha="$RELEASE_SHA"',
                ):
                    if pattern in docs[relative_path]:
                        docs[relative_path] = docs[relative_path].replace(
                            pattern, "", 1
                        )
                        break
                problems = release_readiness._incomplete_documented_dispatches(
                    workflow, docs
                )

                self.assertEqual(
                    problems, [f"{relative_path} dispatch 1 omits -f expected_sha="]
                )
                with mock.patch.object(
                    release_readiness, "_release_docs", return_value=docs
                ):
                    payload = release_readiness.render_release_readiness(ROOT)
                checks = {check["id"]: check for check in payload["checks"]}

                self.assertEqual(
                    checks["release-workflow-next-actions-dispatchable"]["status"],
                    "fail",
                )

    def _run_release_assets_gate(
        self, mutate: Callable[[Path], None] | None = None
    ) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet('EXPECTED_TITLE = "Code Mower v1.4.2"')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "checkout"
            (checkout / "docs").mkdir(parents=True)
            (checkout / "docs" / "v142-release-notes.md").write_text(
                "Code Mower v1.4.2 release notes\n", encoding="utf-8"
            )

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(checkout), *args],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init")
            git("config", "user.email", "release@example.invalid")
            git("config", "user.name", "Release Bot")
            # This temporary repository must not inherit an operator's global
            # signing settings, which would make tag and commit creation
            # prompt or fail here without saying anything about the runbook.
            git("config", "tag.gpgSign", "false")
            git("config", "commit.gpgSign", "false")
            git("add", "docs/v142-release-notes.md")
            git("commit", "-m", "notes")
            git("tag", "v1.4.2")
            release_sha = git("rev-parse", "HEAD")
            dist = root / "dist"
            dist.mkdir()
            verified_map = {}
            for name in (
                "code_mower-1.4.2-py3-none-any.whl",
                "code_mower-1.4.2.tar.gz",
            ):
                artifact = dist / name
                artifact.write_bytes(name.encode("utf-8"))
                verified_map[name] = hashlib.sha256(
                    artifact.read_bytes()
                ).hexdigest()
            verified_path = root / "pypi-verified-artifacts.json"
            verified_path.write_text(json.dumps(verified_map), encoding="utf-8")
            stub_dir = root / "bin"
            stub_dir.mkdir()
            stub = stub_dir / "gh"
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f'printf \'{{"object": {{"type": "commit", "sha": "{release_sha}"}}}}\'\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)
            if mutate is not None:
                mutate(checkout)
            script = root / "assert_release_assets.py"
            script.write_text(snippet, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(script), "pre-create"],
                cwd=checkout,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
                    "REPO": "codemower-ai/code-mower",
                    "RELEASE_SHA": release_sha,
                    "PYPI_VERIFIED_MAP": str(verified_path),
                    "PROD_DIST_DIR": str(dist),
                    "RELEASE_CHECKOUT": str(checkout),
                },
            )

    def test_pre_create_gate_accepts_the_exact_clean_release_checkout(self) -> None:
        completed = self._run_release_assets_gate()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["checkout_match"])
        self.assertTrue(payload["notes_present"])

    def test_pre_create_gate_is_hermetic_under_global_tag_signing(self) -> None:
        with tempfile.TemporaryDirectory() as config_home:
            global_config = Path(config_home) / "gitconfig"
            global_config.write_text(
                "[tag]\n\tgpgSign = true\n[commit]\n\tgpgSign = true\n",
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_GLOBAL": str(global_config),
                    "GIT_CONFIG_SYSTEM": os.devnull,
                },
            ):
                completed = self._run_release_assets_gate()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(json.loads(completed.stdout)["checkout_match"])

    def test_pre_create_gate_rejects_a_late_release_checkout_mutation(self) -> None:
        cases = {
            "modified notes": (
                lambda checkout: (checkout / "docs" / "v142-release-notes.md").write_text(
                    "rewritten notes\n", encoding="utf-8"
                ),
                "release checkout has uncommitted or untracked changes",
            ),
            "untracked file": (
                lambda checkout: (checkout / "docs" / "extra.md").write_text(
                    "untracked\n", encoding="utf-8"
                ),
                "release checkout has uncommitted or untracked changes",
            ),
            "moved head": (
                lambda checkout: self._advance_checkout_head(checkout),
                "release checkout is not the exact release commit",
            ),
        }
        for label, (mutate, expected) in cases.items():
            with self.subTest(case=label):
                completed = self._run_release_assets_gate(mutate)

                self.assertNotEqual(completed.returncode, 0, completed.stdout)
                self.assertIn(expected, completed.stderr)
                self.assertNotIn("sha256_match", completed.stdout)

    def _advance_checkout_head(self, checkout: Path) -> None:
        (checkout / "docs" / "later.md").write_text("later\n", encoding="utf-8")
        for args in (
            ("add", "docs/later.md"),
            ("commit", "-m", "later"),
        ):
            subprocess.run(
                ["git", "-C", str(checkout), *args],
                check=True,
                capture_output=True,
                text=True,
            )

    def test_release_readiness_fails_when_the_late_release_checkout_gate_is_deleted(
        self,
    ) -> None:
        for assertion in (
            'test -s "$RELEASE_CHECKOUT/docs/v142-release-notes.md"',
            'problems.append("release checkout is not the exact release commit")',
            'problems.append("release checkout has uncommitted or untracked changes")',
            'problems.append("release notes in the exact checkout are empty")',
            "notes_path = checkout / RELEASE_NOTES_RELPATH",
        ):
            with self.subTest(assertion=assertion):
                check = self._asserted_runbook_check(
                    lambda doc, assertion=assertion: doc.replace(assertion, "true")
                )

                self.assertEqual(check["status"], "fail")
                self.assertIn(assertion, check["detail"]["missing_assertions"])

    def test_release_readiness_fails_when_the_late_gate_moves_behind_the_release(
        self,
    ) -> None:
        runbook = self._runbook_section()
        self.assertEqual(
            release_readiness._release_create_binding_problems(runbook, "v1.4.2"), []
        )

        check = self._asserted_runbook_check(
            lambda doc: doc.replace(
                'test -s "$RELEASE_CHECKOUT/docs/v142-release-notes.md"\n'
                'test -s "$PYPI_VERIFIED_MAP"\n'
                'if gh release view v1.4.2 --repo "$REPO" >/dev/null 2>&1; then',
                'test -s "$RELEASE_CHECKOUT/docs/v142-release-notes.md"\n'
                'test -s "$PYPI_VERIFIED_MAP"\n'
                'echo "about to release"\n'
                'if gh release view v1.4.2 --repo "$REPO" >/dev/null 2>&1; then',
            )
        )

        self.assertEqual(check["status"], "fail")
        self.assertTrue(
            any(
                "not re-bound immediately" in problem
                for problem in check["detail"]["gate_order_problems"]
            ),
            check["detail"]["gate_order_problems"],
        )

    def _runbook_python_snippet(self, marker: str) -> str:
        snippets = [
            snippet
            for snippet in re.findall(
                r"<<'PY'\n(.*?)\nPY\n", self._runbook_section(), flags=re.DOTALL
            )
            if marker in snippet
        ]
        self.assertEqual(len(snippets), 1, f"expected one snippet with {marker!r}")
        return snippets[0]

    def _run_runbook_snippet(
        self, snippet: str, env: dict[str, str]
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True,
            text=True,
            env={**os.environ, **env},
        )

    def _campaign_watch_payload(self) -> dict:
        return {
            "schema": "code_mower.releaseCampaignWatch.v1",
            "mode": "release-campaign-watch",
            "campaign_id": "campaign-v1.4.2",
            "release_tag": "v1.4.2",
            "package_identity": "code-mower",
            "qualification_context": "cold_install",
            "status": "complete",
            "stop_reason": "complete",
            "providers": [
                {
                    "provider": name,
                    "posture": "required",
                    "state": "complete",
                    "error": None,
                }
                for name in ("claude", "codex")
            ],
        }

    def _campaign_lane_payload(self, provider: str) -> dict:
        lane = {
            "provider": provider,
            "posture": "required",
            "state": "complete",
            "dispatch_mode": "applied",
            "error": None,
            "adoption_result": {
                "schema": "code_mower.adoptionResult.v1",
                "provider": provider,
                "release_tag": "v1.4.2",
                "package_identity": "code-mower",
                "normalized_version": "1.4.2",
                "qualification_context": "cold_install",
                "outcome": "pass",
            },
        }
        if provider == "devin":
            lane["driver"] = "hosted_bridge"
            lane["transport_verified"] = True
            lane["dispatch_ref"] = {"transport_kind": "devin_api_v3"}
        return lane

    def _campaign_status_payload(self) -> dict:
        return {
            "schema": "code_mower.releaseCampaign.v1",
            "campaign_id": "campaign-v1.4.2",
            "release_tag": "v1.4.2",
            "package_identity": "code-mower",
            "package_spec": "code-mower==1.4.2",
            "normalized_version": "1.4.2",
            "qualification_context": "cold_install",
            "package_source": "pypi",
            "repo_slug": "codemower-ai/code-mower",
            "status": "complete",
            "dry_run": False,
            "provider_posture_configured": True,
            "providers": [
                self._campaign_lane_payload(name)
                for name in ("claude", "codex")
            ],
        }

    def _run_campaign_gate(
        self, watch: dict, status: dict
    ) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet("exact_provider_rows")
        with tempfile.TemporaryDirectory() as tmp:
            campaign_dir = Path(tmp)
            (campaign_dir / "watch.json").write_text(
                json.dumps(watch), encoding="utf-8"
            )
            (campaign_dir / "status.json").write_text(
                json.dumps(status), encoding="utf-8"
            )
            return self._run_runbook_snippet(
                snippet, {"CAMPAIGN_DIR": str(campaign_dir)}
            )

    def test_runbook_campaign_gate_accepts_the_required_campaign(self) -> None:
        result = self._run_campaign_gate(
            self._campaign_watch_payload(), self._campaign_status_payload()
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["campaign"], "complete")

    def test_runbook_campaign_gate_rejects_a_passing_duplicate_lane(self) -> None:
        for surface in ("watch", "status"):
            with self.subTest(surface=surface):
                watch = self._campaign_watch_payload()
                status = self._campaign_status_payload()
                if surface == "watch":
                    failing = dict(watch["providers"][1], state="error", error="boom")
                    watch["providers"] = [
                        watch["providers"][0],
                        watch["providers"][1],
                        failing,
                        watch["providers"][1],
                    ]
                else:
                    failing = dict(status["providers"][1], state="error", error="boom")
                    status["providers"] = [
                        status["providers"][0],
                        status["providers"][1],
                        failing,
                        status["providers"][1],
                    ]

                result = self._run_campaign_gate(watch, status)

                self.assertEqual(result.returncode, 1)
                self.assertIn("appears more than once", result.stderr)

    def test_runbook_campaign_gate_rejects_malformed_or_unknown_rows(self) -> None:
        cases = {
            "malformed": ["claude", {"provider": "codex"}, {"provider": "devin"}],
            "unknown": [
                {"provider": "gemini"},
                {"provider": "codex"},
                {"provider": "devin"},
            ],
            "missing": [{"provider": "codex"}, {"provider": "devin"}],
        }
        for label, rows in cases.items():
            with self.subTest(rows=label):
                status = self._campaign_status_payload()
                status["providers"] = rows

                result = self._run_campaign_gate(
                    self._campaign_watch_payload(), status
                )

                self.assertEqual(result.returncode, 1)
                self.assertIn("campaign provider", result.stderr)

    def test_runbook_campaign_gate_rejects_an_unbound_adoption_result(self) -> None:
        for field, value in (
            ("provider", "claude"),
            ("qualification_context", "warm_install"),
        ):
            with self.subTest(field=field):
                status = self._campaign_status_payload()
                status["providers"][1]["adoption_result"][field] = value

                result = self._run_campaign_gate(
                    self._campaign_watch_payload(), status
                )

                self.assertEqual(result.returncode, 1)
                self.assertIn("codex lane result", result.stderr)

    def _board_doctor_report(
        self, repo: str, *, owner_queue: str = "pass", status: str | None = None
    ) -> dict:
        checks = [
            {"id": check_id, "status": "pass"}
            for check_id in (
                "repo.path",
                "github.remote",
                "gate.health",
                "store.events",
                "agent.adapters",
                "spend.timeline",
            )
        ]
        checks.append({"id": "owner.queue", "status": owner_queue})
        return {
            "schema": "code_mower.boardDoctor.v1",
            "repo": repo,
            "status": status or owner_queue,
            "checks": checks,
        }

    def _run_board_doctor_gate(
        self, reports: dict[str, dict]
    ) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet("exact_doctor_checks")
        with tempfile.TemporaryDirectory() as tmp:
            doctor_dir = Path(tmp)
            for port, report in reports.items():
                (doctor_dir / f"{port}.json").write_text(
                    json.dumps(report), encoding="utf-8"
                )
            return self._run_runbook_snippet(
                snippet,
                {
                    "BOARD_DOCTOR_DIR": str(doctor_dir),
                    "BOARD_5332_REPO": "codemower-ai/code-mower",
                    "BOARD_5333_REPO": "private-owner/second",
                },
            )

    def _board_doctor_reports(self, **overrides: dict) -> dict[str, dict]:
        reports = {
            "5332": self._board_doctor_report("codemower-ai/code-mower"),
            "5333": self._board_doctor_report("private-owner/second"),
        }
        reports.update(overrides)
        return reports

    def test_runbook_board_doctor_gate_allows_only_a_queued_owner_warning(self) -> None:
        passing = self._run_board_doctor_gate(self._board_doctor_reports())
        warned = self._run_board_doctor_gate(
            self._board_doctor_reports(
                **{
                    "5333": self._board_doctor_report(
                        "private-owner/second", owner_queue="warn"
                    )
                }
            )
        )

        self.assertEqual(passing.returncode, 0, passing.stderr)
        self.assertEqual(warned.returncode, 0, warned.stderr)
        self.assertEqual(
            json.loads(warned.stdout)["board_doctors_release_ready"],
            ["5332", "5333"],
        )

    def test_runbook_board_doctor_gate_rejects_unrelated_degradation(self) -> None:
        degraded = self._board_doctor_report("private-owner/second")
        degraded["checks"][2]["status"] = "warn"
        degraded["status"] = "warn"

        result = self._run_board_doctor_gate(
            self._board_doctor_reports(**{"5333": degraded})
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("gate.health", result.stderr)

    def test_runbook_board_doctor_gate_requires_the_owner_queue_verdict(self) -> None:
        mismatched = self._board_doctor_report(
            "private-owner/second", owner_queue="warn", status="pass"
        )

        result = self._run_board_doctor_gate(
            self._board_doctor_reports(**{"5333": mismatched})
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("expected 'warn'", result.stderr)

    def test_runbook_board_doctor_gate_rejects_a_passing_duplicate_check(self) -> None:
        duplicated = self._board_doctor_report("private-owner/second")
        duplicated["checks"].insert(0, {"id": "gate.health", "status": "fail"})

        result = self._run_board_doctor_gate(
            self._board_doctor_reports(**{"5333": duplicated})
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("appears more than once", result.stderr)

    def test_runbook_board_doctor_gate_rejects_an_incomplete_inventory(self) -> None:
        cases = {}
        missing = self._board_doctor_report("private-owner/second")
        missing["checks"] = missing["checks"][1:]
        cases["missing"] = missing
        unknown = self._board_doctor_report("private-owner/second")
        unknown["checks"].append({"id": "owner.mood", "status": "pass"})
        cases["unknown"] = unknown
        malformed = self._board_doctor_report("private-owner/second")
        malformed["checks"].append("gate.health=pass")
        cases["malformed"] = malformed

        for label, report in cases.items():
            with self.subTest(report=label):
                result = self._run_board_doctor_gate(
                    self._board_doctor_reports(**{"5333": report})
                )

                self.assertEqual(result.returncode, 1)
                self.assertIn("5333 doctor", result.stderr)

    def _cloud_doctor_report(self, checks: list[dict] | None = None, **overrides) -> dict:
        report = {
            "mode": "cloud-doctor",
            "status": "pass",
            "failures": 0,
            "warnings": 1,
            "checks": checks
            if checks is not None
            else [
                {"name": "endpoint", "status": "pass"},
                {"name": "service", "status": "pass"},
                {"name": "token", "status": "pass"},
                {"name": "bundle", "status": "warn"},
            ],
        }
        report.update(overrides)
        return report

    def _run_cloud_doctor_gate(self, report: dict) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet("PASSING_CLOUD_CHECKS")
        with tempfile.TemporaryDirectory() as tmp:
            cloud_dir = Path(tmp)
            (cloud_dir / "doctor.json").write_text(
                json.dumps(report), encoding="utf-8"
            )
            return self._run_runbook_snippet(snippet, {"CLOUD_DIR": str(cloud_dir)})

    def test_runbook_cloud_doctor_gate_tolerates_the_missing_bundle_warning(self) -> None:
        result = self._run_cloud_doctor_gate(self._cloud_doctor_report())

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["cloud_doctor"], "pass")

    def test_runbook_cloud_doctor_gate_rejects_a_degraded_service(self) -> None:
        cases = {
            "mode": self._cloud_doctor_report(mode="cloud-dogfood"),
            "status": self._cloud_doctor_report(status="fail"),
            "failures": self._cloud_doctor_report(failures=1),
            "service": self._cloud_doctor_report(
                [
                    {"name": "endpoint", "status": "pass"},
                    {"name": "service", "status": "fail"},
                    {"name": "token", "status": "pass"},
                ]
            ),
            "missing": self._cloud_doctor_report(
                [
                    {"name": "endpoint", "status": "pass"},
                    {"name": "token", "status": "pass"},
                ]
            ),
            "duplicate": self._cloud_doctor_report(
                [
                    {"name": "endpoint", "status": "pass"},
                    {"name": "service", "status": "fail"},
                    {"name": "service", "status": "pass"},
                    {"name": "token", "status": "pass"},
                ]
            ),
        }
        for label, report in cases.items():
            with self.subTest(report=label):
                result = self._run_cloud_doctor_gate(report)

                self.assertEqual(result.returncode, 1)
                self.assertIn("cloud", result.stderr)

    def _board_snapshot_fixtures(self) -> tuple[dict, dict, dict, dict]:
        snapshot = {
            "mode": "cloud-board-snapshot",
            "status": "dry_run",
            "repo_slug": "codemower-ai/code-mower",
            "event_count": 1,
            "export": {"event_types": {"board_snapshot": 1}, "included_reports": 0},
            "git": dict(BOARD_GATE_PROVENANCE),
            "upload": {"endpoint": CLOUD_ENDPOINT},
            "doctor": {
                "mode": "cloud-doctor",
                "status": "pass",
                "failures": 0,
                "endpoint": CLOUD_ENDPOINT,
                "checks": [
                    {"name": "endpoint", "status": "pass"},
                    {"name": "service", "status": "skip"},
                    {"name": "token", "status": "pass"},
                    {"name": "bundle", "status": "pass"},
                    {"name": "model-provenance", "status": "pass"},
                ],
            },
        }
        manifest = {
            "schema": "code_mower.cloudBenchmarkBundle.v1",
            "repo_slug": "codemower-ai/code-mower",
            "included_reports": 0,
            "events": [
                {
                    "schema": "code_mower.benchmarkEvent.v1",
                    "event_id": "evt-board-1",
                    "event_type": "board_snapshot",
                    "repo_slug": "codemower-ai/code-mower",
                    "dimensions": {
                        "snapshot_schema": "code_mower.cloudBoardSnapshot.v1",
                        "source_git": dict(BOARD_GATE_PROVENANCE),
                    },
                }
            ],
        }
        preview = {
            "mode": "cloud-upload-dry-run",
            "would_upload": False,
            "requires_yes": True,
            "upload_mode": "metadata_only",
            "report_count": 0,
            "event_count": 1,
            "endpoint": CLOUD_ENDPOINT,
        }
        applied = {
            "mode": "cloud-upload",
            "status": 200,
            "endpoint": CLOUD_ENDPOINT,
        }
        return snapshot, manifest, preview, applied

    def _run_board_snapshot_gate(
        self,
        snapshot: dict,
        manifest: dict,
        preview: dict,
        applied: dict,
        *,
        phase: str = "preflight",
        snapshot_identity: dict | None = None,
        preview_identity: dict | None = None,
        preview_swap: dict | None = None,
        pre_apply_swap: dict | None = None,
        during_apply_swap: dict | None = None,
    ) -> subprocess.CompletedProcess:
        marker = (
            "board snapshot preview is not an acceptable payload"
            if phase == "preflight"
            else "board snapshot upload is not a verified"
        )
        snippet = self._runbook_python_snippet(marker)
        with tempfile.TemporaryDirectory() as tmp:
            cloud_dir = Path(tmp) / "cloud"
            bundle_dir = Path(tmp) / "bundle"
            cloud_dir.mkdir()
            bundle_dir.mkdir()
            (cloud_dir / "doctor.json").write_text(
                json.dumps({"endpoint": CLOUD_ENDPOINT}), encoding="utf-8"
            )
            (cloud_dir / "board-snapshot.json").write_text(
                json.dumps(snapshot), encoding="utf-8"
            )
            (cloud_dir / "board-preview.json").write_text(
                json.dumps(preview), encoding="utf-8"
            )
            (cloud_dir / "board-applied.json").write_text(
                json.dumps(applied), encoding="utf-8"
            )
            manifest_path = bundle_dir / "code-mower-cloud-bundle.json"

            def write_digest(name: str) -> str:
                digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
                (cloud_dir / name).write_text(
                    f"{digest}  {manifest_path}\n", encoding="utf-8"
                )
                return digest

            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            reported = _reported_manifest_identity(manifest_path.read_bytes())
            snapshot = {**snapshot, "manifest": snapshot_identity or reported}
            preview = {**preview, "manifest": preview_identity or reported}
            (cloud_dir / "board-snapshot.json").write_text(
                json.dumps(snapshot), encoding="utf-8"
            )
            (cloud_dir / "board-preview.json").write_text(
                json.dumps(preview), encoding="utf-8"
            )
            write_digest("board-bundle-before-preview.sha256")
            if preview_swap is not None:
                manifest_path.write_text(json.dumps(preview_swap), encoding="utf-8")
            previewed = write_digest("board-bundle-after-preview.sha256")
            (cloud_dir / "board-preflight.json").write_text(
                json.dumps(
                    {
                        "board_preview": "accepted",
                        "previewed_digest": previewed,
                        "previewed_identity": preview_identity or reported,
                    }
                ),
                encoding="utf-8",
            )
            (cloud_dir / "board-applied.json").write_text(
                json.dumps({**applied, "manifest": preview_identity or reported}),
                encoding="utf-8",
            )
            if pre_apply_swap is not None:
                manifest_path.write_text(json.dumps(pre_apply_swap), encoding="utf-8")
            write_digest("board-bundle-before-apply.sha256")
            if during_apply_swap is not None:
                manifest_path.write_text(
                    json.dumps(during_apply_swap), encoding="utf-8"
                )
            write_digest("board-bundle-after-apply.sha256")
            return self._run_runbook_snippet(
                snippet,
                {
                    "CLOUD_DIR": str(cloud_dir),
                    "BOARD_SNAPSHOT_DIR": str(bundle_dir),
                    "RELEASE_SHA": BOARD_GATE_PROVENANCE["head_sha"],
                },
            )

    def test_runbook_board_snapshot_gate_accepts_the_release_bundle(self) -> None:
        fixtures = self._board_snapshot_fixtures()

        preflight = self._run_board_snapshot_gate(*fixtures)
        applied = self._run_board_snapshot_gate(*fixtures, phase="applied")

        self.assertEqual(preflight.returncode, 0, preflight.stderr)
        self.assertEqual(json.loads(preflight.stdout)["board_preview"], "accepted")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(json.loads(applied.stdout)["board_upload"], "accepted")

    def test_runbook_board_snapshot_gate_rejects_foreign_checkout_provenance(
        self,
    ) -> None:
        snapshot, manifest, preview, applied = self._board_snapshot_fixtures()
        wrong_head = copy.deepcopy(snapshot)
        wrong_head["git"]["head_sha"] = "c" * 40
        dirty = copy.deepcopy(snapshot)
        dirty["git"].update({"clean": False, "dirty_entry_count": 2})

        for mutated in (wrong_head, dirty):
            with self.subTest(head=mutated["git"]["head_sha"]):
                result = self._run_board_snapshot_gate(
                    mutated, manifest, preview, applied
                )

                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    "board snapshot was not collected from the exact clean "
                    "release checkout",
                    result.stderr,
                )

    def test_runbook_board_snapshot_gate_rejects_producer_identity_disagreement(
        self,
    ) -> None:
        snapshot, manifest, preview, applied = self._board_snapshot_fixtures()
        other = copy.deepcopy(manifest)
        other["events"][0]["event_id"] = "evt-board-2"
        substituted = _reported_manifest_identity(
            json.dumps(other).encode("utf-8")
        )

        snapshot_mismatch = self._run_board_snapshot_gate(
            snapshot, manifest, preview, applied, snapshot_identity=substituted
        )
        preview_mismatch = self._run_board_snapshot_gate(
            snapshot, manifest, preview, applied, preview_identity=substituted
        )

        self.assertEqual(snapshot_mismatch.returncode, 1)
        self.assertIn(
            "board snapshot does not report the inspected manifest identity",
            snapshot_mismatch.stderr,
        )
        self.assertEqual(preview_mismatch.returncode, 1)
        self.assertIn(
            "board upload preview does not report the inspected manifest identity",
            preview_mismatch.stderr,
        )

    def test_runbook_board_snapshot_gate_rejects_a_swapped_bundle(self) -> None:
        snapshot, manifest, preview, applied = self._board_snapshot_fixtures()
        swapped = copy.deepcopy(manifest)
        swapped["events"][0]["event_id"] = "evt-board-2"

        during_preview = self._run_board_snapshot_gate(
            snapshot, manifest, preview, applied, preview_swap=swapped
        )
        before_apply = self._run_board_snapshot_gate(
            snapshot,
            manifest,
            preview,
            applied,
            phase="applied",
            pre_apply_swap=swapped,
        )
        during_apply = self._run_board_snapshot_gate(
            snapshot,
            manifest,
            preview,
            applied,
            phase="applied",
            during_apply_swap=swapped,
        )

        self.assertEqual(during_preview.returncode, 1)
        self.assertIn(
            "board bundle changed while the preview was generated",
            during_preview.stderr,
        )
        for result in (before_apply, during_apply):
            self.assertEqual(result.returncode, 1)
            self.assertIn(
                "board bundle changed between the preview and the applied upload",
                result.stderr,
            )

    def test_runbook_board_snapshot_gate_rejects_a_nested_doctor_failure(self) -> None:
        snapshot, manifest, preview, applied = self._board_snapshot_fixtures()
        cases = {}
        for label, status in (("failed", "fail"), ("warned", "warn")):
            degraded = copy.deepcopy(snapshot)
            degraded["doctor"]["checks"][4]["status"] = status
            cases[label] = degraded
        probing = copy.deepcopy(snapshot)
        probing["doctor"]["checks"][1]["status"] = "pass"
        cases["service_not_skipped"] = probing
        missing = copy.deepcopy(snapshot)
        missing["doctor"]["checks"] = missing["doctor"]["checks"][:4]
        cases["missing"] = missing
        unknown = copy.deepcopy(snapshot)
        unknown["doctor"]["checks"].append({"name": "owner.mood", "status": "pass"})
        cases["unknown"] = unknown
        duplicate = copy.deepcopy(snapshot)
        duplicate["doctor"]["checks"].insert(0, {"name": "token", "status": "fail"})
        cases["duplicate"] = duplicate
        malformed = copy.deepcopy(snapshot)
        malformed["doctor"]["checks"].append("token=pass")
        cases["malformed"] = malformed
        elsewhere = copy.deepcopy(snapshot)
        elsewhere["doctor"]["endpoint"] = "https://other.example.invalid"
        cases["endpoint"] = elsewhere

        for label, candidate in cases.items():
            with self.subTest(doctor=label):
                result = self._run_board_snapshot_gate(
                    candidate, manifest, preview, applied
                )

                self.assertEqual(result.returncode, 1)
                self.assertIn("board snapshot doctor", result.stderr)

    def test_runbook_board_snapshot_gate_rejects_an_extra_event(self) -> None:
        snapshot, manifest, preview, applied = self._board_snapshot_fixtures()
        padded = copy.deepcopy(manifest)
        padded["events"].append("board_snapshot")

        result = self._run_board_snapshot_gate(snapshot, padded, preview, applied)

        self.assertEqual(result.returncode, 1)
        self.assertIn("exactly one structured event", result.stderr)

    def test_runbook_board_snapshot_gate_rejects_another_repository(self) -> None:
        snapshot, manifest, preview, applied = self._board_snapshot_fixtures()
        foreign_manifest = copy.deepcopy(manifest)
        foreign_manifest["repo_slug"] = "private-owner/second"
        foreign_event = copy.deepcopy(manifest)
        foreign_event["events"][0]["repo_slug"] = "private-owner/second"

        for label, candidate in (
            ("bundle", foreign_manifest),
            ("event", foreign_event),
        ):
            with self.subTest(surface=label):
                result = self._run_board_snapshot_gate(
                    snapshot, candidate, preview, applied
                )

                self.assertEqual(result.returncode, 1)
                self.assertIn(
                    f"board {label} is not bound to the release repository",
                    result.stderr,
                )

    def test_runbook_board_snapshot_gate_rejects_uncorrelated_previews(self) -> None:
        snapshot, manifest, preview, applied = self._board_snapshot_fixtures()
        cases = {
            "event_count": dict(preview, event_count=2),
        }
        for label, candidate in cases.items():
            with self.subTest(preview=label):
                result = self._run_board_snapshot_gate(
                    snapshot, manifest, candidate, applied
                )

                self.assertEqual(result.returncode, 1)
                self.assertIn("board preview event", result.stderr)

    def test_public_support_docs_are_packaged_and_privacy_forward(self) -> None:
        manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        support = (ROOT / "SUPPORT.md").read_text(encoding="utf-8")
        conduct = (ROOT / "CODE_OF_CONDUCT.md").read_text(encoding="utf-8")

        self.assertIn("include CODE_OF_CONDUCT.md", manifest)
        self.assertIn("include SUPPORT.md", manifest)
        self.assertIn("[Support](https://github.com/codemower-ai/code-mower/blob/main/SUPPORT.md)", readme)
        self.assertIn("[Security Policy](https://github.com/codemower-ai/code-mower/blob/main/SECURITY.md)", readme)
        self.assertIn("[Code of Conduct](https://github.com/codemower-ai/code-mower/blob/main/CODE_OF_CONDUCT.md)", readme)
        for text in (support, conduct):
            lowered = text.lower()
            self.assertIn("private source", lowered)
            self.assertIn("credentials", lowered)
        self.assertIn("raw model transcripts", support.lower())
        self.assertIn("raw model transcripts", conduct.lower())

    def test_public_hygiene_checks_fail_when_docs_or_links_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "README.md").write_text("No public support links yet.\n", encoding="utf-8")

            payload = release_readiness.render_release_readiness(repo)

        check_ids = {check["id"]: check for check in payload["checks"]}
        self.assertEqual(check_ids["public-maintainer-docs"]["status"], "fail")
        self.assertIn(
            "SUPPORT.md",
            check_ids["public-maintainer-docs"]["detail"]["missing_docs"],
        )
        self.assertEqual(check_ids["public-docs-linked-from-readme"]["status"], "fail")
        self.assertEqual(check_ids["public-support-redaction-guidance"]["status"], "fail")

    def test_public_doc_link_resolves_the_destination_to_the_actual_document(
        self,
    ) -> None:
        accepted = {
            "relative": "SUPPORT.md",
            "relative_dot_slash": "./SUPPORT.md",
            "relative_traversal_that_lands_on_the_file": "docs/../SUPPORT.md",
            "relative_trailing_slash": "SUPPORT.md/",
            "relative_fragment": "SUPPORT.md#getting-help",
            "relative_query": "SUPPORT.md?plain=1",
            "absolute_blob": (
                "https://github.com/codemower-ai/code-mower/blob/main/SUPPORT.md"
            ),
            "absolute_blob_on_a_tag": (
                "https://github.com/codemower-ai/code-mower/blob/v1.4.2/SUPPORT.md"
            ),
            "absolute_raw": (
                "https://github.com/codemower-ai/code-mower/raw/main/SUPPORT.md"
            ),
            "absolute_query": (
                "https://github.com/codemower-ai/code-mower/blob/main/SUPPORT.md?plain=1"
            ),
            "absolute_fragment": (
                "https://github.com/codemower-ai/code-mower/blob/main/"
                "SUPPORT.md#getting-help"
            ),
        }
        for label, destination in accepted.items():
            with self.subTest(accepted=label):
                self.assertTrue(
                    release_readiness._links_to_repository_doc(
                        f"See [Support]({destination}) for help.\n",
                        "Support",
                        "SUPPORT.md",
                    )
                )

        rejected = {
            # A nested path is a different document, and nothing in this
            # repository puts SUPPORT.md under docs/.
            "nested_relative_path_that_does_not_exist": "docs/SUPPORT.md",
            "nested_absolute_path_that_does_not_exist": (
                "https://github.com/codemower-ai/code-mower/blob/main/docs/SUPPORT.md"
            ),
            # An unrelated URL that merely ends in the required filename.
            "unrelated_host": "https://example.com/SUPPORT.md",
            "unrelated_host_nested": "https://example.com/code-mower/SUPPORT.md",
            "another_github_owner": (
                "https://github.com/someone-else/code-mower/blob/main/SUPPORT.md"
            ),
            "another_github_repository": (
                "https://github.com/codemower-ai/other-repo/blob/main/SUPPORT.md"
            ),
            "scheme_relative": "//github.com/codemower-ai/code-mower/blob/main/SUPPORT.md",
            # GitHub does not resolve a site-root path against the repository.
            "site_root": "/SUPPORT.md",
            # Names that merely end in the required one.
            "sibling_suffix": "OTHER_SUPPORT.md",
            "nested_sibling_suffix": "docs/OTHER_SUPPORT.md",
            "deeply_nested_sibling_suffix": "nested/docs/OTHER_SUPPORT.md",
            "sibling_suffix_fragment": "OTHER_SUPPORT.md#getting-help",
            "sibling_suffix_query": "OTHER_SUPPORT.md?plain=1",
            # Escapes the repository root README.md sits at.
            "parent_traversal": "../SUPPORT.md",
        }
        for label, destination in rejected.items():
            with self.subTest(rejected=label):
                self.assertFalse(
                    release_readiness._links_to_repository_doc(
                        f"See [Support]({destination}) for help.\n",
                        "Support",
                        "SUPPORT.md",
                    )
                )

    def test_public_docs_link_check_rejects_lookalike_destinations(self) -> None:
        readmes = {
            "lookalike": "\n".join(
                [
                    "[Support](docs/OTHER_SUPPORT.md)",
                    "[Security Policy](SECURITY.md)",
                    "[Code of Conduct](CODE_OF_CONDUCT.md)",
                ]
            ),
            "nested_path_that_does_not_exist": "\n".join(
                [
                    "[Support](docs/SUPPORT.md)",
                    "[Security Policy](SECURITY.md)",
                    "[Code of Conduct](CODE_OF_CONDUCT.md)",
                ]
            ),
            "foreign_url": "\n".join(
                [
                    "[Support](https://example.com/SUPPORT.md)",
                    "[Security Policy](SECURITY.md)",
                    "[Code of Conduct](CODE_OF_CONDUCT.md)",
                ]
            ),
            "exact": "\n".join(
                [
                    "[Support](SUPPORT.md)",
                    "[Security Policy](SECURITY.md)",
                    "[Code of Conduct](CODE_OF_CONDUCT.md)",
                ]
            ),
            "absolute": "\n".join(
                [
                    "[Support](https://github.com/codemower-ai/code-mower/blob/main/SUPPORT.md)",
                    "[Security Policy](https://github.com/codemower-ai/code-mower/blob/main/SECURITY.md)",
                    "[Code of Conduct](https://github.com/codemower-ai/code-mower/blob/main/CODE_OF_CONDUCT.md)",
                ]
            ),
        }
        expected = {
            "lookalike": "fail",
            "nested_path_that_does_not_exist": "fail",
            "foreign_url": "fail",
            "exact": "pass",
            "absolute": "pass",
        }

        for label, readme in readmes.items():
            with self.subTest(readme=label), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                (repo / "README.md").write_text(readme + "\n", encoding="utf-8")

                payload = release_readiness.render_release_readiness(repo)

                check_ids = {check["id"]: check for check in payload["checks"]}
                self.assertEqual(
                    check_ids["public-docs-linked-from-readme"]["status"],
                    expected[label],
                )

    def test_public_redaction_guidance_requires_support_and_conduct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "README.md").write_text(
                "\n".join(
                    [
                        "[Support](SUPPORT.md)",
                        "[Security Policy](SECURITY.md)",
                        "[Code of Conduct](CODE_OF_CONDUCT.md)",
                    ]
                ),
                encoding="utf-8",
            )
            for relative_path in release_readiness.PUBLIC_HYGIENE_DOC_PATHS:
                path = repo / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "placeholder tokens private source raw diffs "
                    "raw model transcripts auth output security.md\n",
                    encoding="utf-8",
                )
            (repo / "CODE_OF_CONDUCT.md").write_text(
                "Redact private source, credentials, and auth output. "
                "Use SECURITY.md for private reports.\n",
                encoding="utf-8",
            )

            payload = release_readiness.render_release_readiness(repo)

        check_ids = {check["id"]: check for check in payload["checks"]}
        self.assertEqual(check_ids["public-maintainer-docs"]["status"], "pass")
        self.assertEqual(check_ids["public-docs-linked-from-readme"]["status"], "pass")
        redaction_check = check_ids["public-support-redaction-guidance"]
        self.assertEqual(redaction_check["status"], "fail")
        conduct_missing = redaction_check["detail"]["missing_terms_by_doc"][
            "CODE_OF_CONDUCT.md"
        ]
        self.assertIn("tokens", conduct_missing)
        self.assertIn("raw diffs", conduct_missing)
        self.assertIn("raw model transcripts", conduct_missing)

    def test_release_readiness_tag_derivation_supports_release_stages(self) -> None:
        self.assertEqual(
            release_readiness._release_tag_for_version("0.6.0b3"),
            "v0.6.0-beta.3",
        )
        self.assertEqual(
            code_mower_versioning.release_tag_for_version("0.6.0b3"),
            "v0.6.0-beta.3",
        )
        self.assertEqual(
            release_readiness._release_tag_for_version("0.6.0b3"),
            "v0.6.0-beta.3",
        )
        self.assertEqual(
            code_mower_versioning.release_tag_for_version("0.6.0b3"),
            "v0.6.0-beta.3",
        )
        self.assertEqual(
            release_readiness._release_tag_for_version("1.0.0rc1"),
            "v1.0.0-rc.1",
        )
        self.assertEqual(
            code_mower_versioning.release_tag_for_version("1.0.0rc1"),
            "v1.0.0-rc.1",
        )
        self.assertEqual(
            release_readiness._release_tag_for_version("1.4.2"),
            "v1.4.2",
        )
        self.assertEqual(
            code_mower_versioning.release_tag_for_version("1.4.2"),
            "v1.4.2",
        )

    def test_public_release_baseline_helpers_derive_announcement_links(self) -> None:
        self.assertEqual(
            code_mower_versioning.public_baseline_sentence(__version__),
            (
                "This source defines Code Mower `v2.3.0`, with package spec "
                "`code-mower==2.3.0`. Confirm the release tag on GitHub Releases "
                "and the package version on the selected index before using an "
                "index install command; source version and publication state are "
                "separate facts."
            ),
        )
        self.assertEqual(
            code_mower_versioning.tagged_doc_url(__version__),
            (
                "https://github.com/codemower-ai/code-mower/blob/"
                "v2.3.0/docs/try-in-10-minutes.md"
            ),
        )

    def test_public_announcement_docs_use_current_release_helpers(self) -> None:
        # The shared source-identity helper is the sentence these pages carry.
        # Deriving it here keeps the docs and the
        # helper from drifting apart at the next release.
        baseline_sentence = code_mower_versioning.public_baseline_sentence(__version__)
        package_spec = code_mower_versioning.public_package_spec(__version__)
        announcement_url = code_mower_versioning.tagged_doc_url(__version__)

        current_state = (ROOT / "docs/current-state-and-roadmap.md").read_text(
            encoding="utf-8",
        )
        rollout = (ROOT / "docs/friendly-user-rollout-v05.md").read_text(
            encoding="utf-8",
        )
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        normalized_baseline = " ".join(baseline_sentence.split())

        self.assertIn(normalized_baseline, " ".join(current_state.split()))
        self.assertIn("[Install And Bootstrap](install.md)", rollout)
        self.assertNotIn(package_spec, rollout)
        self.assertIn(announcement_url, readme)

    def test_public_docs_have_no_stale_beta_baselines(self) -> None:
        stale_baseline = re.compile(r"beta\.(39|50|51)")
        docs = sorted((ROOT / "docs").rglob("*.md")) + [ROOT / "README.md"]

        for path in docs:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertIsNone(stale_baseline.search(path.read_text(encoding="utf-8")))

    def test_public_docs_match_current_commands_and_privacy_boundary(self) -> None:
        paths = sorted((ROOT / "docs").rglob("*.md")) + [
            ROOT / "README.md",
            ROOT / "CHANGELOG.md",
        ]
        combined = "\n".join(path.read_text(encoding="utf-8") for path in paths)

        self.assertNotIn("code-mower tracker status", combined)
        self.assertNotIn("code-mower audit pr", combined)
        self.assertNotIn("Until that binding lands", combined)
        for private_identifier in (
            "DrinkBetter-AI/mobile-app",
            "/Us" + "ers/" + "j" + "huber",
            "/home/" + "j" + "huber",
            "github.com/" + "jeff" + "huber/",
        ):
            self.assertNotIn(private_identifier, combined)

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        sessions = (ROOT / "docs" / "sessions.md").read_text(encoding="utf-8")
        release_notes = (ROOT / "docs" / "v142-release-notes.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("Documentation on `main` follows the source on `main`", readme)
        self.assertIn("included in `code-mower==2.3.0`", sessions)
        self.assertIn("# Code Mower v1.4.2 Release Notes", release_notes)
        self.assertIn("The privacy boundary is unchanged.", release_notes)
        release_history = (ROOT / "docs" / "release-history.md").read_text(
            encoding="utf-8"
        )
        docs_index = (ROOT / "docs/README.md").read_text(encoding="utf-8")
        self.assertIn("[Release History And Archived Plans](release-history.md)", docs_index)
        self.assertLess(
            release_history.index("[v1.1.0 release notes](v11-release-notes.md)"),
            release_history.index("[v1.0.15 release notes](v1015-release-notes.md)"),
        )
        self.assertLess(
            release_history.index("[v1.2.2 release notes](v122-release-notes.md)"),
            release_history.index("[v1.2.1 release notes](v121-release-notes.md)"),
        )
        self.assertLess(
            release_history.index("[v1.2.1 release notes](v121-release-notes.md)"),
            release_history.index("[v1.2.0 release notes](v12-release-notes.md)"),
        )
        self.assertLess(
            release_history.index("[v1.4.2 release notes](v142-release-notes.md)"),
            release_history.index("[v1.4.1 release notes](v141-release-notes.md)"),
        )
        self.assertLess(
            release_history.index("[v1.4.1 release notes](v141-release-notes.md)"),
            release_history.index("[v1.3.1 release notes](v131-release-notes.md)"),
        )

    def test_current_release_docs_record_package_index_procedure(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        oss_checklist = (ROOT / "docs" / "oss-v1-checklist.md").read_text(
            encoding="utf-8",
        )
        first_user = (ROOT / "docs" / "first-user-install-rehearsal.md").read_text(
            encoding="utf-8",
        )
        pypi_release = (ROOT / "docs" / "pypi-release.md").read_text(encoding="utf-8")
        current_state = (
            ROOT / "docs" / "current-state-and-roadmap.md"
        ).read_text(encoding="utf-8")
        public_release = (ROOT / "docs" / "public-release-checklist.md").read_text(
            encoding="utf-8",
        )

        current_status = code_mower_versioning.public_baseline_sentence(__version__)
        for text in (readme, current_state):
            self.assertIn(current_status, " ".join(text.split()))
        self.assertIn(
            "The v2.3.0 source defines package-index entrypoint `code-mower==2.3.0`\n"
            "  (GitHub tag `v2.3.0`)",
            public_release,
        )
        self.assertIn("The v2.3.0 supervised-pilot source includes", public_release)
        self.assertIn(
            "`code-mower lanes status --repo OWNER/REPO` as the operator snapshot",
            " ".join(public_release.split()),
        )

        self.assertIn(
            "The historical public-release baseline below is the published `v1.4.2`",
            oss_checklist,
        )
        self.assertIn(
            "the `release.yml` workflow in two separate\n"
            "  runs: TestPyPI first with `publish_testpypi=true`, `publish_pypi=false`,",
            oss_checklist,
        )
        self.assertIn(
            "then production PyPI with `publish_testpypi=false`, `publish_pypi=true`",
            oss_checklist,
        )
        self.assertIn("workflow run\n  links recorded as release evidence", oss_checklist)
        self.assertNotIn(
            "public package installation from PyPI and TestPyPI as",
            oss_checklist,
        )

        self.assertIn("## Stable Package-Index Release Procedure", first_user)
        self.assertIn("## Cache-Bypass And Local Wheel Checks", first_user)
        self.assertIn("## Cache Bypass And Propagation Triage", pypi_release)
        self.assertIn("PIP_NO_CACHE_DIR=1 pipx install --force", first_user)
        self.assertIn(
            "PIP_CONFIG_FILE=/dev/null pipx install --force --backend pip",
            pypi_release,
        )
        for text in (first_user, pypi_release):
            # `--refresh-package` refreshes metadata only, so the cache-bypass
            # contract is the isolated, uncached, explicitly indexed install.
            self.assertNotIn("--reinstall --refresh-package code-mower", text)
            self.assertIn("uv --no-config --no-cache tool install", text)
            self.assertIn("dist/code_mower-*.whl", text)
            self.assertIn("no matching distribution", text)
        self.assertIn(
            "dispatch both package-index publication runs",
            " ".join(first_user.split()),
        )
        self.assertIn("never substitute mutable `main`", first_user)
        self.assertEqual(first_user.count("  --ref v1.4.2 \\"), 2)
        self.assertNotIn("  --ref main \\", first_user)
        self.assertIn("-f publish_testpypi=true", first_user)
        self.assertIn("-f publish_pypi=false", first_user)
        self.assertIn("-f publish_testpypi=false", first_user)
        self.assertIn("-f publish_pypi=true", first_user)
        self.assertIn(
            "The workflow run links are the publication\n"
            "evidence; the rehearsal JSON is the install-path evidence.",
            first_user,
        )
        self.assertNotIn(
            "The latest public-package rehearsal for `v1.4.2` was run",
            first_user,
        )
        self.assertNotIn("TestPyPI is not\npublished for `1.4.2`", first_user)
        for text in (readme, current_state):
            self.assertNotIn(
                "published on PyPI as `code-mower==1.4.2`",
                text,
            )
            self.assertNotIn(
                "latest 10/10 public-package readiness proof for "
                "`code-mower==1.4.2`",
                text,
            )
            self.assertNotIn(
                "public PyPI package-install rehearsal from "
                "`code-mower==1.4.2`",
                text,
            )
            self.assertNotIn("beta.52: 10/10 first-user readiness", text)

    def test_scratch_git_identity_is_shared_by_rehearsal_docs_and_static_scripts(
        self,
    ) -> None:
        expected_name = code_mower_git_identity.SCRATCH_GIT_USER_NAME
        expected_email = code_mower_git_identity.SCRATCH_GIT_USER_EMAIL
        docs_and_scripts = [
            ROOT / "docs" / "pypi-release.md",
            ROOT / "scripts" / "actionlint_generated_workflows.py",
            ROOT / "scripts" / "smoke_easy_mode.py",
            ROOT / "src" / "code_mower" / "package_static.py",
        ]

        for path in docs_and_scripts:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertIn(expected_name, text)
                self.assertIn(expected_email, text)
        self.assertIn("non-personal Git identity", docs_and_scripts[0].read_text(encoding="utf-8"))

        current_text = "\n".join(
            path.read_text(encoding="utf-8") for path in docs_and_scripts
        )
        self.assertNotIn("Code Mower Smoke", current_text)
        self.assertNotIn("smoke@example.com", current_text)
        self.assertNotIn("Code Mower Rehearsal", current_text)
        self.assertNotIn("rehearsal@example.com", current_text)
        self.assertNotIn("Code Mower Actionlint", current_text)
        self.assertNotIn("actionlint@example.com", current_text)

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

    def test_readme_describes_calibration_limits_and_roles(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        normalized_readme = " ".join(readme.split())

        self.assertIn("## What Calibration Does And Does Not Prove", readme)
        self.assertIn(
            "It does not prove that a reviewer should gate merges.",
            normalized_readme,
        )
        self.assertIn("[lane promotion policy](https://github.com/codemower-ai/code-mower/blob/main/docs/lane-promotion-policy.md)", readme)
        self.assertIn("## Start Here", readme)
        self.assertIn("supervised-pilot, bring-your-own-agent-loop software", normalized_readme)
        self.assertIn("not a drop-in unattended merge gate", normalized_readme)
        self.assertIn("## Roles", readme)
        self.assertIn("Claude Code, Codex, Cursor-style", readme)
        self.assertIn("supervised issue-to-merge loop end to end", normalized_readme)
        docs_index = (ROOT / "docs/README.md").read_text(encoding="utf-8")
        self.assertIn("[Release History And Archived Plans](release-history.md)", docs_index)

    def test_v06_truth_baseline_records_provider_contract_scope(self) -> None:
        baseline = (ROOT / "docs" / "v06-truth-baseline.md").read_text(
            encoding="utf-8",
        )

        self.assertIn("Last verified: 2026-09-01 PT.", baseline)
        self.assertIn("`v0.6.0-beta.3`", baseline)
        self.assertIn("`code-mower==0.6.0b3`", baseline)
        self.assertIn("`src/code_mower/provider_runners/`", baseline)
        self.assertIn("avoid a flag-day `BaseProviderRunner` rewrite", baseline)
        self.assertIn("| Gemini CLI | `gemini_cli`", baseline)
        self.assertIn("| Antigravity CLI | `antigravity_cli`", baseline)
        self.assertIn("| Antigravity SDK | Future `antigravity_sdk`", baseline)
        self.assertIn("`ANTIGRAVITY_CLI_USE_AMBIENT_HOME=1`", baseline)
        self.assertIn("metadata only", baseline)
        self.assertIn("must not contain source code, raw diffs", baseline)

    def test_start_here_docs_cover_reviewer_gate_and_build_loop_routes(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        try_in_10 = (ROOT / "docs" / "try-in-10-minutes.md").read_text(
            encoding="utf-8",
        )
        build_loop_30 = (ROOT / "docs" / "build-loop-in-30-minutes.md").read_text(
            encoding="utf-8",
        )
        quickstart = (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")
        build_loop = (ROOT / "docs" / "build-loop.md").read_text(encoding="utf-8")
        launch_surface = (ROOT / "docs" / "launch-command-surface.md").read_text(
            encoding="utf-8",
        )

        for link in (
            "docs/install.md",
            "docs/quickstart.md",
            "docs/upgrade-existing-repo.md",
            "docs/board-service-lifecycle.md",
            "docs/troubleshooting.md",
        ):
            self.assertIn(link, readme)
        self.assertTrue(try_in_10.rstrip().endswith("](build-loop-in-30-minutes.md)."))
        self.assertIn("[Code Mower Quickstart](quickstart.md)", try_in_10)
        self.assertIn("[Install And Bootstrap](install.md)", try_in_10)
        self.assertNotIn(code_mower_versioning.public_package_spec(__version__), try_in_10)
        self.assertIn("[Quickstart](quickstart.md)", build_loop_30)
        self.assertIn("write a PATCH payload from", build_loop_30)
        self.assertIn("existing source-app bindings", build_loop_30)
        self.assertIn("code-mower board serve --repo OWNER/REPO", build_loop_30)
        self.assertIn("python3.12 - <<'PY'", build_loop_30)
        self.assertIn('preserved_checks.append({"context": check["context"], "app_id": app_id})', build_loop_30)
        self.assertIn('"checks": preserved_checks + [{"context": "code-mower/gate", "app_id": -1}]', build_loop_30)
        self.assertIn("--input /tmp/required-status-checks-patch.json", build_loop_30)
        self.assertNotIn("-F contexts[]=", build_loop_30)

        docs_map = readme.split("## Documentation", 1)[1]
        self.assertIn("docs/README.md", docs_map)
        self.assertNotIn("### Install And First Use", docs_map)

        self.assertIn("Roles: Claude Code or Codex as orchestrator", build_loop_30)
        self.assertIn("builder:codex: codex", build_loop_30)
        self.assertIn("builder:claude: claude", build_loop_30)
        self.assertNotIn("builder:cursor: cursor", build_loop_30)
        self.assertNotIn("builder:grok-bot: cursor", build_loop_30)
        self.assertIn("dispatched:codex", build_loop_30)
        self.assertIn("dispatched:claude", build_loop_30)
        self.assertNotIn("dispatched:cursor", build_loop_30)

        repo_path_truth = (
            "Use `--repo-path /path/to/repo` to validate the installed Code Mower "
            "CLI against a real repository; if `tools/code_mower` exists, the "
            "rehearsal also runs wrapper parity for mirror-removal, otherwise it "
            "detects and dry-runs the repo's native checks."
        )
        self.assertNotIn("migration package-install-rehearsal", try_in_10)
        self.assertIn("code-mower next-steps --repo OWNER/REPO", try_in_10)
        self.assertIn(repo_path_truth, " ".join(quickstart.split()))
        self.assertIn("code-mower board serve --repo OWNER/REPO", readme)
        self.assertIn("code-mower board serve --repo OWNER/REPO", quickstart)
        self.assertIn("code-mower board serve --repo OWNER/REPO --record-events", readme)
        self.assertIn("code-mower board serve --repo OWNER/REPO --record-events", quickstart)
        self.assertIn("code-mower migration setup-drift --repo-path .", launch_surface)

        legacy_name = "".join(("Agent", "Trail"))
        for path, text in (
            ("README.md", readme),
            ("docs/quickstart.md", quickstart),
            ("docs/build-loop.md", build_loop),
            ("docs/build-loop-in-30-minutes.md", build_loop_30),
            ("docs/launch-command-surface.md", launch_surface),
        ):
            with self.subTest(path=path):
                self.assertNotIn(legacy_name, text)

    def test_board_data_contract_preserves_local_only_cloud_boundary(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        board_service = (ROOT / "docs" / "board-service-lifecycle.md").read_text(
            encoding="utf-8",
        )
        quickstart = (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")
        launch_surface = (ROOT / "docs" / "launch-command-surface.md").read_text(
            encoding="utf-8",
        )
        board_contract = (ROOT / "docs" / "board-data-contract.md").read_text(
            encoding="utf-8",
        )
        cloud_contract = (ROOT / "docs" / "cloud-data-contract.md").read_text(
            encoding="utf-8",
        )
        troubleshooting = (ROOT / "docs" / "troubleshooting.md").read_text(
            encoding="utf-8",
        )
        readme_flat = " ".join(readme.split())
        quickstart_flat = " ".join(quickstart.split())

        self.assertIn("[Board Data Contract](board-data-contract.md)", board_service)
        self.assertIn("code-mower board record --repo OWNER/REPO", readme)
        self.assertIn("code-mower board serve --repo OWNER/REPO --record-events", readme)
        self.assertIn("code-mower board serve --repo OWNER/REPO --record-events", launch_surface)
        self.assertIn("code-mower board serve --repo OWNER/REPO --record-events", board_contract)
        self.assertIn("code-mower board record --repo OWNER/REPO", launch_surface)
        self.assertIn("code-mower board events", launch_surface)
        self.assertIn("code-mower board doctor --repo OWNER/REPO", readme)
        self.assertIn("code-mower board doctor --repo OWNER/REPO", quickstart)
        self.assertIn("code-mower board doctor --repo OWNER/REPO", launch_surface)
        self.assertIn("code-mower board reset --repo OWNER/REPO --yes", readme)
        self.assertIn("code-mower board reset --repo OWNER/REPO --yes", quickstart)
        self.assertIn("code-mower board reset --repo OWNER/REPO --yes", launch_surface)
        self.assertIn("code-mower cloud board-snapshot --repo-slug OWNER/REPO --json", readme)
        self.assertIn("code-mower cloud board-snapshot --repo-slug OWNER/REPO --json", quickstart)
        self.assertIn("code-mower cloud board-snapshot --repo-slug OWNER/REPO --json", launch_surface)
        self.assertIn("code-mower cloud board-snapshot --repo-slug OWNER/REPO --json", board_contract)
        self.assertIn("code-mower cloud board-snapshot --repo-slug OWNER/REPO --json", cloud_contract)
        self.assertIn("owner queue", readme_flat)
        self.assertIn("owner queue", quickstart_flat)
        self.assertIn("reviewer verdict history and spend/latency", readme_flat)
        self.assertIn("reviewer verdict history and spend/latency", quickstart_flat)
        self.assertIn("code_mower.boardTimelines.v1", board_contract)
        self.assertIn("code_mower.boardOwnerQueue.v1", board_contract)
        self.assertIn("code_mower.boardAgentAdapters.v1", board_contract)
        self.assertIn("GET `/api/status`", board_contract)
        self.assertIn("restart_recommended", board_contract)
        self.assertIn("Board Shows An Older Version After Upgrade", troubleshooting)
        self.assertIn("curl -fsS http://127.0.0.1:PORT/api/status", troubleshooting)
        self.assertIn("timelines.verdicts.entries[]", board_contract)
        self.assertIn("timelines.spend", board_contract)
        self.assertIn("owner_queue.entries[]", board_contract)
        self.assertIn(".code-mower/board/agents/*.json", board_contract)
        self.assertIn("filtered_rows", board_contract)
        for schema_name in (
            "code_mower.laneStatus.v1",
            "code_mower.board.v1",
            "code_mower.boardEvent.v1",
            "code_mower.boardEventStore.v1",
            "code_mower.boardRecord.v1",
            "code_mower.boardAgentAdapters.v1",
            "code_mower.boardDoctor.v1",
            "code_mower.boardReset.v1",
        ):
            with self.subTest(schema=schema_name):
                self.assertIn(schema_name, board_contract)
                self.assertIn(schema_name, cloud_contract)
        for text in (board_contract, cloud_contract):
            with self.subTest(retention_doc=text[:20]):
                self.assertIn(".code-mower/board/events.jsonl", text)
        self.assertIn("14 days", board_contract)
        self.assertIn("60 seconds", board_contract)
        self.assertIn("500 events", board_contract)

        board_flat = " ".join(board_contract.split())
        cloud_flat = " ".join(cloud_contract.split())
        self.assertIn("board_snapshot", cloud_contract)
        self.assertIn("zero reports", cloud_flat)
        self.assertIn("zero reports", board_flat)
        self.assertIn("code_mower.cloudBoardSnapshot.v1", board_contract)
        self.assertIn("code_mower.cloudBoardSnapshot.v1", cloud_contract)
        for text in (board_flat, cloud_flat):
            self.assertIn("local-only", text)
            self.assertIn("not uploaded by default", text)
            self.assertIn("paired OSS and dashboard change", text)
            self.assertIn("backward-compatible with v0.6/v0.7 uploads", text)
            self.assertIn("metadata-only", text)
            for excluded in (
                "source",
                "raw diffs",
                "transcripts",
                "issue body text",
                "raw stdout/stderr",
                "auth output",
                "browser history",
                "local secret values",
                "secrets",
            ):
                with self.subTest(excluded=excluded):
                    self.assertIn(excluded, text)

    def test_install_docs_cover_supported_adoption_paths(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        quickstart = (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")
        try_in_10 = (ROOT / "docs" / "try-in-10-minutes.md").read_text(
            encoding="utf-8",
        )
        build_loop_30 = (ROOT / "docs" / "build-loop-in-30-minutes.md").read_text(
            encoding="utf-8",
        )
        launch_surface = (ROOT / "docs" / "launch-command-surface.md").read_text(
            encoding="utf-8",
        )
        install = (ROOT / "docs" / "install.md").read_text(encoding="utf-8")

        for text in (readme, quickstart, try_in_10, build_loop_30, launch_surface):
            self.assertIn("Install And Bootstrap", text)

        self.assertIn("Python 3.12 or newer", install)
        self.assertIn('pipx install --python "$CODE_MOWER_PYTHON"', install)
        self.assertIn("uv tool install --python 3.12 code-mower==2.3.0", install)
        self.assertIn(
            'PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON"',
            install,
        )
        self.assertIn(
            "uv tool install --python 3.12 --reinstall --refresh-package code-mower",
            install,
        )
        self.assertIn("dist/code_mower-*.whl", install)
        self.assertIn('.venv/bin/python -m pip install -e ".[test]"', install)
        self.assertIn("## Multi-Agent Coexistence", install)
        self.assertIn("code-mower board serve --repo OWNER/REPO", install)
        self.assertIn("~/.config/code-mower/tokens/", install)
        install_flat = " ".join(install.split())
        self.assertIn("package-index/network propagation", install_flat)
        self.assertIn("one writer per PR branch", install_flat)
        self.assertIn("no source, raw diffs, transcripts", install_flat)

    def test_public_setup_docs_use_quiet_auth_probes(self) -> None:
        docs = [
            ROOT / "docs" / "build-loop-in-30-minutes.md",
            ROOT / "docs" / "install.md",
            ROOT / "docs" / "local-audit-runner.md",
            ROOT / "docs" / "quickstart.md",
            ROOT / "docs" / "self-hosted-mac-runner.md",
            ROOT / "docs" / "troubleshooting.md",
            ROOT / "docs" / "try-in-10-minutes.md",
        ]
        raw_auth_commands = {
            "codex login status",
            "gh auth status",
            "claude auth status",
        }

        for path in docs:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertFalse(raw_auth_commands & {line.strip() for line in text.splitlines()})

        quickstart = (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")
        self_hosted = (ROOT / "docs" / "self-hosted-mac-runner.md").read_text(
            encoding="utf-8",
        )
        for text in (quickstart, self_hosted):
            self.assertIn("Do not paste raw provider auth/status output", text)
            self.assertIn(
                'codex login status >/dev/null 2>&1 && echo "codex auth ok" || '
                '{ echo "codex auth NOT ready"; false; }',
                text,
            )

    def test_primary_adoption_docs_do_not_claim_python_311_support(self) -> None:
        docs = [
            ROOT / "README.md",
            ROOT / "docs" / "install.md",
            ROOT / "docs" / "quickstart.md",
            ROOT / "docs" / "try-in-10-minutes.md",
            ROOT / "docs" / "build-loop-in-30-minutes.md",
            ROOT / "docs" / "first-run-transcript.md",
        ]
        stale_patterns = ("Python 3.11", "python3.11", ">=3.11")

        for path in docs:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                for pattern in stale_patterns:
                    self.assertNotIn(pattern, text)

    def test_active_docs_use_current_release_language(self) -> None:
        active_docs = {
            "docs/build-loop.md": ROOT / "docs" / "build-loop.md",
            "docs/cloud-benchmarking.md": ROOT / "docs" / "cloud-benchmarking.md",
            "docs/current-state-and-roadmap.md": ROOT / "docs" / "current-state-and-roadmap.md",
            "docs/early-adopter-invite-runbook.md": ROOT
            / "docs"
            / "early-adopter-invite-runbook.md",
            "docs/friendly-user-rollout-v05.md": ROOT / "docs" / "friendly-user-rollout-v05.md",
            "docs/pypi-release.md": ROOT / "docs" / "pypi-release.md",
            "docs/quickstart.md": ROOT / "docs" / "quickstart.md",
            "docs/install.md": ROOT / "docs" / "install.md",
            "docs/provider-matrix.md": ROOT / "docs" / "provider-matrix.md",
        }
        stale_phrases = (
            "pipx install --python python3.12 code-mower==1.4.2",
            "Use only after TestPyPI passes.",
            "future newest betas until 1.0",
            "during v0.7 adoption",
            "Exit Criteria For v0.6",
            "wider v0.6 push",
            "without external hook setup",
            "doctor --preflight --json` status",
            "preflight doctor preset",
        )

        for label, path in active_docs.items():
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=label):
                for phrase in stale_phrases:
                    self.assertNotIn(phrase, text)

    def test_orchestrator_prompt_pack_preserves_adoption_guardrails(self) -> None:
        quickstart = (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")
        build_loop_30 = (ROOT / "docs" / "build-loop-in-30-minutes.md").read_text(
            encoding="utf-8",
        )
        prompt_pack = (ROOT / "docs" / "orchestrator-prompt-pack.md").read_text(
            encoding="utf-8",
        )

        for text in (quickstart, build_loop_30):
            self.assertIn("orchestrator-prompt-pack.md", text)
        prompt_pack_flat = " ".join(prompt_pack.split())
        self.assertIn("Claude Code Adoption Orchestrator", prompt_pack)
        self.assertIn("Start with Claude Code and Codex by default", prompt_pack_flat)
        self.assertIn("use init --with to preserve that choice", prompt_pack_flat)
        self.assertIn("Add no unselected providers", prompt_pack_flat)
        self.assertIn("docs/install.md", prompt_pack)
        self.assertIn("docs/upgrade-existing-repo.md", prompt_pack)
        self.assertIn("--orchestrator-only", prompt_pack)
        self.assertIn("--hosted-builders", prompt_pack)
        self.assertIn("--share-safe", prompt_pack)
        self.assertIn("--include-local-paths", prompt_pack)
        self.assertIn("docs/install.md", build_loop_30)
        self.assertIn("docs/upgrade-existing-repo.md", build_loop_30)
        self.assertIn("Keep one writer per PR branch", prompt_pack)
        self.assertIn("Do not argue an audit BLOCKED away", prompt_pack)
        self.assertIn("docs/lane-promotion-policy.md", prompt_pack)
        self.assertIn("metadata-only", prompt_pack)
        self.assertIn("Do not upload source, raw diffs, transcripts", prompt_pack)

    def test_current_adoption_docs_cover_cold_start_and_history(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        quickstart = (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")
        builder_experiments = (ROOT / "docs" / "builder-experiments.md").read_text(
            encoding="utf-8",
        )
        release_history = (ROOT / "docs" / "release-history.md").read_text(
            encoding="utf-8",
        )
        troubleshooting = (ROOT / "docs" / "troubleshooting.md").read_text(
            encoding="utf-8",
        )
        release_notes = (ROOT / "docs" / "v11-release-notes.md").read_text(
            encoding="utf-8",
        )

        self.assertIn("docs/install.md", readme)
        self.assertIn("docs/quickstart.md", readme)
        self.assertIn("docs/README.md", readme)
        self.assertIn("code-mower builder-experiment run", builder_experiments)
        for historical_link in (
            "(v06-release-notes.md)",
            "(v08-release-notes.md)",
            "(v09-release-notes.md)",
            "(v10-release-notes.md)",
            "(v101-release-notes.md)",
            "(v1015-release-notes.md)",
            "(v11-release-notes.md)",
            "(v101-effectiveness-assessment.md)",
        ):
            self.assertIn(historical_link, release_history)
        self.assertIn("the agent hosting the session is", quickstart)
        self.assertIn(
            "default builder and peer-review pair remains Claude Code plus Codex",
            quickstart,
        )
        self.assertIn("Other providers are opt-in selections", quickstart)
        self.assertIn("CODE_MOWER_GATE_AUTOMERGE_TOKEN", quickstart)
        self.assertIn("Manual Audit Wrapper Fails Before Reviewing", troubleshooting)
        self.assertIn("OWNER/REPO:/absolute/path/to/pr-head-checkout", troubleshooting)
        self.assertIn("structured output", " ".join(troubleshooting.split()))
        self.assertIn("Code Mower v1.1 Release Notes", release_notes)
        self.assertIn("code-mower release qualify", release_notes)
        self.assertIn("code-mower release campaign", release_notes)
        self.assertIn("code_mower.adoptionResult.v1", release_notes)
        self.assertIn("adoption_run", release_notes)
        self.assertIn("metadata-only", release_notes)
        self.assertIn("raw diffs", release_notes)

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

    def test_release_readiness_workflow_parsing_is_job_order_independent(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        before, testpypi_and_after = workflow.split("  publish-testpypi:\n", 1)
        testpypi_body, pypi_and_after = testpypi_and_after.split("  publish-pypi:\n", 1)
        reordered = f"{before}  publish-pypi:\n{pypi_and_after}  publish-testpypi:\n{testpypi_body}"
        jobs = release_readiness._workflow_jobs(reordered)
        testpypi_text = release_readiness._job_text(jobs["publish-testpypi"])
        pypi_text = release_readiness._job_text(jobs["publish-pypi"])

        self.assertIn("https://test.pypi.org/legacy/", testpypi_text)
        self.assertNotIn("https://test.pypi.org/legacy/", pypi_text)
        self.assertTrue(release_readiness._needs_job(jobs["publish-testpypi"], "verify-distributions"))
        self.assertTrue(release_readiness._needs_job(jobs["publish-pypi"], "verify-distributions"))
        self.assertTrue(
            release_readiness._job_uses_action(
                jobs["publish-testpypi"],
                "pypa/gh-action-pypi-publish@",
            )
        )
        self.assertTrue(
            release_readiness._job_uses_action(
                jobs["publish-pypi"],
                "pypa/gh-action-pypi-publish@",
            )
        )

    def test_release_readiness_detects_missing_production_publish_step(self) -> None:
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        workflow_without_publish = workflow.replace(
            "      - name: Publish to PyPI\n"
            "        uses: pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086\n",
            "      - name: Publish to PyPI\n"
            "        run: echo skipped\n",
        )
        jobs = release_readiness._workflow_jobs(workflow_without_publish)

        self.assertFalse(
            release_readiness._job_uses_action(
                jobs["publish-pypi"],
                "pypa/gh-action-pypi-publish@",
            )
        )

    def test_migration_import_does_not_require_tools_release_readiness(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "tools.migration",
            ROOT / "src/code_mower/migration.py",
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        previous_tools = sys.modules.pop("tools", None)
        previous_tools_release_readiness = sys.modules.pop("tools.release_readiness", None)
        try:
            sys.modules["tools.migration"] = module
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop("tools.migration", None)
            if previous_tools is not None:
                sys.modules["tools"] = previous_tools
            if previous_tools_release_readiness is not None:
                sys.modules["tools.release_readiness"] = previous_tools_release_readiness

        self.assertTrue(hasattr(module, "main"))

    def test_release_readiness_cli_outputs_json(self) -> None:
        out = StringIO()
        with redirect_stdout(out):
            exit_code = code_mower_migration.main(
                ["release-readiness", "--repo-path", str(ROOT), "--json"]
            )

        self.assertEqual(exit_code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["mode"], "code-mower-release-readiness")
        self.assertEqual(payload["status"], "pass")
        self.assertEqual(payload["failed"], 0)
        self.assertIn("setup_urls", payload)

    def test_release_readiness_text_includes_package_index_setup_urls(self) -> None:
        payload = release_readiness.render_release_readiness(ROOT)
        text = release_readiness.render_release_readiness_text(payload)

        self.assertIn("Setup URLs:", text)
        self.assertIn("https://github.com/codemower-ai/code-mower/settings/environments", text)
        self.assertIn("https://test.pypi.org/manage/project/code-mower/settings/publishing/", text)
        self.assertIn("https://github.com/codemower-ai/code-mower/actions/workflows/release.yml", text)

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

    def test_advanced_next_steps_calibrates_only_selected_executable_lanes(self) -> None:
        templates = next_steps.code_mower_package.load_provider_templates(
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
        templates = next_steps.code_mower_package.load_provider_templates(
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
        self.assertIn("code-mower==2.3.0", package_step["command"])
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
