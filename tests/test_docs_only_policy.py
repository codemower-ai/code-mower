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

from code_mower import antigravity_cli_audit_pr, codex_audit_pr, config as cm_config, decisions as cm_decisions, policy_profiles, policy_spec, preflight, worker
from code_mower.github_app import policy_parity

_POLICY_DOCS_P0_P1 = "version: 2\npreset: team\nblocking:\n  severities: [P0, P1, P2]\n  docs_only_severities: [P0, P1]\nlanes: [codex, claude]\ngate_publisher: cloud_app\nprotected_paths: [\"docs/security/\"]\n"


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Test Bot", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test Bot", "GIT_COMMITTER_EMAIL": "test@example.com"})
    return subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


def _init_repo(tmp: str, *, policy_text: str | None = None) -> tuple[Path, str]:
    repo = Path(tmp) / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text("initial\n", encoding="utf-8")
    if policy_text is not None:
        (repo / ".code-mower").mkdir()
        (repo / ".code-mower" / "policy.yml").write_text(policy_text, encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


class DocsOnlyPolicySpecTests(unittest.TestCase):
    def test_defaults_valid_round_trip_and_projection(self) -> None:
        spec = policy_spec.parse_policy_spec({"version": 2, "preset": "team"})
        self.assertIsNone(spec.docs_only_severities)
        self.assertNotIn("docs_only_severities", spec.to_dict()["blocking"])
        self.assertNotIn("docs_only_severities", policy_spec.export_cloud_gate_projection(spec))
        for pub in ("cloud_app", "github_actions"):
            sp = policy_spec.parse_policy_spec({"version": 2, "preset": "team", "gate_publisher": pub, "blocking": {"severities": ["P0", "P1", "P2"], "docs_only_severities": ["P1", "P0"]}})
            self.assertEqual((sp.docs_only_severities, policy_spec.export_cloud_gate_projection(sp)["docs_only_severities"]), (("P0", "P1"), ["P0", "P1"]))
            rendered = policy_spec.render_policy_yml(preset="team", gate_publisher=pub, docs_only_severities=["P0", "P1"])
            self.assertEqual(policy_spec.load_policy_spec_text(rendered).docs_only_severities, ("P0", "P1"))
            proj = policy_parity.export_repo_policy_projection(rendered)
            self.assertEqual((proj["docs_only_severities"], policy_parity.parse_repo_policy_projection(proj).docs_only_severities), (["P0", "P1"], ("P0", "P1")))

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
                self.assertEqual(policy_profiles.main_policy(["show", "--config", str(cfg), "--cloud-projection"]), 0)
            self.assertEqual(json.loads(buf.getvalue())["docs_only_severities"], ["P0", "P1"])
            view = policy_profiles.build_control_knobs_view(policy_spec.compile_policy_spec_to_config(policy_spec.load_policy_spec(cfg)))
            self.assertEqual(view["severities"]["docs_only_blocking"], ["P0", "P1"])
            self.assertIn("docs_only=P0, P1", policy_profiles.render_control_knobs_text(view))


class GitDiffDocsOnlyClassifierTests(unittest.TestCase):
    def test_pure_docs_100644_passes_and_invalid_modes_or_paths_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=_POLICY_DOCS_P0_P1)
            for rel, body in (("README.md", "# Up\n"), ("LICENSE", "MIT\n"), ("NOTICE", "N\n"), ("docs/guide.md", "up\n"), ("docs/docs-manifest.yml", "pages: []\n")):
                (repo / rel).write_text(body, encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "docs update")
            head_sha = _git(repo, "rev-parse", "HEAD")
            self.assertTrue(cm_config.is_git_diff_docs_only(repo, base_sha, head_sha, protected_paths=("docs/security/",)))
            self.assertEqual(cm_config.resolve_docs_only_blocker_severities(repo, base_sha, head_sha, lambda rp, a: _git(rp, *a), effective_blockers=frozenset({"P0", "P1", "P2"})), (frozenset({"P0", "P1"}), True))
            # Empty diff, executable (100755), chmod, symlink (120000), delete (D), protected, mixed code, and path rule all fail closed
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, base_sha))
            for setup in (
                lambda: ((repo / "docs" / "run.md").write_text("#!/bin/sh\n", encoding="utf-8"), (repo / "docs" / "run.md").chmod(0o755)),
                lambda: (repo / "docs" / "guide.md").chmod(0o755),
                lambda: os.symlink("guide.md", repo / "docs" / "link.md"),
                lambda: _git(repo, "rm", "docs/guide.md"),
                lambda: ((repo / "docs" / "security").mkdir(parents=True, exist_ok=True), (repo / "docs" / "security" / "runbook.md").write_text("s\n", encoding="utf-8")),
                lambda: ((repo / "docs" / "guide.md").write_text("e\n", encoding="utf-8"), (repo / "app.py").write_text("x=1\n", encoding="utf-8")),
            ):
                _git(repo, "reset", "--hard", base_sha)
                _git(repo, "clean", "-fd")
                setup()
                _git(repo, "add", "-A")
                _git(repo, "commit", "-m", "case")
                h = _git(repo, "rev-parse", "HEAD")
                self.assertEqual(cm_config.resolve_docs_only_blocker_severities(repo, base_sha, h, lambda rp, a: _git(rp, *a), effective_blockers=frozenset({"P0", "P1", "P2"})), (frozenset({"P0", "P1", "P2"}), False))
            self.assertFalse(cm_config.is_git_diff_docs_only(repo, base_sha, head_sha, path_profile_rules={"docs/guide.md": "regulated"}))


