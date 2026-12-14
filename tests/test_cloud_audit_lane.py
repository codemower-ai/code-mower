"""Tests for the opt-in GitHub-hosted ubuntu-latest cloud audit lane."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from code_mower import audit_publication, builder_lineage, cloud_audit_lane, config as cm_config, init as cm_init, package as cm_package  # noqa: E402
from code_mower.package_manifest import PACKAGE_FILES, TEMPLATE_FILES  # noqa: E402


class CloudAuditLaneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_config = cm_config.load_config(ROOT / "code-mower.yml")

    def test_render_and_validate_default_workflow_invariants(self) -> None:
        yml = cloud_audit_lane.render_cloud_audit_workflow(self.repo_config)
        self.assertEqual(cloud_audit_lane.validate_cloud_audit_workflow(yml), [])
        self.assertTrue('CODE_MOWER_PACKAGE_SPEC: "."' in yml and "@openai/codex@0.169.0" in yml and "self-hosted" not in yml)
        parsed = yaml.safe_load(yml)
        self.assertTrue({"pull_request_target", "repository_dispatch", "workflow_dispatch"} <= set(parsed.get("on", parsed.get(True))))
        for job in parsed["jobs"].values():
            self.assertEqual(job["runs-on"], "ubuntu-latest")
            self.assertIn("vars.CODE_MOWER_CLOUD_AUDIT_UBUNTU_ENABLED == 'true'", job["if"])
        req_if = parsed["jobs"]["request"]["if"]
        self.assertTrue("github.event.pull_request.head.repo.full_name == github.repository" in req_if and "github.event.pull_request.base.ref == github.event.repository.default_branch" in req_if)
        audit_run = next(s["run"] for s in parsed["jobs"]["audit"]["steps"] if s.get("id") == "run_audit")
        for needle in ("is-published", "FORCE_RERUN", "umask 077", 'ISO_HOME="$(mktemp -d "${RUNNER_TEMP}/cm-home-XXXXXX")"', 'chmod 700 "${ISO_HOME}"', "unset ANTHROPIC_API_KEY", "unset OPENAI_API_KEY", 'export CODE_MOWER_CLAUDE_KEEP_AUTH_ENV="1"', '-m "${CODE_MOWER_CODEX_MODEL}"', '--base-ref "origin/${DEFAULT_BRANCH}"', "staged=true", "Cloud ${CODE_MOWER_LOCAL_AUDIT_LANE} audit exited"):
            self.assertIn(needle, audit_run)
        self.assertTrue("'.base.ref // \"\"'" in yml and "steps.run_audit.outputs.staged == 'true'" in yml)

    def test_render_rejects_unsafe_or_disabled_inputs_and_validator_catches_regressions(self) -> None:
        for kwargs in ({"package_spec": "code-mower"}, {"package_spec": "code-mower==1.14.0"}, {"package_spec": "dist/code_mower-1.14.0-py3-none-any.whl"}, {"package_spec": "https://evil.invalid/pkg.whl"}, {"package_spec": "../escape.whl"}, {"enabled_var": "bad-var"}, {"timeout_minutes": 1}, {"timeout_minutes": True}, {"python_version": "3.11"}, {"lanes": ("unknown",)}, {"codex_npm_spec": "@openai/codex@latest"}, {"codex_npm_spec": "@evil/codex@1.0.0"}, {"claude_model": "sonnet;rm -rf /"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                cloud_audit_lane.render_cloud_audit_workflow(self.repo_config, **kwargs)
        with self.assertRaisesRegex(ValueError, "not released yet"):
            cloud_audit_lane.render_cloud_audit_workflow({"repositories": [{"slug": "owner/app"}]})
        for bad_cfg in ({"lanes": {"codex": {"type": "audit", "provider": "codex", "enabled_by_default": False}}}, {"lanes": {"codex": {"type": "audit", "provider": "codex", "informational": True}}}, {"lanes": {"codex": {"type": "audit", "provider": "codex", "trigger_policy": "manual"}}}):
            with self.assertRaisesRegex(ValueError, "all configured cloud audit lanes are disabled"):
                cloud_audit_lane.extract_cloud_audit_lanes(bad_cfg)
        git_pin = "code-mower @ git+https://github.com/codemower-ai/code-mower.git@" + ("a" * 40)
        self.assertIn(git_pin, cloud_audit_lane.render_cloud_audit_workflow(self.repo_config, package_spec=git_pin))
        yml = cloud_audit_lane.render_cloud_audit_workflow(self.repo_config, lanes=("codex",), package_spec="dist/code_mower-1.15.0-py3-none-any.whl", enabled_var="CUSTOM_CLOUD_AUDIT_ENABLED", timeout_minutes=45, codex_model="gpt-5.4", codex_npm_spec="@openai/codex@0.114.0")
        self.assertEqual(cloud_audit_lane.validate_cloud_audit_workflow(yml, enabled_var="CUSTOM_CLOUD_AUDIT_ENABLED"), [])
        self.assertTrue(any("echoes a secret" in e for e in cloud_audit_lane.validate_cloud_audit_workflow(yml.replace("unset ANTHROPIC_API_KEY", "echo $OPENAI_API_KEY"), enabled_var="CUSTOM_CLOUD_AUDIT_ENABLED")))
        self.assertTrue(any("unpinned action" in e for e in cloud_audit_lane.validate_cloud_audit_workflow(yml.replace("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "actions/checkout@v4"), enabled_var="CUSTOM_CLOUD_AUDIT_ENABLED")))

    def test_author_exclusion_handoffs_live_config_and_provenance(self) -> None:
        lanes = cloud_audit_lane.extract_cloud_audit_lanes(self.repo_config)
        head, prev = "a" * 40, "b" * 40
        self.assertEqual([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config={**self.repo_config, "merge_authority_excludes_author": False}, pr_author="dev", pr_labels=("builder:codex",), pr_head_ref="feat/x")], ["claude"])
        self.assertEqual([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config={}, pr_author="dev", pr_labels=("builder:claude_audit",), pr_head_ref="feat/x")], ["codex"])
        self.assertEqual([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config={"lanes": {"codex": {"type": "audit", "provider": "codex", "enabled_by_default": False}, "claude_audit": {"type": "audit", "provider": "claude"}}}, pr_author="dev", pr_head_ref="feat/x")], ["claude"])
        handoff_cfg = {**self.repo_config, "decisions": {"authorities": ["maintainer"]}}
        ep = {"sequence": 1, "kind": "handoff", "repo": "owner/repo", "pr_number": 7, "branch": "antigravity/feat", "source_lane": "codex", "destination_lane": "antigravity", "expected_head": prev, "resulting_head": head, "writer_state": "completed"}
        handoff_comment = {"user": {"login": "maintainer"}, "body": f"<!-- {builder_lineage.LINEAGE_MARKER}: {json.dumps({'schema': builder_lineage.LINEAGE_SCHEMA, 'episodes': [ep]}, separators=(',', ':'), sort_keys=True)} -->"}
        self.assertEqual([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config=handoff_cfg, pr_author="dev", pr_labels=("builder:antigravity",), pr_head_ref="antigravity/feat", pr_comments=[handoff_comment], repo_slug="owner/repo", pr_number=7, head_sha=head)], ["claude"])
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "gh_out"
            fake_io = mock.MagicMock()
            fake_io.request.side_effect = [{"head": {"sha": head, "ref": "feat/x", "repo": {"full_name": "owner/repo"}}, "user": {"login": "dev"}, "labels": [], "commits": 2}, {"id": 99, "full_name": "owner/repo", "default_branch": "main"}]
            fake_io.pages.return_value = [{"sha": head, "commit": {"message": "only one of two"}}]
            with mock.patch.object(audit_publication, "GitHub", return_value=fake_io), mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "GH_TOKEN": "tok", "PR_NUMBER": "7", "PR_HEAD_SHA": head, "CLOUD_AUDIT_LANES_JSON": json.dumps(list(lanes)), "GITHUB_OUTPUT": str(out_file), "CODE_MOWER_CONFIG_PATH": str(Path(tmp) / "missing.yml")}, clear=False):
                self.assertEqual(cloud_audit_lane.main(["select-lanes"]), 0)
            self.assertIn("ready=false", out_file.read_text(encoding="utf-8"))
        with mock.patch.dict(os.environ, {"FORCE_RERUN": "true"}, clear=False):
            self.assertEqual(cloud_audit_lane.main(["is-published"]), 1)

    def test_audit_publication_accepts_cloud_workflow_and_fails_closed(self) -> None:
        head, source, repo = "a" * 40, "b" * 40, {"id": 99, "full_name": "owner/repo", "default_branch": "main"}

        class _IO:
            repo = "owner/repo"
            def request(self, path: str, **_kw: object) -> dict:
                return repo if path == "" else ({"number": 7, "state": "open", "head": {"sha": head, "repo": repo}, "base": {"ref": "main", "repo": repo}} if path == "/pulls/7" else {"id": 500, "run_attempt": 1, "path": audit_publication.CLOUD_AUDIT_WORKFLOW, "event": "repository_dispatch", "head_branch": "main", "head_sha": source, "repository": repo, "head_repository": repo})
            def pages(self, _path: str, _key: str | None = None) -> list[dict]:
                return [{"id": 501, "run_id": 500, "run_attempt": 1, "name": "audit (codex)", "steps": []}]

        env = {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_WORKFLOW_REF": f"owner/repo/{audit_publication.CLOUD_AUDIT_WORKFLOW}@refs/heads/main"}
        event = {"action": audit_publication.CLOUD_REVIEW_EVENT, "repository": repo, "client_payload": {"pr_number": 7, "head_sha": head, "lane": "codex", "rerun": True}}
        self.assertTrue(audit_publication.prepare_review(event, env, _IO())["rerun"])
        with self.assertRaises(audit_publication.Refused):
            audit_publication.prepare_review({**event, "action": "code-mower-local-review"}, env, _IO())
        src, jobs, _ = audit_publication._load_verified_source_job(_IO(), {"source_run_id": 500, "source_run_attempt": 1, "lane": "codex"}, repo)
        self.assertEqual((src["path"], len(jobs)), (audit_publication.CLOUD_AUDIT_WORKFLOW, 1))

    def test_init_cloud_audit_ubuntu_and_actionlint_and_manifest(self) -> None:
        plan = cm_init.render_init_plan(self.repo_config, profile_id="thin", cloud_audit_ubuntu=True)
        self.assertTrue({cloud_audit_lane.CLOUD_AUDIT_WORKFLOW_PATH, cm_init.AUDIT_PUBLICATION_WORKFLOW_PATH, "tools/audit_publication.py"} <= {e["path"] for e in plan.data["generated_files"]} and cloud_audit_lane.CLOUD_AUDIT_ENABLED_VAR in plan.data["required_variables"] and {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"} <= set(plan.data["required_secrets"]))
        thin_wf = next(e for e in plan.data["generated_files"] if e["path"] == cm_init.THIN_WORKFLOW_PATH)
        self.assertIn("Code Mower Cloud Audits (Ubuntu)", thin_wf["workflow_run_workflows_yaml"])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            result = cm_init.apply_init_plan(plan, out, actionlint_bin=shutil.which("actionlint"))
            self.assertTrue((rendered_file := out / cloud_audit_lane.CLOUD_AUDIT_WORKFLOW_PATH).is_file())
            if shutil.which("actionlint"):
                self.assertEqual((result["actionlint"]["status"], subprocess.run(["actionlint", str(rendered_file)], capture_output=True, text=True, check=False).returncode), ("passed", 0))
        self.assertTrue(("src/code_mower/cloud_audit_lane.py", "src/code_mower/cloud_audit_lane.py", "core") in PACKAGE_FILES and ("workflow", "src/code_mower/templates/workflows/cloud-audit-ubuntu.yml.j2") in TEMPLATE_FILES and (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8") == cm_package.committed_package_manifest_text(cm_package.generate_committed_package_manifest(ROOT)))


if __name__ == "__main__":
    unittest.main()
