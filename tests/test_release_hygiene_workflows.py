"""Release hygiene tests for workflows, setup drift, and runbook release gates."""

from __future__ import annotations

import unittest
import json
import copy
import importlib.util
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from code_mower import migration as code_mower_migration
from code_mower import release_readiness
from code_mower import config as code_mower_config
from scripts import guard_package_workflows
from tests._release_hygiene_helpers import (
    _ReleaseHygieneBase,
    CHECKOUT_V6_PIN,
    CHECKOUT_V7_0_1_PIN,
    _reported_manifest_identity,
)


class ReleaseHygieneWorkflowsTests(_ReleaseHygieneBase):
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

    def test_repository_local_audit_wrappers_use_source_cli(self) -> None:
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
            from code_mower import agent_rules as cm_agent_rules, policy_spec

            (repo / ".code-mower").mkdir(parents=True)
            (repo / policy_spec.POLICY_SPEC_PATH).write_text(
                policy_spec.render_policy_yml(preset="team", gate_publisher="cloud_app"),
                encoding="utf-8",
            )
            (repo / cm_agent_rules.AGENT_RULES_PATH).write_text(
                cm_agent_rules.render_agent_rules_markdown(),
                encoding="utf-8",
            )
            pin = repo / "tools" / "code_mower_standalone_pin.env"
            pin.parent.mkdir(parents=True)
            pin.write_text('CODE_MOWER_STANDALONE_REF="v0.9.1-beta.1"\n', encoding="utf-8")

            with (
                mock.patch.object(
                    migration,
                    "_setup_drift_config_path",
                    return_value=config,
                ),
                mock.patch.object(
                    migration,
                    "_git_tracked_files",
                    return_value=(
                        {policy_spec.POLICY_SPEC_PATH, cm_agent_rules.AGENT_RULES_PATH},
                        True,
                    ),
                ),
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

    def test_shipped_saas_event_lanes_have_bot_authors(self) -> None:
        config_path = ROOT / "src/code_mower/templates/code-mower.example.yml"
        cfg = code_mower_config.load_config(config_path)
        for lane_id, lane in cfg["lanes"].items():
            if lane.get("driver") != "saas_event":
                continue
            provider_config = lane.get("provider_config")
            self.assertIsInstance(provider_config, dict, lane_id)
            self.assertTrue(provider_config.get("bot_authors"), lane_id)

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


if __name__ == "__main__":
    unittest.main()