class DocsOnlyVerdictAndPreflightTests(unittest.TestCase):
    def test_verdict_demotion_preflight_worker_and_antigravity_cli(self) -> None:
        narrowed = frozenset({"P0", "P1"})
        self.assertEqual(cm_config.apply_blocker_severities_to_verdict(codex_audit_pr.CodexVerdict(verdict="BLOCKED", p2_count=1, prose="p2"), narrowed, policy_profile=None).verdict, "PASS")
        self.assertEqual(cm_config.apply_blocker_severities_to_verdict(codex_audit_pr.CodexVerdict(verdict="BLOCKED", p1_count=1, p2_count=1, prose="p1"), narrowed, policy_profile=None).verdict, "BLOCKED")
        blk_p1_p2 = {"schema": codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "verdict": "blocked", "summary": "p1+p2", "findings": [{"severity": "P1", "title": "Broken", "file": "docs/guide.md", "line": 1, "detail": "d"}, {"severity": "P2", "title": "Nit", "file": "docs/guide.md", "line": 2, "detail": "d"}]}
        self.assertEqual([f.severity for f in cm_decisions.extract_audit_findings(codex_audit_pr.format_comment(codex_audit_pr.parse_structured_codex_verdict(blk_p1_p2, blocker_severities=narrowed), "a" * 40), lane="codex")], ["P1", "P2"])
        self.assertEqual([f.severity for f in cm_decisions.extract_audit_findings(codex_audit_pr.format_comment(codex_audit_pr.parse_structured_codex_verdict(blk_p1_p2, blocker_severities=narrowed, omit_advisory_p2_marker=True), "a" * 40), lane="codex")], ["P1"])
        missing_id_prose = codex_audit_pr._render_structured_prose("s", [{"severity": "P1", "title": "A", "file": "docs/guide.md", "line": 1, "detail": "d"}], 2, marker_source=[{"severity": "P1", "title": "A", "file": "docs/guide.md", "line": 1, "detail": "d"}, {"severity": "P1", "title": "B", "file": "", "line": 0, "detail": "d"}])
        self.assertEqual(cm_decisions.extract_audit_findings(missing_id_prose, lane="codex"), ())
        mk = lambda sev: {"returncode": 0, "head_sha": "a" * 40, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "blocked", "summary": sev, "findings": [{"severity": sev, "file": "README.md", "line": 1, "title": "note"}]}}  # noqa: E731
        self.assertEqual((antigravity_cli_audit_pr.format_antigravity_audit_comment(mk("P2"), blocker_severities=narrowed)[0], antigravity_cli_audit_pr.format_antigravity_audit_comment(mk("P1"), blocker_severities=narrowed)[0]), ("PASS", "BLOCKED"))
        _runner = lambda sev: (lambda _req: {"verdict": "blocked", "summary": "f", "findings": [{"severity": sev, "file": "docs/guide.md", "line": 1, "title": "note"}]})  # noqa: E731

        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=_POLICY_DOCS_P0_P1)
            (repo / "docs" / "guide.md").write_text("updated docs\n", encoding="utf-8")
            _git(repo, "add", "docs/guide.md")
            _git(repo, "commit", "-m", "docs edit\n\nCODE_MOWER_BUILDER:antigravity")
            head_sha = _git(repo, "rev-parse", "HEAD")

            for kw, sev, exp in (({}, "P2", ("P1", "pass")), ({}, "P1", ("P1", "blocked")), ({"fail_on": "p2"}, "P2", ("P2", "blocked"))):
                rep = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="codex", runner=_runner(sev), **kw)
                self.assertEqual((rep["fail_on"], rep["verdict"]), exp)

            meta = {"base": {"ref": "main", "sha": base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": head_sha}}
            captured: list[Any] = []
            def _fake_codex(cfg: Any, r: str, n: int) -> Any:
                captured.append(cfg)
                return type("_R", (), {"repo": r, "pr_number": n, "head_sha_start": head_sha, "head_sha_end": head_sha, "verdict": "PASS", "parsed": None})()
            out_dir, cache_dir = Path(tmp) / "agy-out", str(Path(tmp) / "cache")
            out_dir.mkdir()
            summary_file = out_dir / "run.summary.json"
            _mk_agy = lambda finds: (lambda **_kw: {"repo": "acme/demo", "pr_number": 9, "head_sha": head_sha, "head_sha_end": head_sha, "returncode": 0, "diagnostics": {"diff_truncated": False}, "output_paths": {"summary": str(summary_file)}, "verdict": {"verdict": "blocked", "blocker_count": len(finds), "summary": "s", "findings": finds, "parse_failed": False}})  # noqa: E731
            p2_f = [{"severity": "P2", "file": "docs/guide.md", "line": 1, "title": "nit"}]
            p1_p2_f = [{"severity": "P1", "file": "docs/guide.md", "line": 1, "title": "broken"}, *p2_f]
            out_codex, out_agy, out_agy_blk = Path(tmp) / "c.json", Path(tmp) / "a.json", Path(tmp) / "b.json"
            with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=base_sha), mock.patch.object(codex_audit_pr, "audit_pr", side_effect=_fake_codex), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", side_effect=_mk_agy(p2_f)):
                self.assertEqual(worker._exec_lane_job_with_token("codex", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=9, head_sha=head_sha, repo_path=repo, verdict_out=out_codex), 0)
                self.assertEqual(worker._exec_lane_job_with_token("antigravity", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=9, head_sha=head_sha, repo_path=repo, verdict_out=out_agy), 0)
            with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=base_sha), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", side_effect=_mk_agy(p1_p2_f)):
                self.assertEqual(worker._exec_lane_job_with_token("antigravity", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=9, head_sha=head_sha, repo_path=repo, verdict_out=out_agy_blk), 0)
            blk_art = json.loads(out_agy_blk.read_text(encoding="utf-8"))
            self.assertTrue(captured[0].allow_docs_only_narrowing)
            self.assertEqual((json.loads(out_agy.read_text(encoding="utf-8"))["verdict"], blk_art["verdict"], [f["severity"] for f in blk_art["findings"]]), ("PASS", "BLOCKED", ["P1"]))

            for pub_args in (["--publication", "direct"], ["--dry-run"]):
                buf = io.StringIO()
                with mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request", return_value=meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=base_sha), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", side_effect=_mk_agy(p2_f)), mock.patch.object(antigravity_cli_audit_pr, "_post_audit_comment", return_value=({"html_url": "https://example.test/c/1"}, "body")), mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok-123", "XDG_CACHE_HOME": cache_dir, "CODE_MOWER_VERDICT_ARTIFACT_DIR": cache_dir, "CODE_MOWER_VERDICT_QUARANTINE_DIR": cache_dir}, clear=False), contextlib.redirect_stdout(buf):
                    self.assertEqual(antigravity_cli_audit_pr.main(["--repo", "acme/demo", "--pr", "9", "--repo-path", str(repo), *pub_args, "--output-dir", str(out_dir), "--json"]), 0)
                cli_out, saved = json.loads(buf.getvalue()), json.loads(summary_file.read_text(encoding="utf-8"))
                self.assertEqual((cli_out["verdict"]["verdict"], cli_out["verdict"]["blocker_count"], saved["verdict"]["verdict"], saved["verdict"]["blocker_count"]), ("pass", 0, "pass", 0))

            (repo / "main.py").write_text("print(1)\n", encoding="utf-8")
            _git(repo, "add", "main.py")
            _git(repo, "commit", "-m", "add code\n\nCODE_MOWER_BUILDER:antigravity")
            rep_code = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="codex", runner=_runner("P2"))
            self.assertEqual((rep_code["fail_on"], rep_code["verdict"]), ("P2", "blocked"))


if __name__ == "__main__":
    unittest.main()
