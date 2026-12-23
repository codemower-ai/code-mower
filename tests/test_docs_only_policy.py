"""Tests for opt-in `blocking.docs_only_severities` policy and git-diff enforcement (#1467)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from code_mower import antigravity_cli_audit_pr, codex_audit_pr, config as cm_config, policy_profiles, policy_spec, preflight, worker
from code_mower.github_app import policy_parity

_POLICY_DOCS_P0_P1 = """\
version: 2
preset: team
blocking:
  severities: [P0, P1, P2]
  docs_only_severities: [P0, P1]
lanes: [codex, claude]
gate_publisher: cloud_app
protected_paths: ["docs/security/"]
"""


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Test Bot", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test Bot", "GIT_COMMITTER_EMAIL": "test@example.com"})
    return subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


def _init_repo(tmp: str, *, policy_text: str | None = None) -> tuple[Path, str]:
    repo = Path(tmp) / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("initial\n", encoding="utf-8")
    if policy_text is not None:
        (repo / ".code-mower").mkdir()
        (repo / ".code-mower" / "policy.yml").write_text(policy_text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


class DocsOnlyPolicySpecTests(unittest.TestCase):
    def test_defaults_off_and_omitted_from_projection(self) -> None:
        spec = policy_spec.parse_policy_spec({"version": 2, "preset": "team"})
        self.assertIsNone(spec.docs_only_severities)
        self.assertNotIn("docs_only_severities", spec.to_dict()["blocking"])
        self.assertNotIn("docs_only_severities", policy_spec.export_cloud_gate_projection(spec))

    def test_valid_values_round_trip_and_projection_both_publishers(self) -> None:
        for pub in ("cloud_app", "github_actions"):
            spec = policy_spec.parse_policy_spec({"version": 2, "preset": "team", "gate_publisher": pub, "blocking": {"severities": ["P0", "P1", "P2"], "docs_only_severities": ["P1", "P0"]}})
            self.assertEqual(spec.docs_only_severities, ("P0", "P1"))
            self.assertEqual(policy_spec.export_cloud_gate_projection(spec)["docs_only_severities"], ["P0", "P1"])
            rendered = policy_spec.render_policy_yml(preset="team", gate_publisher=pub, docs_only_severities=["P0", "P1"])
            self.assertEqual(policy_spec.load_policy_spec_text(rendered).docs_only_severities, ("P0", "P1"))
            proj = policy_parity.export_repo_policy_projection(rendered)
            self.assertEqual(proj["docs_only_severities"], ["P0", "P1"])
            self.assertEqual(policy_parity.parse_repo_policy_projection(proj).docs_only_severities, ("P0", "P1"))

    def test_rejects_invalid_and_weakened_values_fail_closed(self) -> None:
        for bad in ([], ["P0"], ["P1"], ["P0", "P2"], ["P0", "P1", "P3"], "P0,P1", True):
            with self.subTest(bad=bad), self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.parse_policy_spec({"version": 2, "preset": "team", "blocking": {"severities": ["P0", "P1", "P2"], "docs_only_severities": bad}})
        with self.assertRaises(policy_spec.PolicySpecError):
            policy_spec.parse_policy_spec({"version": 2, "preset": "solo", "blocking": {"severities": ["P0", "P1"], "docs_only_severities": ["P0", "P1", "P2"]}})
        self.assertEqual(policy_parity.parse_repo_policy_projection({"docs_only_severities": ["P0"]}).policy_error, "repo_policy_invalid")
        self.assertEqual(policy_parity.parse_repo_policy_projection({"blocker_severities": ["P0", "P1"], "docs_only_severities": ["P0", "P1", "P2"]}).policy_error, "repo_policy_invalid")
        from tools import antigravity_shadow_helper
        antigravity_shadow_helper._validate_stdlib_v2({"version": 2, "preset": "team", "blocking": {"severities": ["P0", "P1", "P2"], "docs_only_severities": ["P0", "P1"]}}, Path(".code-mower/policy.yml"))
        for bad_blk in ({"docs_only_severities": ["P0"]}, {"severities": ["P0", "P1"], "docs_only_severities": ["P0", "P1", "P2"]}):
            with self.assertRaises(antigravity_shadow_helper.yaml_subset.ConfigError):
                antigravity_shadow_helper._validate_stdlib_v2({"version": 2, "preset": "solo", "blocking": bad_blk}, Path(".code-mower/policy.yml"))

    def test_policy_show_cloud_projection_and_control_knobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / ".code-mower" / "policy.yml"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(_POLICY_DOCS_P0_P1, encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = policy_profiles.main_policy(["show", "--config", str(cfg), "--cloud-projection"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["docs_only_severities"], ["P0", "P1"])
            view = policy_profiles.build_control_knobs_view(policy_spec.compile_policy_spec_to_config(policy_spec.load_policy_spec(cfg)))
            self.assertEqual(view["severities"]["docs_only_blocking"], ["P0", "P1"])
            self.assertIn("docs_only=P0, P1", policy_profiles.render_control_knobs_text(view))


class GitDiffDocsOnlyClassifierTests(unittest.TestCase):
    def test_pure_docs_100644_add_and_modify_passes_and_narrows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=_POLICY_DOCS_P0_P1)
            (repo / "README.md").write_text("# Updated\n", encoding="utf-8")
            (repo / "LICENSE").write_text("MIT\n", encoding="utf-8")
            (repo / "NOTICE").write_text("Notice\n", encoding="utf-8")
            (repo / "docs" / "guide.md").write_text("updated\n", encoding="utf-8")
            (repo / "docs" / "docs-manifest.yml").write_text("pages: []\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "docs update")
            head_sha = _git(repo, "rev-parse", "HEAD")
            self.assertTrue(cm_config.is_git_diff_docs_only(repo, base_sha, head_sha, protected_paths=("docs/security/",)))
            blockers, applied = cm_config.resolve_docs_only_blocker_severities(repo, base_sha, head_sha, lambda rp, a: _git(rp, *a), effective_blockers=frozenset({"P0", "P1", "P2"}))
            self.assertTrue(applied)
            self.assertEqual(blockers, frozenset({"P0", "P1"}))

    def test_executable_mode_change_and_symlink_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=_POLICY_DOCS_P0_P1)
            exe_doc = repo / "docs" / "run.md"
            exe_doc.write_text("#!/bin/sh\n", encoding="utf-8")
            exe_doc.chmod(0o755)
            _git(repo, "add", "docs/run.md")
            _git(repo, "commit", "-m", "add executable md")
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, _git(repo, "rev-parse", "HEAD")))

            _git(repo, "reset", "--hard", base_sha)
            (repo / "docs" / "guide.md").chmod(0o755)
            _git(repo, "add", "docs/guide.md")
            _git(repo, "commit", "-m", "chmod guide")
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, _git(repo, "rev-parse", "HEAD")))

            _git(repo, "reset", "--hard", base_sha)
            os.symlink("guide.md", repo / "docs" / "link.md")
            _git(repo, "add", "docs/link.md")
            _git(repo, "commit", "-m", "add symlink doc")
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, _git(repo, "rev-parse", "HEAD")))

    def test_deleted_protected_mixed_empty_and_path_rule_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=_POLICY_DOCS_P0_P1)
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, base_sha))
            _git(repo, "rm", "docs/guide.md")
            _git(repo, "commit", "-m", "delete doc")
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, _git(repo, "rev-parse", "HEAD")))

            _git(repo, "reset", "--hard", base_sha)
            (repo / "docs" / "security").mkdir(parents=True)
            (repo / "docs" / "security" / "runbook.md").write_text("sec\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "protected doc")
            blockers, applied = cm_config.resolve_docs_only_blocker_severities(repo, base_sha, _git(repo, "rev-parse", "HEAD"), lambda rp, a: _git(rp, *a), effective_blockers=frozenset({"P0", "P1", "P2"}))
            self.assertFalse(applied)
            self.assertEqual(blockers, frozenset({"P0", "P1", "P2"}))

            _git(repo, "reset", "--hard", base_sha)
            (repo / "docs" / "guide.md").write_text("edit\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "mixed")
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, _git(repo, "rev-parse", "HEAD")))

            _git(repo, "reset", "--hard", base_sha)
            (repo / "docs" / "guide.md").write_text("rule test\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "doc under rule")
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, _git(repo, "rev-parse", "HEAD"), path_profile_rules={"docs/guide.md": "regulated"}))


class DocsOnlyVerdictAndPreflightTests(unittest.TestCase):
    def test_verdict_demotion_and_preflight_enforcement(self) -> None:
        narrowed = frozenset({"P0", "P1"})
        self.assertEqual(cm_config.apply_blocker_severities_to_verdict(codex_audit_pr.CodexVerdict(verdict="BLOCKED", p2_count=1, prose="p2"), narrowed, policy_profile=None).verdict, "PASS")
        self.assertEqual(cm_config.apply_blocker_severities_to_verdict(codex_audit_pr.CodexVerdict(verdict="BLOCKED", p1_count=1, p2_count=1, prose="p1"), narrowed, policy_profile=None).verdict, "BLOCKED")
        from code_mower import decisions as cm_decisions
        blk_codex = codex_audit_pr.parse_structured_codex_verdict({"schema": codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "verdict": "blocked", "summary": "p1+p2", "findings": [{"severity": "P1", "title": "Broken", "file": "docs/guide.md", "line": 1, "detail": "d"}, {"severity": "P2", "title": "Nit", "file": "docs/guide.md", "line": 2, "detail": "d"}]}, blocker_severities=narrowed)
        self.assertEqual([f.severity for f in cm_decisions.extract_audit_findings(codex_audit_pr.format_comment(blk_codex, "a" * 40), lane="codex")], ["P1"])
        mk = lambda sev: {"returncode": 0, "head_sha": "a" * 40, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "blocked", "summary": sev, "findings": [{"severity": sev, "file": "README.md", "line": 1, "title": "note"}]}}  # noqa: E731
        self.assertEqual(antigravity_cli_audit_pr.format_antigravity_audit_comment(mk("P2"), blocker_severities=narrowed)[0], "PASS")
        self.assertEqual(antigravity_cli_audit_pr.format_antigravity_audit_comment(mk("P1"), blocker_severities=narrowed)[0], "BLOCKED")

        def _runner(sev: str) -> Any:
            return lambda _req: {"verdict": "blocked", "summary": "finding", "findings": [{"severity": sev, "file": "docs/guide.md", "line": 1, "title": "note"}]}

        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=_POLICY_DOCS_P0_P1)
            (repo / "docs" / "guide.md").write_text("updated docs\n", encoding="utf-8")
            _git(repo, "add", "docs/guide.md")
            _git(repo, "commit", "-m", "docs edit\n\nCODE_MOWER_BUILDER:antigravity")

            rep_p2 = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="codex", runner=_runner("P2"))
            self.assertEqual((rep_p2["fail_on"], rep_p2["verdict"]), ("P1", "pass"))
            rep_p1 = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="codex", runner=_runner("P1"))
            self.assertEqual((rep_p1["fail_on"], rep_p1["verdict"]), ("P1", "blocked"))
            rep_ovr = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="codex", fail_on="p2", runner=_runner("P2"))
            self.assertEqual((rep_ovr["fail_on"], rep_ovr["verdict"]), ("P2", "blocked"))

            (repo / "main.py").write_text("print(1)\n", encoding="utf-8")
            _git(repo, "add", "main.py")
            _git(repo, "commit", "-m", "add code\n\nCODE_MOWER_BUILDER:antigravity")
            rep_code = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="codex", runner=_runner("P2"))
            self.assertEqual((rep_code["fail_on"], rep_code["verdict"]), ("P2", "blocked"))

    def test_worker_passes_docs_only_flag_and_narrows_antigravity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=_POLICY_DOCS_P0_P1)
            (repo / "docs" / "guide.md").write_text("updated\n", encoding="utf-8")
            _git(repo, "add", "docs/guide.md")
            _git(repo, "commit", "-m", "docs edit")
            head_sha = _git(repo, "rev-parse", "HEAD")
            meta = {"base": {"ref": "main", "sha": base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": head_sha}}
            captured: list[Any] = []
            def _fake_codex(cfg: Any, r: str, n: int) -> Any:
                captured.append(cfg)
                return type("_R", (), {"repo": r, "pr_number": n, "head_sha_start": head_sha, "head_sha_end": head_sha, "verdict": "PASS", "parsed": None})()
            def _fake_agy(**_kw: Any) -> dict[str, Any]:
                return {"repo": "acme/demo", "pr_number": 9, "head_sha": head_sha, "head_sha_end": head_sha, "returncode": 0, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "blocked", "summary": "p2", "findings": [{"severity": "P2", "file": "docs/guide.md", "line": 1, "title": "nit"}], "parse_failed": False}}
            def _fake_agy_p1_p2(**_kw: Any) -> dict[str, Any]:
                return {"repo": "acme/demo", "pr_number": 9, "head_sha": head_sha, "head_sha_end": head_sha, "returncode": 0, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "blocked", "summary": "p1+p2", "findings": [{"severity": "P1", "file": "docs/guide.md", "line": 1, "title": "broken"}, {"severity": "P2", "file": "docs/guide.md", "line": 2, "title": "nit"}], "parse_failed": False}}
            out_codex, out_agy, out_agy_blk = Path(tmp) / "codex.json", Path(tmp) / "agy.json", Path(tmp) / "agy-blk.json"
            with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=base_sha), mock.patch.object(codex_audit_pr, "audit_pr", side_effect=_fake_codex), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", side_effect=_fake_agy):
                self.assertEqual(worker._exec_lane_job_with_token("codex", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=9, head_sha=head_sha, repo_path=repo, verdict_out=out_codex), 0)
                self.assertEqual(worker._exec_lane_job_with_token("antigravity", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=9, head_sha=head_sha, repo_path=repo, verdict_out=out_agy), 0)
            with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=base_sha), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", side_effect=_fake_agy_p1_p2):
                self.assertEqual(worker._exec_lane_job_with_token("antigravity", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=9, head_sha=head_sha, repo_path=repo, verdict_out=out_agy_blk), 0)
            self.assertTrue(captured[0].allow_docs_only_narrowing)
            self.assertEqual(json.loads(out_agy.read_text(encoding="utf-8"))["verdict"], "PASS")
            blk_art = json.loads(out_agy_blk.read_text(encoding="utf-8"))
            self.assertEqual((blk_art["verdict"], [f["severity"] for f in blk_art["findings"]]), ("BLOCKED", ["P1"]))

            # Standalone Antigravity CLI keeps verdict, blocker_count, and summary.json consistent after narrowing
            out_dir = Path(tmp) / "agy-out"
            out_dir.mkdir()
            summary_file = out_dir / "run.summary.json"
            def _fake_cli_p2(**_kw: Any) -> dict[str, Any]:
                return {"repo": "acme/demo", "pr_number": 9, "head_sha": head_sha, "head_sha_end": head_sha, "returncode": 0, "diagnostics": {"diff_truncated": False}, "output_paths": {"summary": str(summary_file)}, "verdict": {"verdict": "blocked", "blocker_count": 1, "summary": "p2", "findings": [{"severity": "P2", "file": "docs/guide.md", "line": 1, "title": "nit"}], "parse_failed": False}}
            buf = io.StringIO()
            cache_dir = str(Path(tmp) / "cache")
            with mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request", return_value=meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=base_sha), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", side_effect=_fake_cli_p2), mock.patch.object(antigravity_cli_audit_pr, "_post_audit_comment", return_value=({"html_url": "https://example.test/c/1"}, "body")), mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok-123", "XDG_CACHE_HOME": cache_dir, "CODE_MOWER_VERDICT_ARTIFACT_DIR": cache_dir, "CODE_MOWER_VERDICT_QUARANTINE_DIR": cache_dir}, clear=False), contextlib.redirect_stdout(buf):
                rc = antigravity_cli_audit_pr.main(["--repo", "acme/demo", "--pr", "9", "--repo-path", str(repo), "--publication", "direct", "--output-dir", str(out_dir), "--json"])
            self.assertEqual(rc, 0)
            cli_out, saved = json.loads(buf.getvalue()), json.loads(summary_file.read_text(encoding="utf-8"))
            self.assertEqual((cli_out["verdict"]["verdict"], cli_out["verdict"]["blocker_count"]), ("pass", 0))
            self.assertEqual((saved["verdict"]["verdict"], saved["verdict"]["blocker_count"]), ("pass", 0))


if __name__ == "__main__":
    unittest.main()
