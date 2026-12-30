"""Core release hygiene tests: metadata, CI scope, public docs, and privacy."""

from __future__ import annotations

import unittest
import json
import os
import importlib.util
import re
import subprocess
import sys
import tempfile
import tomllib
from contextlib import chdir
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from code_mower import __version__
from code_mower import bootstrap as code_mower_bootstrap
from code_mower import doctor_checks
from code_mower import git_identity as code_mower_git_identity
from code_mower import migration as code_mower_migration
from code_mower import package as code_mower_package
from code_mower import release_readiness
from code_mower import config as code_mower_config
from code_mower import versioning as code_mower_versioning
from scripts import privacy_scan
from tests.legacy_config_fixtures import write_dogfood_config
from tests._release_hygiene_helpers import (
    _ReleaseHygieneBase,
    CURRENT_VERSION,
    CURRENT_TAG,
    CURRENT_SPEC,
    CHECKOUT_V7_0_1_PIN,
)


class ReleaseHygieneTests(_ReleaseHygieneBase):
    def test_version_is_current_supervised_pilot_release(self) -> None:
        self.assertEqual(__version__, CURRENT_VERSION)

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

            with chdir(tmp_root):
                report = doctor_checks.run_doctor(
                    config_path=config_path,
                    provider_templates_path=ROOT / "src/code_mower/templates/providers.yml",
                    profile="recommended",
                    repo_slug="codemower-ai/code-mower",
                    adoption=True,
                )
            validate_check = next(
                check
                for check in report.checks
                if check.name == "config.validate"
            )
            self.assertEqual(validate_check.status, "pass")
            repos_check = next(
                check
                for check in report.checks
                if check.name == "config.repositories"
            )
            self.assertEqual(repos_check.detail["repositories"], ["codemower-ai/code-mower"])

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

    def test_ci_workflow_tests_supported_python_minors(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

        self.assertIn('tags: ["v*"]', workflow)
        self.assertIn('cron: "0 7 * * *"', workflow)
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
        self.assertCountEqual(
            package["needs"],
            [
                "classify",
                "package_matrix",
                "unit_tests",
                "board_qualification",
                "release_rehearsal",
                "graph_containment",
                "graph_containment_macos",
            ],
        )
        self.assertEqual(package["if"], "always()")
        package_step = package["steps"][0]
        package_env = package_step["env"]
        for env_key, dep in (
            ("CLASSIFY_RESULT", "classify"),
            ("PACKAGE_MATRIX_RESULT", "package_matrix"),
            ("UNIT_TESTS_RESULT", "unit_tests"),
            ("BOARD_RESULT", "board_qualification"),
            ("REHEARSAL_RESULT", "release_rehearsal"),
            ("GRAPH_LINUX_RESULT", "graph_containment"),
            ("GRAPH_MACOS_RESULT", "graph_containment_macos"),
        ):
            self.assertEqual(package_env[env_key], "${{ needs." + dep + ".result }}")
            self.assertIn(f'test "${env_key}" = "success"', package_step["run"])
        unit_tests = jobs["unit_tests"]
        self.assertNotIn("continue-on-error", unit_tests)
        self.assertIs(unit_tests["strategy"]["fail-fast"], False)
        shards = unit_tests["strategy"]["matrix"]["shard"]
        self.assertEqual(shards, [1, 2, 3])
        unit_steps = {s["name"]: s for s in unit_tests["steps"]}
        self.assertEqual(unit_steps["Check out"]["uses"], CHECKOUT_V7_0_1_PIN)
        self.assertIs(unit_steps["Check out"]["with"]["persist-credentials"], False)
        self.assertEqual(unit_steps["Set up Python"]["with"]["python-version"], "3.12")
        unit_env = unit_steps["Unit tests"]["env"]
        self.assertEqual(unit_env["EXCLUDE_TEST_PREFIXES"], "${{ needs.classify.outputs.exclude_test_prefixes }}")
        self.assertEqual(unit_env["SHARD_INDEX"], "${{ matrix.shard }}")
        self.assertEqual(unit_env["SHARD_COUNT"], str(len(shards)))
        unit_run = unit_steps["Unit tests"]["run"]
        self.assertIn(
            'python scripts/run_unittest_parallel.py --shard-index "$SHARD_INDEX" --shard-count "$SHARD_COUNT" --exclude-prefix "$EXCLUDE_TEST_PREFIXES"',
            unit_run,
        )
        self.assertIn(
            'python scripts/run_unittest_parallel.py --shard-index "$SHARD_INDEX" --shard-count "$SHARD_COUNT"\n',
            unit_run,
        )
        self.assertNotIn("continue-on-error", package)
        self.assertTrue(all(not step.get("continue-on-error") for step in package["steps"]))
        qualification = jobs["board_qualification"]
        self.assertEqual(qualification["steps"][0]["with"]["ref"],
                         "${{ github.event.pull_request.head.sha || github.sha }}")
        self.assertNotIn("continue-on-error", qualification)
        self.assertIn("python scripts/run_unittest_parallel.py --exclude-prefix \"$EXCLUDE_TEST_PREFIXES\"", workflow)
        self.assertIn("python scripts/run_unittest_parallel.py\n", workflow)
        self.assertIn("      - name: Compile sources\n", workflow)
        self.assertIn('          --package-spec "$GITHUB_WORKSPACE"\n', workflow)
        self.assertNotIn("--allow-package-index", workflow)
        self.assertNotIn("--upgrade-pip", workflow)

    def test_ci_docs_only_fast_path_is_fail_closed_and_preserves_doc_checks(self) -> None:
        parsed = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        triggers = parsed.get("on", parsed.get(True))
        self.assertNotIn("paths-ignore", triggers.get("pull_request") or {})
        self.assertEqual(triggers.get("schedule"), [{"cron": "0 7 * * *"}])
        jobs = parsed["jobs"]
        for output_name in ("docs_only", "run_board", "run_graph_containment", "run_release_rehearsal", "exclude_test_prefixes"):
            self.assertEqual(jobs["classify"]["outputs"][output_name], f"${{{{ steps.scope.outputs.{output_name} }}}}")
        self.assertEqual(jobs["classify"]["steps"][0]["if"], "github.event_name == 'pull_request'")
        self.assertEqual(jobs["classify"]["steps"][0]["with"]["fetch-depth"], 2)
        self.assertIn('git show "$base_parent:scripts/classify_ci_scope.py"', jobs["classify"]["steps"][1]["run"])
        self.assertIn("python3 -I - --all-outputs", jobs["classify"]["steps"][1]["run"])
        for job_name in (
            "package_matrix",
            "unit_tests",
            "release_rehearsal",
            "board_qualification",
            "graph_containment",
            "graph_containment_macos",
        ):
            self.assertIn("classify", jobs[job_name]["needs"])
        self.assertEqual(jobs["package_matrix"]["if"], "always() && !cancelled()")
        self.assertEqual(
            jobs["unit_tests"]["if"],
            "always() && !cancelled() && needs.classify.outputs.docs_only != 'true'",
        )
        self.assertEqual(
            jobs["release_rehearsal"]["if"],
            "always() && !cancelled() && needs.classify.outputs.docs_only != 'true' && needs.classify.outputs.run_release_rehearsal != 'false'",
        )
        self.assertEqual(
            jobs["board_qualification"]["if"],
            "always() && !cancelled() && needs.classify.outputs.docs_only != 'true' && needs.classify.outputs.run_board != 'false'",
        )
        for job_name in ("graph_containment", "graph_containment_macos"):
            self.assertEqual(
                jobs[job_name]["if"],
                "always() && !cancelled() && needs.classify.outputs.docs_only != 'true' && needs.classify.outputs.run_graph_containment != 'false'",
            )
        steps_by_name = {s["name"]: s for s in jobs["package_matrix"]["steps"]}
        for kept in ("Privacy scan", "Documentation lifecycle", "Current release documentation", "Guard package workflow templates", "Release readiness"):
            self.assertNotIn("docs_only != 'true'", str(steps_by_name[kept].get("if", "")))
        self.assertEqual(
            steps_by_name["Unit tests"]["if"],
            "matrix.python-version != '3.12' && needs.classify.outputs.docs_only != 'true'",
        )
        self.assertEqual(
            steps_by_name["Unit tests"]["env"]["EXCLUDE_TEST_PREFIXES"],
            "${{ needs.classify.outputs.exclude_test_prefixes }}",
        )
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
        for rehearsal_step in (
            "Verify the base install without optional dependencies",
            "Easy-mode smoke with the base install",
            "Fresh-clone rehearsal",
            "Package-install first-user rehearsal",
        ):
            self.assertIn("needs.classify.outputs.run_release_rehearsal != 'false'", str(steps_by_name[rehearsal_step].get("if", "")))
        package_script = jobs["package"]["steps"][0]["run"]
        base_env = {
            "CLASSIFY_RESULT": "success",
            "PACKAGE_MATRIX_RESULT": "success",
            "UNIT_TESTS_RESULT": "success",
            "BOARD_RESULT": "success",
            "REHEARSAL_RESULT": "success",
            "GRAPH_LINUX_RESULT": "success",
            "GRAPH_MACOS_RESULT": "success",
            "DOCS_ONLY": "false",
            "RUN_BOARD": "true",
            "RUN_RELEASE_REHEARSAL": "true",
            "RUN_GRAPH_CONTAINMENT": "true",
        }
        docs_skipped = {
            "DOCS_ONLY": "true",
            "BOARD_RESULT": "skipped",
            "REHEARSAL_RESULT": "skipped",
            "GRAPH_LINUX_RESULT": "skipped",
            "GRAPH_MACOS_RESULT": "skipped",
        }
        for overrides, expect_ok in (
            ({}, True),
            ({**docs_skipped, "UNIT_TESTS_RESULT": "skipped"}, True),
            ({"DOCS_ONLY": "false", "UNIT_TESTS_RESULT": "skipped"}, False),
            ({"DOCS_ONLY": "", "UNIT_TESTS_RESULT": "skipped"}, False),
            ({"DOCS_ONLY": "false", "UNIT_TESTS_RESULT": "failure"}, False),
            ({**docs_skipped, "UNIT_TESTS_RESULT": "failure"}, False),
        ):
            res = subprocess.run(["bash", "-c", package_script], env={**os.environ, **base_env, **overrides}, capture_output=True, text=True)
            self.assertEqual(res.returncode == 0, expect_ok, msg=(overrides, res.stderr))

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
        self.assertIn(CURRENT_SPEC, troubleshooting)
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

    def test_packaged_graph_docs_link_target_is_packaged(self) -> None:
        packaged = {target for _source, target, _kind in code_mower_package.PACKAGE_FILES}

        self.assertIn("docs/context-graph-lifecycle.md", packaged)
        self.assertTrue((ROOT / "docs" / "context-graph-lifecycle.md").is_file())
        for doc in ("docs/graphify-evaluation.md", "docs/context-provider-contract.md"):
            text = (ROOT / doc).read_text(encoding="utf-8")
            if "context-graph-lifecycle.md" in text:
                self.assertIn(doc, packaged)

    def test_runbook_fetches_the_release_tag_into_the_release_checkout(self) -> None:
        doc = (ROOT / "docs" / "pypi-release.md").read_text(encoding="utf-8")
        fetch = (
            'git -C "$RELEASE_CHECKOUT" fetch --no-tags origin '
            '"+refs/tags/v1.4.2:refs/tags/v1.4.2"'
        )
        assertion = 'test "$(git -C "$RELEASE_CHECKOUT" rev-list -n 1 v1.4.2)" = "$RELEASE_SHA"'

        self.assertIn(fetch, doc)
        self.assertLess(doc.index(fetch), doc.index(assertion))

    def test_current_runbook_does_not_authorize_hosted_devin_creation(self) -> None:
        runbook = self._runbook_section()
        self.assertIn("--required-providers claude,codex", runbook)
        self.assertNotIn("--required-providers claude,codex,devin", runbook)
        self.assertNotIn("DEVIN_PERMISSIONS_OWNER_CONFIRMED=", runbook)
        self.assertIn("No paid hosted Devin creation is authorized", runbook)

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

    def test_ordered_runbook_bash_blocks_declare_the_fail_fast_contract(self) -> None:
        blocks = re.findall(r"```bash\n(.*?)```", self._runbook_section(), flags=re.DOTALL)

        self.assertTrue(blocks)
        for index, block in enumerate(blocks, start=1):
            with self.subTest(block=index):
                self.assertEqual(block.splitlines()[0], "set -euo pipefail")

    def test_runbook_defines_every_variable_before_it_is_used(self) -> None:
        runbook = self._runbook_section()

        self.assertEqual(
            release_readiness._post_merge_variable_flow_problems(runbook), []
        )
        self.assertNotIn("CODE_MOWER_RELEASE_CHECKOUT", runbook)

    def test_runbook_dispatches_name_the_expected_release_commit(self) -> None:
        runbook = self._runbook_section()

        self.assertEqual(
            runbook.count('\n  -f expected_sha="$RELEASE_SHA"\n'),
            3,
            "every workflow_dispatch must name the exact release commit",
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
                f"This source defines Code Mower `{CURRENT_TAG}`, with package spec "
                f"`{CURRENT_SPEC}`. Confirm the release tag on GitHub Releases "
                "and the package version on the selected index before using an "
                "index install command; source version and publication state are "
                "separate facts."
            ),
        )
        self.assertEqual(
            code_mower_versioning.tagged_doc_url(__version__),
            (
                "https://github.com/codemower-ai/code-mower/blob/"
                f"{CURRENT_TAG}/docs/try-in-10-minutes.md"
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
        self.assertIn(f"included in `{CURRENT_SPEC}`", sessions)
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
            f"The {CURRENT_TAG} source defines package-index entrypoint `{CURRENT_SPEC}`\n"
            f"  (GitHub tag `{CURRENT_TAG}`)",
            public_release,
        )
        self.assertIn(f"The {CURRENT_TAG} supervised-pilot source includes", public_release)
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
        self.assertIn(f"uv tool install --python 3.12 {CURRENT_SPEC}", install)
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


if __name__ == "__main__":
    unittest.main()
