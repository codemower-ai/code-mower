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

from code_mower import audit_labeler_lib, audit_publication, builder_lineage, cloud_audit_lane, init as cm_init, package as cm_package  # noqa: E402
from code_mower.package_manifest import PACKAGE_FILES, TEMPLATE_FILES  # noqa: E402
from tests.legacy_config_fixtures import dogfood_config  # noqa: E402
class CloudAuditLaneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_config = dogfood_config()
    def test_render_validate_and_reject_unsafe_inputs(self) -> None:
        with mock.patch.object(cloud_audit_lane, "__version__", "1.14.0"):
            yml = cloud_audit_lane.render_cloud_audit_workflow(self.repo_config)
            self.assertTrue(cloud_audit_lane.validate_cloud_audit_workflow(yml) == [] and 'CODE_MOWER_PACKAGE_SPEC: "."' in yml and "@openai/codex@0.169.0" in yml and "self-hosted" not in yml)
            with self.assertRaisesRegex(ValueError, "not released yet"):
                cloud_audit_lane.render_cloud_audit_workflow({"repositories": [{"slug": "owner/app"}], "publication": {"include_structured_findings": True}})
        with self.assertRaisesRegex(ValueError, "include_structured_findings: true"):
            cloud_audit_lane.render_cloud_audit_workflow({"repositories": [{"slug": "owner/app"}]})
        with mock.patch.object(cloud_audit_lane, "__version__", "1.15.0"):
            self.assertTrue('CODE_MOWER_PACKAGE_SPEC: "code-mower==1.15.0"' in cloud_audit_lane.render_cloud_audit_workflow(self.repo_config) and '"{\\"needs-audit\\":\\"\\"}"' in cloud_audit_lane.render_cloud_audit_workflow({"publication": {"include_structured_findings": True}, "lanes": {"codex": {"type": "audit", "provider": "codex", "labels": {"needs": "needs-audit"}}, "claude": {"type": "audit", "provider": "claude", "labels": {"needs": "needs-audit"}}}}))
        parsed = yaml.safe_load(yml)
        on_cfg = parsed.get("on", parsed.get(True))
        self.assertTrue({"pull_request_target", "repository_dispatch", "workflow_dispatch"} <= set(on_cfg) and {"code-mower-cloud-review", "code-mower-local-audit-published"} <= set(on_cfg["repository_dispatch"]["types"]))
        self.assertTrue(all(j["runs-on"] == "ubuntu-latest" and "vars.CODE_MOWER_CLOUD_AUDIT_UBUNTU_ENABLED == 'true'" in j["if"] for j in parsed["jobs"].values()))
        req_if, audit_run = parsed["jobs"]["request"]["if"], next(s["run"] for s in parsed["jobs"]["audit"]["steps"] if s.get("id") == "run_audit")
        self.assertTrue("github.event.pull_request.head.repo.full_name == github.repository" in req_if and "github.event.pull_request.base.ref == github.event.repository.default_branch" in req_if)
        self.assertTrue(all(n in audit_run for n in ("is-published", "FORCE_RERUN", "umask 077", 'ISO_HOME="$(mktemp -d "${RUNNER_TEMP}/cm-home-XXXXXX")"', 'chmod 700 "${ISO_HOME}"', "unset ANTHROPIC_API_KEY", "unset OPENAI_API_KEY", 'export CODE_MOWER_CLAUDE_KEEP_AUTH_ENV="1"', '-m "${CODE_MOWER_CODEX_MODEL}"', '--base-ref "origin/${DEFAULT_BRANCH}"', "staged=true", "Cloud ${CODE_MOWER_LOCAL_AUDIT_LANE} audit exited")))
        self.assertTrue("'.base.ref // \"\"'" in yml and "steps.run_audit.outputs.staged == 'true'" in yml and "CODE_MOWER_VERDICT_ARTIFACT_DIR" not in yml and "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9" in yml and "tools/audit_publication.py prepare-label-event" in yml and 'gh workflow run "${GATE_WORKFLOW}"' in yml and "code-mower.yml code-mower-gate.yml" in yml and "CODE_MOWER_GATE_CONTEXT" in yml and "changes.base.ref.from" in yml and "CODE_MOWER_AUDIT_PUBLICATION:" in yml)
        for kwargs in ({"package_spec": "code-mower"}, {"package_spec": "code-mower==1.14.0"}, {"package_spec": "dist/code_mower-1.14.0-py3-none-any.whl"}, {"package_spec": "https://evil.invalid/pkg.whl"}, {"package_spec": "../escape.whl"}, {"enabled_var": "bad-var"}, {"timeout_minutes": 1}, {"timeout_minutes": True}, {"python_version": "3.11"}, {"lanes": ("unknown",)}, {"codex_npm_spec": "@openai/codex@latest"}, {"codex_npm_spec": "@evil/codex@1.0.0"}, {"claude_model": "sonnet;rm -rf /"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                cloud_audit_lane.render_cloud_audit_workflow(self.repo_config, **kwargs)
        for bad_cfg in ({"lanes": {"codex": {"type": "audit", "provider": "codex", "enabled_by_default": False}}}, {"lanes": {"codex": {"type": "audit", "provider": "codex", "informational": True}}}, {"lanes": {"codex": {"type": "audit", "provider": "codex", "trigger_policy": "manual"}}}):
            with self.assertRaisesRegex(ValueError, "all configured cloud audit lanes are disabled"):
                cloud_audit_lane.extract_cloud_audit_lanes(bad_cfg)
        with self.assertRaisesRegex(ValueError, "disabled or non-merge-authority"):
            cloud_audit_lane.extract_cloud_audit_lanes({"lanes": {"codex": {"type": "audit", "provider": "codex", "enabled_by_default": False}, "claude": {"type": "audit", "provider": "claude"}}}, lanes=("codex",))
        c_yml = cloud_audit_lane.render_cloud_audit_workflow(self.repo_config, lanes=("codex",), package_spec="dist/code_mower-1.15.0-py3-none-any.whl", enabled_var="CUSTOM_CLOUD_AUDIT_ENABLED", timeout_minutes=45, codex_model="gpt-5.4", codex_npm_spec="@openai/codex@0.114.0")
        self.assertTrue(("code-mower @ git+https://github.com/codemower-ai/code-mower.git@" + ("a" * 40)) in cloud_audit_lane.render_cloud_audit_workflow(self.repo_config, package_spec="code-mower @ git+https://github.com/codemower-ai/code-mower.git@" + ("a" * 40)) and cloud_audit_lane.validate_cloud_audit_workflow(c_yml, enabled_var="CUSTOM_CLOUD_AUDIT_ENABLED") == [] and any("echoes a secret" in e for e in cloud_audit_lane.validate_cloud_audit_workflow(c_yml.replace("unset ANTHROPIC_API_KEY", "echo $OPENAI_API_KEY"), enabled_var="CUSTOM_CLOUD_AUDIT_ENABLED")) and any("unpinned action" in e for e in cloud_audit_lane.validate_cloud_audit_workflow(c_yml.replace("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "actions/checkout@v4"), enabled_var="CUSTOM_CLOUD_AUDIT_ENABLED")))
    def test_author_exclusion_handoffs_live_config_and_provenance(self) -> None:
        lanes, head, prev, both = cloud_audit_lane.extract_cloud_audit_lanes(self.repo_config), "a" * 40, "b" * 40, ("needs-codex-audit", "needs-claude-audit")
        req_ctx = {"schema": "code_mower.contextPolicy.v1", "connection": "jira_ctx", "policy_version": "v1", "required": True}
        self.assertTrue(all(x == y for x, y in (([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config=self.repo_config, pr_author="dev", pr_labels=("needs-codex-audit",), pr_head_ref="feat/x")], ["codex"]), ([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config={**self.repo_config, "merge_authority_excludes_author": False}, pr_author="dev", pr_labels=(*both, "builder:codex"), pr_head_ref="feat/x")], ["claude"]), ([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config=None, pr_author="dev", pr_labels=(*both, "builder:claude_audit"), pr_head_ref="feat/x")], ["codex"]), ([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config={"publication": {"include_structured_findings": True}, "lanes": {"codex": {"type": "audit", "provider": "codex", "enabled_by_default": False}, "claude_audit": {"type": "audit", "provider": "claude"}}}, pr_author="dev", pr_labels=both, pr_head_ref="feat/x")], ["claude"]), (cloud_audit_lane.select_cloud_audit_lanes(lanes, config={**self.repo_config, "publication": {"include_structured_findings": False}}, pr_author="dev", pr_labels=both, pr_head_ref="feat/x"), []), ([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config={**self.repo_config, "profiles": {"recommended": {"description": "codex only", "lanes": ["codex"]}}}, pr_author="dev", pr_labels=both, pr_head_ref="feat/x", profile_id="recommended")], ["codex"]), (cloud_audit_lane.select_cloud_audit_lanes(lanes, config=self.repo_config, pr_author="dev", pr_labels=both, pr_head_ref="feat/x", profile_id="thin"), []), (cloud_audit_lane.select_cloud_audit_lanes(lanes, config={**self.repo_config, "context": req_ctx}, pr_author="dev", pr_labels=both, pr_head_ref="feat/x"), []), (cloud_audit_lane.select_cloud_audit_lanes(lanes, config={"lanes": {"gitar": {"type": "audit", "provider": "gitar"}}}, pr_author="dev", pr_labels=both, pr_head_ref="feat/x"), []), (cloud_audit_lane.select_cloud_audit_lanes(lanes, config={}, pr_author="dev", pr_labels=both, pr_head_ref="feat/x"), []))))
        ep = {"sequence": 1, "kind": "handoff", "repo": "owner/repo", "pr_number": 7, "branch": "antigravity/feat", "source_lane": "codex", "destination_lane": "antigravity", "expected_head": prev, "resulting_head": head, "writer_state": "completed"}
        handoff_comment = {"user": {"login": "maintainer"}, "body": f"<!-- {builder_lineage.LINEAGE_MARKER}: {json.dumps({'schema': builder_lineage.LINEAGE_SCHEMA, 'episodes': [ep]}, separators=(',', ':'), sort_keys=True)} -->"}
        self.assertEqual([x["lane"] for x in cloud_audit_lane.select_cloud_audit_lanes(lanes, config={**self.repo_config, "decisions": {"authorities": ["maintainer"]}}, pr_author="dev", pr_labels=(*both, "builder:antigravity"), pr_head_ref="antigravity/feat", pr_comments=[handoff_comment], repo_slug="owner/repo", pr_number=7, head_sha=head)], ["claude"])
        with tempfile.TemporaryDirectory() as tmp:
            out_file, fake_io = Path(tmp) / "gh_out", mock.MagicMock()
            fake_io.request.side_effect, fake_io.pages.return_value = [{"head": {"sha": head, "ref": "feat/x", "repo": {"full_name": "owner/repo"}}, "user": {"login": "dev"}, "labels": [], "commits": 2}, {"id": 99, "full_name": "owner/repo", "default_branch": "main"}], [{"sha": head, "commit": {"message": "only one of two"}}]
            with mock.patch.object(audit_publication, "GitHub", return_value=fake_io), mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo", "GH_TOKEN": "tok", "PR_NUMBER": "7", "PR_HEAD_SHA": head, "CLOUD_AUDIT_LANES_JSON": json.dumps(list(lanes)), "GITHUB_OUTPUT": str(out_file), "CODE_MOWER_CONFIG_PATH": str(Path(tmp) / "missing.yml"), "FORCE_RERUN": "true"}, clear=False):
                self.assertEqual((cloud_audit_lane.main(["select-lanes"]), cloud_audit_lane.main(["is-published"])), (0, 1))
            self.assertIn("ready=false", out_file.read_text(encoding="utf-8"))
    def test_audit_publication_accepts_cloud_workflow_and_fails_closed(self) -> None:
        head, source, repo = "a" * 40, "b" * 40, {"id": 99, "full_name": "owner/repo", "default_branch": "main"}
        val = {"schema": audit_publication.SCHEMA, "repository_id": 99, "pr_number": 7, "head_sha_start": head, "head_sha_end": head, "lane": "codex", "verdict": "PASS", "created_at": 1_700_000_000, "source_run_id": 500, "source_run_attempt": 1, "source_job_id": 501, "base_ref": "main"}
        raw, pub_dig = audit_publication.canonical(val), audit_publication.digest(audit_publication.canonical(val))
        pub_run = {"id": 600, "path": audit_publication.WORKFLOW, "name": audit_publication.WORKFLOW_NAME, "event": "repository_dispatch", "run_attempt": 1, "status": "completed", "conclusion": "success", "head_branch": "main", "head_sha": source, "repository": repo, "head_repository": repo}
        comment = {"id": 700, "user": {"login": "github-actions[bot]"}, "body": audit_publication.render(val, pub_run, 700)}
        class _IO:
            repo = "owner/repo"
            def __init__(self, base_ref: str = "main") -> None: self.base_ref = base_ref
            def request(self, path: str, **_kw: object) -> dict: return {"": repo, "/pulls/7": {"number": 7, "state": "open", "head": {"sha": head, "repo": repo}, "base": {"ref": self.base_ref, "repo": repo}}, "/actions/runs/600": dict(pub_run)}.get(path, {"id": 500, "run_attempt": 1, "path": audit_publication.CLOUD_AUDIT_WORKFLOW, "event": "repository_dispatch", "head_branch": "main", "head_sha": source, "repository": repo, "head_repository": repo})
            def pages(self, path: str, _key: str | None = None) -> list[dict]: return [{"id": 501, "run_id": 500, "run_attempt": 1, "name": "audit (codex)", "steps": [{"name": audit_publication.SEAL_PREFIX + pub_dig, "status": "completed", "conclusion": "success"}]}] if "/actions/runs/500/" in path else ([{"run_id": 600, "status": "completed", "conclusion": "success", "name": audit_publication.receipt_name(val, 700)}] if "/actions/runs/600/jobs" in path else ([comment] if "/issues/7/comments" in path else []))
        env = {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_WORKFLOW_REF": f"owner/repo/{audit_publication.CLOUD_AUDIT_WORKFLOW}@refs/heads/main"}
        event = {"action": audit_publication.CLOUD_REVIEW_EVENT, "repository": repo, "client_payload": {"pr_number": 7, "head_sha": head, "lane": "codex", "rerun": True}}
        self.assertTrue(audit_publication.prepare_review(event, env, _IO())["rerun"])
        with self.assertRaises(audit_publication.Refused):
            audit_publication.prepare_review({**event, "action": "code-mower-local-review"}, env, _IO())
        pub_env = {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": f"owner/repo/{audit_publication.WORKFLOW}@refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "600", "GITHUB_SHA": source}
        with self.assertRaisesRegex(audit_publication.Refused, "PR target/head changed"):
            audit_publication.publish({"action": audit_publication.EVENT, "repository": repo, "client_payload": {"artifact": raw, "digest": pub_dig, "pr_number": 7}}, pub_env, _IO("feature"), now=1_700_000_010)
        prep_io = _IO()
        prep_io.request = lambda p, _orig=prep_io.request, **k: (_ for _ in ()).throw(AssertionError(p)) if p == "/actions/runs/500" else _orig(p, **k)
        prep = audit_publication.prepare_label_event({"action": audit_publication.LABEL_EVENT, "client_payload": {"publication_run_id": 600, "lane": "codex"}}, {}, prep_io)
        self.assertEqual((prep["issue"]["number"], prep["issue"]["head"]["sha"]), (7, head))
        with self.assertRaises(audit_publication.Refused):
            audit_publication.prepare_label_event({"action": audit_publication.LABEL_EVENT, "client_payload": {"publication_run_id": 600, "lane": "codex"}}, {}, _IO("feature"))
        for base_ref, expected in (("main", True), ("feature", False)):
            io_inst = _IO(base_ref)
            with mock.patch.object(audit_labeler_lib, "github_request_with_fallback", side_effect=lambda _m, p, _io=io_inst, **_k: _io.request(p.removeprefix("/repos/owner/repo"))):
                self.assertIs(audit_labeler_lib.github_actions_comment_attested(repo="owner/repo", body=comment["body"], comment_id=700, issue_number=7, head_sha=head, workflow_paths=(audit_publication.WORKFLOW,), tokens=(audit_labeler_lib.GitHubToken("GH_TOKEN", "tok"),), actions_run_lookup=lambda rid, _io=io_inst: _io.request(f"/actions/runs/{rid}"), jobs_lookup=lambda rid, _io=io_inst: _io.pages(f"/actions/runs/{rid}/jobs"), repository_lookup=lambda: repo), expected)
        pub_with_jobs = {**pub_run, "publication_jobs": _IO().pages("/actions/runs/600/jobs")}
        self.assertTrue(audit_publication.attested(body=comment["body"], comment_id=700, repo="owner/repo", issue_number=7, head_sha=head, run=pub_with_jobs, repository=repo, base_ref="main") and audit_publication.attested(body=comment["body"], comment_id=700, repo="owner/repo", issue_number=7, head_sha=head, run=pub_with_jobs, repository=repo) and not audit_publication.attested(body=comment["body"], comment_id=700, repo="owner/repo", issue_number=7, head_sha=head, run=pub_with_jobs, repository=repo, base_ref="feature"))
    def test_init_cloud_audit_ubuntu_and_actionlint_and_manifest(self) -> None:
        for pat, kw in (("reusable_gate_ref >= v1.15.0", {"profile_id": "thin", "reusable_gate_ref": "v1.14.0"}), ("context.required=true", {"profile_id": "recommended", "context_connection": "jira_ctx", "context_required": True})):
            with self.assertRaisesRegex(cm_init.ConfigError, pat):
                cm_init.render_init_plan(self.repo_config, cloud_audit_ubuntu=True, **kw)
        plan, scoped_plan = cm_init.render_init_plan(self.repo_config, profile_id="thin", cloud_audit_ubuntu=True), cm_init.render_init_plan({**self.repo_config, "profiles": {**self.repo_config["profiles"], "codex_only": {"description": "codex only", "lanes": ["codex"]}}}, profile_id="codex_only", cloud_audit_ubuntu=True, context_connection="jira_ctx", context_required=False)
        self.assertTrue(next(e for e in scoped_plan.data["generated_files"] if e["path"] == cloud_audit_lane.CLOUD_AUDIT_WORKFLOW_PATH)["lanes"] == ["codex"] and {cloud_audit_lane.CLOUD_AUDIT_WORKFLOW_PATH, cm_init.AUDIT_PUBLICATION_WORKFLOW_PATH, "tools/audit_publication.py"} <= {e["path"] for e in plan.data["generated_files"]} and cloud_audit_lane.CLOUD_AUDIT_ENABLED_VAR in plan.data["required_variables"] and {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"} <= set(plan.data["required_secrets"]) and "Code Mower Cloud Audits (Ubuntu)" not in next(e for e in plan.data["generated_files"] if e["path"] == cm_init.THIN_WORKFLOW_PATH)["workflow_run_workflows_yaml"])
        with tempfile.TemporaryDirectory() as tmp:
            result = cm_init.apply_init_plan(plan, out := Path(tmp) / "out", actionlint_bin=shutil.which("actionlint"))
            self.assertTrue((rf := out / cloud_audit_lane.CLOUD_AUDIT_WORKFLOW_PATH).is_file() and (not shutil.which("actionlint") or (result["actionlint"]["status"], subprocess.run(["actionlint", str(rf)], capture_output=True, text=True, check=False).returncode) == ("passed", 0)))
        self.assertTrue(("src/code_mower/cloud_audit_lane.py", "src/code_mower/cloud_audit_lane.py", "core") in PACKAGE_FILES and ("workflow", "src/code_mower/templates/workflows/cloud-audit-ubuntu.yml.j2") in TEMPLATE_FILES and (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8") == cm_package.committed_package_manifest_text(cm_package.generate_committed_package_manifest(ROOT)))
if __name__ == "__main__":
    unittest.main()
