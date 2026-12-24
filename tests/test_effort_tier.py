"""Tests for effort-tiered audits (`low` / `medium` / `high`) across policy and runners."""
from __future__ import annotations

import contextlib, io, json, os, subprocess, tempfile, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from unittest import mock

from code_mower import antigravity_cli_audit_pr, claude_audit_pr, codex_audit_pr, config as cm_config, effort_tier, policy_profiles, policy_spec, preflight, worker
from code_mower.github_app import policy_parity
from tools import antigravity_shadow_helper


def _raw(old_mode: str, new_mode: str, status: str, path: str) -> bytes:
    return f":{old_mode} {new_mode} {'0' * 40} {'1' * 40} {status}\x00{path}\x00".encode("utf-8")


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Test Bot", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test Bot", "GIT_COMMITTER_EMAIL": "test@example.com"})
    return subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


def _init_repo(tmp: str, *, policy_text: str | None = None) -> tuple[Path, str]:
    repo = Path(tmp) / "repo"
    (repo / "docs").mkdir(parents=True); (repo / "src").mkdir(parents=True)  # noqa: E702
    (repo / "docs" / "guide.md").write_text("initial\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    if policy_text is not None:
        (repo / ".code-mower").mkdir()
        (repo / ".code-mower" / "policy.yml").write_text(policy_text, encoding="utf-8")
    _git(repo, "init", "-b", "main"); _git(repo, "add", "-A"); _git(repo, "commit", "-m", "initial")  # noqa: E702
    return repo, _git(repo, "rev-parse", "HEAD")


class EffortTierTests(unittest.TestCase):
    def test_parse_and_classify_diff_effort_tier(self) -> None:
        self.assertIsNone(effort_tier.parse_audit_effort(None))
        for raw, exp in (("auto", "auto"), ("LOW", "low"), (" Medium ", "medium"), ("high", "high")):
            self.assertEqual(effort_tier.parse_audit_effort(raw), exp)
        for bad in (True, False, 1, ["low"], {}, "", "   ", "xhigh", "max"):
            with self.assertRaises(ValueError):
                effort_tier.parse_audit_effort(bad)

        for raw in (_raw("100644", "100644", "M", "docs/guide.md"), _raw("000000", "100644", "A", "tests/test_new.py"), _raw("100644", "100644", "M", "web/app.spec.tsx"), _raw("100644", "100644", "M", "README.md") + _raw("000000", "100644", "A", "pkg/mod_test.py")):
            self.assertEqual(effort_tier.classify_diff_effort_tier(raw), "low")
        for raw in (_raw("100644", "100644", "M", "src/app.py"), _raw("000000", "100644", "A", "tests/.hidden/test_x.py"), _raw("100644", "000000", "D", "tests/test_old.py")):
            self.assertEqual(effort_tier.classify_diff_effort_tier(raw), "medium")
        for path in ("auth/login.py", "src/security/policy.py", "db/migrations/001.sql", ".github/workflows/ci.yml", ".code-mower/policy.yml", "code-mower.yml", "CODEOWNERS", "src/code_mower/github_app/reconciler.py", "src/code_mower/config.py", "tests/auth/test_login.py"):
            self.assertEqual(effort_tier.classify_diff_effort_tier(_raw("100644", "100644", "M", path)), "high")
        self.assertEqual(effort_tier.classify_diff_effort_tier(_raw("100644", "100644", "M", "billing/pay.py"), protected_paths=("billing/",)), "high")
        self.assertEqual(effort_tier.classify_diff_effort_tier(_raw("100644", "100644", "M", "docs/guide.md"), path_profile_rules={"docs/guide.md": "regulated"}), "high")
        self.assertEqual(effort_tier.classify_diff_effort_tier(_raw("100644", "100644", "M", "docs/guide.md"), path_profile_rules=["docs/guide.md"]), "high")
        for bad_raw in (b"", b"bad", b":100644 100644\x00x\x00", _raw("100644", "000000", "D", "src/app.py"), _raw("100644", "100755", "M", "src/app.py"), _raw("000000", "120000", "A", "docs/link.md"), _raw("160000", "160000", "M", "submod"), b"\xff\x00\xff\x00"):
            self.assertEqual(effort_tier.classify_diff_effort_tier(bad_raw), "high")

    def test_resolve_effort_for_git_diff_on_real_repo(self) -> None:
        policy_yml = "version: 2\npreset: team\neffort: auto\nlanes: [codex, claude]\ngate_publisher: cloud_app\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=policy_yml)
            (repo / "docs" / "guide.md").write_text("updated\n", encoding="utf-8")
            _git(repo, "add", "docs/guide.md"); _git(repo, "commit", "-m", "docs")  # noqa: E702
            docs_sha = _git(repo, "rev-parse", "HEAD")
            self.assertIsNone(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort=None))
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort="medium"), "medium")
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort="auto"), "low")
            self.assertEqual(effort_tier.resolve_trusted_effort_for_git_diff(repo, base_sha, docs_sha, lambda rp, a: _git(rp, *a)), "low")
            self.assertEqual(effort_tier.resolve_trusted_effort_for_git_diff(repo, base_sha, docs_sha, mock.Mock(side_effect=OSError("git fail"))), "high")
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, "nonexistent", docs_sha, None, configured_effort="auto"), "high")
            (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", "src/app.py"); _git(repo, "commit", "-m", "src")  # noqa: E702
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, _git(repo, "rev-parse", "HEAD"), None, configured_effort="auto"), "medium")
            (repo / "auth").mkdir(); (repo / "auth" / "token.py").write_text("tok = 1\n", encoding="utf-8")  # noqa: E702
            _git(repo, "add", "auth/token.py"); _git(repo, "commit", "-m", "auth")  # noqa: E702
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, _git(repo, "rev-parse", "HEAD"), None, configured_effort="auto"), "high")

    def test_policy_spec_config_parity_round_trip(self) -> None:
        default_spec = policy_spec.parse_policy_spec({"version": 2, "preset": "team"})
        self.assertIsNone(default_spec.effort)
        self.assertNotIn("effort", default_spec.to_dict())
        self.assertNotIn("effort", policy_spec.export_cloud_gate_projection(default_spec))
        self.assertNotIn("effort", policy_spec.compile_policy_spec_to_config(default_spec)["audit"])
        for val in effort_tier.EFFORT_POLICY_VALUES:
            rendered = policy_spec.render_policy_yml("team", effort=val)
            spec = policy_spec.load_policy_spec_text(rendered)
            compiled, proj = policy_spec.compile_policy_spec_to_config(spec), policy_spec.export_cloud_gate_projection(spec)
            self.assertEqual((spec.effort, spec.to_dict()["effort"], cm_config.configured_audit_effort(compiled), proj["effort"], policy_parity.parse_repo_policy_projection(proj).effort, policy_parity.export_repo_policy_projection(rendered)["effort"]), (val,) * 6)
            self.assertEqual(cm_config.validate_config(compiled), [])
            compiled_rules = {**compiled, "audit": {**compiled["audit"], "policy_profile": "solo", "blocker_severities": ["P0", "P1"], "path_profile_rules": {"docs/guide.md": "regulated"}}}
            self.assertEqual((cm_config.validate_config(compiled_rules), "P2" in cm_config.effective_blocker_severities_from_config(compiled_rules)), ([], True))
            compiled_bad_rules = {**compiled, "audit": {**compiled["audit"], "path_profile_rules": {"docs/guide.md": "invalid"}}}
            self.assertTrue(any(i.path == "audit.path_profile_rules" for i in cm_config.validate_config(compiled_bad_rules)))
            antigravity_shadow_helper._validate_stdlib_v2({"version": 2, "preset": "team", "effort": val}, Path(".code-mower/policy.yml"))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ".code-mower" / "policy.yml"
            p.parent.mkdir(parents=True)
            p.write_text(policy_spec.render_policy_yml("team", effort="auto"), encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(policy_profiles.main_policy(["show", "--config", str(p), "--cloud-projection"]), 0)
            self.assertEqual(json.loads(buf.getvalue())["effort"], "auto")
        for bad in ("extreme", True, 5):
            with self.assertRaises(policy_spec.PolicySpecError):
                policy_spec.parse_policy_spec({"version": 2, "preset": "team", "effort": bad})
            self.assertEqual(policy_parity.parse_repo_policy_projection({"effort": bad}).policy_error, "repo_policy_invalid")
            compiled_bad = policy_spec.compile_policy_spec_to_config(default_spec)
            compiled_bad["audit"]["effort"] = bad
            self.assertTrue(any(i.path == "audit.effort" for i in cm_config.validate_config(compiled_bad)))
            with self.assertRaises(antigravity_shadow_helper.yaml_subset.ConfigError):
                antigravity_shadow_helper._validate_stdlib_v2({"version": 2, "preset": "team", "effort": bad}, Path(".code-mower/policy.yml"))

    def test_runner_argv_preflight_and_worker_overrides(self) -> None:
        base_cfg = codex_audit_pr.AuditConfig(github_token="tok", repo_paths={"a/b": Path(".")})
        self.assertNotIn("model_reasoning_effort=low", codex_audit_pr._codex_exec_command(base_cfg, "-"))
        low_cmd = codex_audit_pr._codex_exec_command(codex_audit_pr.AuditConfig(github_token="tok", repo_paths={"a/b": Path(".")}, effort="low"), "-")
        self.assertEqual(low_cmd[low_cmd.index("model_reasoning_effort=low") - 1], "-c")
        with self.assertRaises(ValueError):
            codex_audit_pr._codex_exec_command(codex_audit_pr.AuditConfig(github_token="tok", repo_paths={"a/b": Path(".")}, effort="auto"), "-")

        captured_claude: list[list[str]] = []
        with mock.patch("shutil.which", return_value="/usr/bin/claude"), mock.patch.object(claude_audit_pr, "_run_claude_audit_once", side_effect=lambda cfg, cmd, prompt, **kw: (captured_claude.append(list(cmd)), (claude_audit_pr.ClaudeVerdict("PASS", "ok"), "{}", "", 0, None))[1]):
            claude_audit_pr.run_claude_audit(claude_audit_pr.ClaudeAuditConfig(github_token="tok", repo_paths={"a/b": Path(".")}, effort="low"), "prompt")
        self.assertEqual(captured_claude[0][captured_claude[0].index("--effort") + 1], "low")
        self.assertEqual((claude_audit_pr.ClaudeAuditConfig("tok", {}).effort_explicit, claude_audit_pr.ClaudeAuditConfig("tok", {}, effort="high").effort_explicit), (False, True))
        self.assertFalse(claude_audit_pr.replace(claude_audit_pr.ClaudeAuditConfig("tok", {}), max_budget_usd="2.00").effort_explicit)
        agy_argv = antigravity_cli_audit_pr.build_antigravity_audit_argv(workspace_dir=Path("."), prompt_instruction="audit", effort="low", env={})
        self.assertEqual(agy_argv[agy_argv.index("--effort") + 1], "low")

        policy_yml = "version: 2\npreset: team\neffort: auto\nlanes: [codex, claude]\ngate_publisher: cloud_app\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=policy_yml)
            (repo / "docs" / "guide.md").write_text("docs edit\n", encoding="utf-8")
            _git(repo, "add", "docs/guide.md")
            _git(repo, "commit", "-m", "docs edit\n\nCODE_MOWER_BUILDER:antigravity")
            head_sha = _git(repo, "rev-parse", "HEAD")

            seen_req: list[preflight.PreflightLaneRequest] = []
            rep = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="codex", runner=lambda req: (seen_req.append(req), {"verdict": "pass", "summary": "clean", "findings": []})[1])
            self.assertEqual((rep["effort"], rep["lanes"][0]["effort"], seen_req[0].effort), ("low", "low", "low"))
            rep_ov = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="claude", env={"CLAUDE_AUDIT_EFFORT": "high"}, runner=lambda _r: {"verdict": "pass", "summary": "clean", "findings": []})
            self.assertEqual((rep_ov["effort"], rep_ov["lanes"][0]["effort"]), ("high", "high"))
            rep_mix = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="codex,claude", env={"CLAUDE_AUDIT_EFFORT": "high"}, runner=lambda _r: {"verdict": "pass", "summary": "clean", "findings": []})
            self.assertNotIn("effort", rep_mix)
            self.assertEqual(rep_mix["lane_efforts"], {"codex": "low", "claude": "high"})
            rep_omit = preflight.run_preflight(repo_root=repo, base_ref=base_sha, builder="antigravity", lane="claude", env={"CLAUDE_AUDIT_EFFORT": ""}, runner=lambda _r: {"verdict": "pass", "summary": "clean", "findings": []})
            self.assertNotIn("effort", rep_omit)
            self.assertNotIn("effort", rep_omit["lanes"][0])
            v1_repo, _ = _init_repo(str(Path(tmp) / "v1"))
            (v1_repo / "code-mower.yml").write_text("version: 1\naudit:\n  effort: auto\n  protected_paths: [\"docs/\"]\n", encoding="utf-8")
            _git(v1_repo, "add", "code-mower.yml"); _git(v1_repo, "commit", "-m", "v1 cfg")  # noqa: E702
            v1_base = _git(v1_repo, "rev-parse", "HEAD")
            (v1_repo / "docs" / "guide.md").write_text("protected doc\n", encoding="utf-8")
            _git(v1_repo, "add", "docs/guide.md"); _git(v1_repo, "commit", "-m", "doc edit\n\nCODE_MOWER_BUILDER:antigravity")  # noqa: E702
            v1_rep = preflight.run_preflight(repo_root=v1_repo, base_ref=v1_base, builder="antigravity", lane="codex", runner=lambda _r: {"verdict": "pass", "summary": "clean", "findings": []})
            self.assertEqual(v1_rep["effort"], "high")

            cmds: list[list[str]] = []
            def _fake_exec(lane: str, cmd: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
                cmds.append(list(cmd))
                if lane == "codex":
                    Path(cmd[cmd.index("--output-last-message") + 1]).write_text(json.dumps({"verdict": "pass", "summary": "ok", "findings": []}), encoding="utf-8")
                    return subprocess.CompletedProcess(list(cmd), 0, "", "")
                return subprocess.CompletedProcess(list(cmd), 0, json.dumps({"structured_output": {"verdict": "pass", "summary": "ok", "findings": []}}), "")

            mk_req = lambda lane, eff: preflight.PreflightLaneRequest(lane, base_sha, base_sha, head_sha, "diff", {"files": 1, "insertions": 1, "deletions": 0, "diff_bytes": 4}, "prompt", repo, 60, effort=eff)  # noqa: E731
            with mock.patch.object(preflight, "_resolve_cli", return_value="/usr/bin/fake"), mock.patch.object(preflight, "_exec_lane_subprocess", side_effect=_fake_exec):
                preflight.default_lane_runner(mk_req("codex", "low"))
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("CLAUDE_AUDIT_EFFORT", None)
                    preflight.default_lane_runner(mk_req("claude", "low"))
                    preflight.default_lane_runner(mk_req("claude", None))
                with mock.patch.dict(os.environ, {"CLAUDE_AUDIT_EFFORT": "high"}, clear=False):
                    preflight.default_lane_runner(mk_req("claude", "low"))
                    preflight.default_lane_runner(preflight.PreflightLaneRequest("claude", base_sha, base_sha, head_sha, "diff", {"files": 1, "insertions": 1, "deletions": 0, "diff_bytes": 4}, "prompt", repo, 60, effort=None, effort_resolved=True))
            self.assertIn("model_reasoning_effort=low", cmds[0])
            self.assertEqual((cmds[1][cmds[1].index("--effort") + 1], "--effort" in cmds[2], cmds[3][cmds[3].index("--effort") + 1], "--effort" in cmds[4]), ("low", False, "high", False))

            meta = {"base": {"ref": "main", "sha": base_sha, "repo": {"default_branch": "main"}}, "head": {"sha": head_sha}}
            agy_efforts: list[str | None] = []
            _fake_agy = lambda **kw: (agy_efforts.append(kw.get("effort")), {"repo": "acme/demo", "pr_number": 7, "head_sha": head_sha, "head_sha_end": head_sha, "returncode": 0, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "pass", "summary": "ok", "findings": [], "parse_failed": False}})[1]  # noqa: E731
            with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=base_sha), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", side_effect=_fake_agy):
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop(antigravity_cli_audit_pr.ANTIGRAVITY_EFFORT_ENV_VAR, None)
                    self.assertEqual(worker._exec_lane_job_with_token("antigravity", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=7, head_sha=head_sha, repo_path=repo, verdict_out=Path(tmp) / "a1.json"), 0)
                with mock.patch.dict(os.environ, {antigravity_cli_audit_pr.ANTIGRAVITY_EFFORT_ENV_VAR: "high"}, clear=False):
                    self.assertEqual(worker._exec_lane_job_with_token("antigravity", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=7, head_sha=head_sha, repo_path=repo, verdict_out=Path(tmp) / "a2.json"), 0)
            self.assertEqual(agy_efforts, ["low", None])


if __name__ == "__main__":
    unittest.main()
