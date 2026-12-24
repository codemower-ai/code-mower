"""Tests for effort-tiered audit policy, config parity, and diff classification."""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from code_mower import antigravity_cli_audit_pr, claude_audit_pr, codex_audit_pr, config as cm_config, effort_tier, policy_profiles, policy_spec, preflight, worker
from code_mower.github_app import policy_parity
from tools import antigravity_shadow_helper


def _raw(old_mode: str, new_mode: str, status: str, path: str) -> bytes:
    o1 = "0" * 40 if status == "A" else "a" * 40
    o2 = "0" * 40 if status == "D" else "b" * 40
    return f":{old_mode} {new_mode} {o1} {o2} {status}\x00{path}\x00".encode("utf-8")


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    })
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True, env=env,
    ).stdout.strip()


def _commit(repo: Path, rel: str, text: str, msg: str = "update") -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _init_repo(tmp: str, *, policy_text: str | None = None) -> tuple[Path, str]:
    repo = Path(tmp) / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "docs" / "guide.md").write_text("initial\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    if policy_text is not None:
        (repo / ".code-mower").mkdir()
        (repo / ".code-mower" / "policy.yml").write_text(policy_text, encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


class EffortTierTests(unittest.TestCase):
    def test_parse_and_classify_diff_effort_tier(self) -> None:
        self.assertIsNone(effort_tier.parse_audit_effort(None))
        for raw, exp in (("auto", "auto"), ("LOW", "low"), (" Medium ", "medium"), ("high", "high")):
            self.assertEqual(effort_tier.parse_audit_effort(raw), exp)
        for bad in (True, False, 1, ["low"], {}, "", "   ", "xhigh", "max"):
            with self.assertRaises(ValueError):
                effort_tier.parse_audit_effort(bad)

        for raw in (
            _raw("100644", "100644", "M", "docs/guide.md"),
            _raw("000000", "100644", "A", "tests/test_new.py"),
            _raw("100644", "100644", "M", "web/app.spec.tsx"),
            _raw("000000", "100644", "A", "pkg/foo_test.go"),
            _raw("100644", "100644", "M", "README.md") + _raw("000000", "100644", "A", "pkg/mod_test.py"),
        ):
            self.assertEqual(effort_tier.classify_diff_effort_tier(raw), "low")
        for raw in (
            _raw("100644", "100644", "M", "src/app.py"),
            _raw("100644", "100644", "M", "pkg/app.spec.py"),
            _raw("100644", "100644", "M", "pkg/app.test.go"),
            _raw("000000", "100644", "A", "pkg/foo_TEST.go"),
            _raw("000000", "100644", "A", "tests/test_schema.sql"),
            _raw("000000", "100644", "A", "tests/.hidden/test_x.py"),
            _raw("100644", "000000", "D", "tests/test_old.py"),
        ):
            self.assertEqual(effort_tier.classify_diff_effort_tier(raw), "medium")
        for path in (
            "auth/login.py", "src/security/policy.py", "db/migrations/001.sql",
            ".github/workflows/ci.yml", ".code-mower/policy.yml", "code-mower.yml",
            "CODEOWNERS", "gate/check.py", "src/code_mower/github_app/reconciler.py",
            "src/code_mower/config.py", "tools/helper.py", "tests/auth/test_login.py",
        ):
            self.assertEqual(effort_tier.classify_diff_effort_tier(_raw("100644", "100644", "M", path)), "high")
        self.assertEqual(effort_tier.classify_diff_effort_tier(_raw("100644", "100644", "M", "billing/pay.py"), protected_paths=("billing/",)), "high")
        self.assertEqual(effort_tier.classify_diff_effort_tier(_raw("100644", "100644", "M", "docs/guide.md"), path_profile_rules={"docs/guide.md": "regulated"}), "high")
        self.assertEqual(effort_tier.classify_diff_effort_tier(_raw("100644", "100644", "M", "docs/guide.md"), path_profile_rules=["docs/guide.md"]), "high")
        for bad_raw in (
            b"", b"bad", b":100644 100644\x00x\x00",
            b":100644 100644 " + b"z" * 40 + b" " + b"b" * 40 + b" M\x00docs/guide.md\x00",
            b":100644 100644 " + b"0" * 40 + b" " + b"b" * 40 + b" M\x00docs/guide.md\x00",
            b":100644 100644 " + b"a" * 40 + b" " + b"b" * 64 + b" M\x00docs/guide.md\x00",
            b":100644 100644 " + b"a" * 40 + b" " + b"a" * 40 + b" M\x00docs/guide.md\x00",
            b":000000 100644 " + b"a" * 40 + b" " + b"b" * 40 + b" A\x00docs/new.md\x00",
            b":100644 000000 " + b"a" * 40 + b" " + b"b" * 40 + b" D\x00tests/test_old.py\x00",
            _raw("100644", "100644", "M", "docs/guide.md") + b":000000 100644 " + b"0" * 64 + b" " + b"c" * 64 + b" A\x00docs/a.md\x00",
            _raw("100644", "000000", "D", "src/app.py"),
            _raw("100644", "100755", "M", "src/app.py"),
            _raw("000000", "120000", "A", "docs/link.md"),
            _raw("160000", "160000", "M", "submod"),
            b"\xff\x00\xff\x00",
        ):
            self.assertEqual(effort_tier.classify_diff_effort_tier(bad_raw), "high")

    def test_resolve_effort_for_git_diff_on_real_repo(self) -> None:
        policy_yml = "version: 2\npreset: team\neffort: auto\nlanes: [codex, claude]\ngate_publisher: cloud_app\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=policy_yml)
            docs_sha = _commit(repo, "docs/guide.md", "updated\n", "docs")
            self.assertIsNone(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort=None))
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort="medium"), "medium")
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort="auto"), "low")
            _git(repo, "config", "core.abbrev", "4")
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort="auto"), "low")
            with mock.patch.object(effort_tier, "_MAX_RAW_DIFF_BYTES", 16):
                self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort="auto"), "high")

            broken_stream = mock.Mock()
            broken_stream.read.side_effect = [_raw("100644", "100644", "M", "docs/guide.md"), OSError("pipe read error")]
            fake_proc = mock.Mock(stdout=broken_stream, wait=mock.Mock(return_value=0), poll=mock.Mock(return_value=0))
            with mock.patch.object(effort_tier.subprocess, "Popen", return_value=fake_proc):
                self.assertIsNone(effort_tier._read_bounded_git_bytes(repo, ["diff"], env={}))

            _git(repo, "branch", "trusted-base", base_sha)
            seen_git_args: list[list[str]] = []
            real_default_git = effort_tier._default_git_text
            def _rec_git(rp: Path, args: list[str]) -> str:
                seen_git_args.append(list(args))
                return real_default_git(rp, args)
            with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent/hijack", "GIT_WORK_TREE": "/nonexistent/wt", "GIT_CONFIG_PARAMETERS": "'diff.external=false'"}, clear=False):
                self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, docs_sha, None, configured_effort="auto"), "low")
                with mock.patch.object(effort_tier, "_default_git_text", side_effect=_rec_git):
                    self.assertEqual(effort_tier.resolve_trusted_effort_for_git_diff(repo, "trusted-base", docs_sha, lambda rp, a: _git(rp, *a)), "low")
            self.assertTrue(len(seen_git_args) >= 2 and all(a and a[0] == "--no-replace-objects" for a in seen_git_args))
            self.assertTrue(all(base_sha in " ".join(a) and "trusted-base" not in " ".join(a) for a in seen_git_args))
            _git(repo, "tag", "trusted-base", docs_sha)
            self.assertEqual(effort_tier.resolve_trusted_effort_for_git_diff(repo, "trusted-base", docs_sha), "high")
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, "trusted-base", docs_sha, None, configured_effort="auto"), "high")
            self.assertEqual(effort_tier.resolve_trusted_effort_for_git_diff(repo, "nonexistent", docs_sha), "high")
            with mock.patch.object(effort_tier, "_default_git_text", side_effect=OSError("git fail")):
                self.assertEqual(effort_tier.resolve_trusted_effort_for_git_diff(repo, base_sha, docs_sha), "high")
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, "nonexistent", docs_sha, None, configured_effort="auto"), "high")
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, _commit(repo, "src/app.py", "x = 2\n", "src"), None, configured_effort="auto"), "medium")
            self.assertEqual(effort_tier.resolve_effort_for_git_diff(repo, base_sha, _commit(repo, "auth/token.py", "tok = 1\n", "auth"), None, configured_effort="auto"), "high")

            v1_repo, _ = _init_repo(str(Path(tmp) / "v1"))
            for sub, cfg_yml in (
                ("p", 'version: 1\naudit:\n  effort: auto\n  protected_paths: ["docs/"]\n'),
                ("r", "version: 1\naudit:\n  effort: auto\n  path_profile_rules:\n    docs/: regulated\n"),
            ):
                b = _commit(v1_repo, "code-mower.yml", cfg_yml, f"v1 {sub}")
                h = _commit(v1_repo, "docs/guide.md", f"doc {sub}\n", f"doc {sub}")
                self.assertEqual(effort_tier.resolve_trusted_effort_for_git_diff(v1_repo, b, h, lambda rp, a: _git(rp, *a)), "high")

    def test_policy_spec_config_parity_round_trip(self) -> None:
        field_names = [f.name for f in dataclasses.fields(policy_parity.RepoPolicy)]
        self.assertGreater(field_names.index("effort"), field_names.index("include_structured_findings"))
        self.assertEqual(field_names[-2:], ["steward_auto_update_branch", "steward_surface_ci_failures"])
        default_spec = policy_spec.parse_policy_spec({"version": 2, "preset": "team"})
        self.assertEqual((default_spec.effort, "effort" in default_spec.to_dict(), "effort" in policy_spec.export_cloud_gate_projection(default_spec), "effort" in policy_spec.compile_policy_spec_to_config(default_spec)["audit"]), (None, False, False, False))
        for val in effort_tier.EFFORT_POLICY_VALUES:
            rendered = policy_spec.render_policy_yml("team", effort=val)
            spec = policy_spec.load_policy_spec_text(rendered)
            compiled, proj = policy_spec.compile_policy_spec_to_config(spec), policy_spec.export_cloud_gate_projection(spec)
            self.assertEqual((spec.effort, spec.to_dict()["effort"], cm_config.configured_audit_effort(compiled), proj["effort"], policy_parity.parse_repo_policy_projection(proj).effort, policy_parity.export_repo_policy_projection(rendered)["effort"]), (val,) * 6)
            self.assertEqual(cm_config.validate_config(compiled), [])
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
            self.assertTrue(any(i.path == "audit.effort" for i in cm_config.validate_config({**policy_spec.compile_policy_spec_to_config(default_spec), "audit": {"effort": bad}})))
            with self.assertRaises(antigravity_shadow_helper.yaml_subset.ConfigError):
                antigravity_shadow_helper._validate_stdlib_v2({"version": 2, "preset": "team", "effort": bad}, Path(".code-mower/policy.yml"))

    def test_runner_argv_preflight_and_worker_overrides(self) -> None:
        self.assertEqual([f.name for f in dataclasses.fields(codex_audit_pr.AuditConfig)][-1], "effort")
        base_cfg = codex_audit_pr.AuditConfig(github_token="tok", repo_paths={"a/b": Path(".")})
        low_cmd = codex_audit_pr._codex_exec_command(codex_audit_pr.AuditConfig(github_token="tok", repo_paths={"a/b": Path(".")}, effort="low"), "-")
        self.assertEqual(("model_reasoning_effort=low" in codex_audit_pr._codex_exec_command(base_cfg, "-"), low_cmd[low_cmd.index("model_reasoning_effort=low") - 1]), (False, "-c"))
        with self.assertRaises(ValueError):
            codex_audit_pr._codex_exec_command(codex_audit_pr.AuditConfig(github_token="tok", repo_paths={"a/b": Path(".")}, effort="auto"), "-")

        captured_claude: list[list[str]] = []
        with mock.patch("shutil.which", return_value="/usr/bin/claude"), mock.patch.object(claude_audit_pr, "_run_claude_audit_once", side_effect=lambda cfg, cmd, prompt, **kw: (captured_claude.append(list(cmd)), (claude_audit_pr.ClaudeVerdict("PASS", "ok"), "{}", "", 0, None))[1]):
            claude_audit_pr.run_claude_audit(claude_audit_pr.ClaudeAuditConfig(github_token="tok", repo_paths={"a/b": Path(".")}, effort="low"), "prompt")
        base_claude = claude_audit_pr.ClaudeAuditConfig("tok", {})
        agy_argv = antigravity_cli_audit_pr.build_antigravity_audit_argv(workspace_dir=Path("."), prompt_instruction="audit", effort="low", env={})
        self.assertEqual((captured_claude[0][captured_claude[0].index("--effort") + 1], agy_argv[agy_argv.index("--effort") + 1], base_claude.effort_explicit, claude_audit_pr.ClaudeAuditConfig("tok", {}, effort="high").effort_explicit, claude_audit_pr.replace(base_claude, max_budget_usd="2.00").effort_explicit, claude_audit_pr.replace(base_claude, effort="low").effort_explicit, claude_audit_pr.replace(base_claude, effort="high").effort_explicit, claude_audit_pr.replace(base_claude, effort=None).effort_explicit), ("low", "low", False, True, False, True, True, True))

        policy_yml = "version: 2\npreset: team\neffort: auto\nlanes: [codex, claude]\ngate_publisher: cloud_app\n"
        with tempfile.TemporaryDirectory() as tmp:
            repo, base_sha = _init_repo(tmp, policy_text=policy_yml)
            head_sha = _commit(repo, "docs/guide.md", "docs edit\n", "docs edit\n\nCODE_MOWER_BUILDER:antigravity")
            seen_req: list[preflight.PreflightLaneRequest] = []
            _ok = lambda _r: {"verdict": "pass", "summary": "clean", "findings": []}  # noqa: E731
            pf = lambda lane, **kw: preflight.run_preflight(repo_root=repo, base_ref=base_sha, lane=lane, **{"builder": "antigravity", "runner": _ok, **kw})  # noqa: E731
            rep = pf("codex", runner=lambda req: (seen_req.append(req), _ok(req))[1])
            self.assertEqual((rep["effort"], rep["lanes"][0]["effort"], seen_req[0].effort), ("low", "low", "low"))
            rep_ov, rep_mix, rep_omit = pf("claude", env={"CLAUDE_AUDIT_EFFORT": "high"}), pf("codex,claude", env={"CLAUDE_AUDIT_EFFORT": "high"}), pf("claude", env={"CLAUDE_AUDIT_EFFORT": ""})
            with mock.patch.dict(os.environ, {"CLAUDE_AUDIT_EFFORT": "high", antigravity_cli_audit_pr.ANTIGRAVITY_EFFORT_ENV_VAR: "high"}, clear=False):
                rep_iso, rep_iso_agy = pf("claude", env={}), pf("antigravity", builder="codex", env={})
            self.assertEqual((rep_ov["effort"], rep_ov["lanes"][0]["effort"], "effort" in rep_mix, rep_mix["lane_efforts"], "effort" in rep_omit, "effort" in rep_omit["lanes"][0], rep_iso["effort"], rep_iso_agy["effort"]), ("high", "high", False, {"codex": "low", "claude": "high"}, False, False, "low", "low"))

            v1_repo, _ = _init_repo(str(Path(tmp) / "v1"))
            for sub, cfg_yml in (("p", 'version: 1\naudit:\n  effort: auto\n  protected_paths: ["docs/"]\n'), ("r", "version: 1\naudit:\n  effort: auto\n  path_profile_rules:\n    docs/: regulated\n")):
                b = _commit(v1_repo, "code-mower.yml", cfg_yml, f"v1 {sub}")
                _commit(v1_repo, "docs/guide.md", f"doc {sub}\n", f"doc {sub}\n\nCODE_MOWER_BUILDER:antigravity")
                self.assertEqual(preflight.run_preflight(repo_root=v1_repo, base_ref=b, builder="antigravity", lane="codex", runner=_ok)["effort"], "high")

            cmds: list[list[str]] = []
            def _fake_exec(lane: str, cmd: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
                cmds.append(list(cmd))
                if lane == "codex":
                    Path(cmd[cmd.index("--output-last-message") + 1]).write_text(json.dumps({"verdict": "pass", "summary": "ok", "findings": []}), encoding="utf-8")
                    return subprocess.CompletedProcess(list(cmd), 0, "", "")
                return subprocess.CompletedProcess(list(cmd), 0, json.dumps({"structured_output": {"verdict": "pass", "summary": "ok", "findings": []}}), "")

            mk_req = lambda lane, eff, res=False: preflight.PreflightLaneRequest(lane, base_sha, base_sha, head_sha, "diff", {"files": 1, "insertions": 1, "deletions": 0, "diff_bytes": 4}, "prompt", repo, 60, effort=eff, effort_resolved=res)  # noqa: E731
            with mock.patch.object(preflight, "_resolve_cli", return_value="/usr/bin/fake"), mock.patch.object(preflight, "_exec_lane_subprocess", side_effect=_fake_exec):
                preflight.default_lane_runner(mk_req("codex", "low"))
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("CLAUDE_AUDIT_EFFORT", None)
                    preflight.default_lane_runner(mk_req("claude", "low"))
                    preflight.default_lane_runner(mk_req("claude", None))
                with mock.patch.dict(os.environ, {"CLAUDE_AUDIT_EFFORT": "high"}, clear=False):
                    preflight.default_lane_runner(mk_req("claude", "low"))
                    preflight.default_lane_runner(mk_req("claude", None, True))
            self.assertIn("model_reasoning_effort=low", cmds[0])
            self.assertEqual((cmds[1][cmds[1].index("--effort") + 1], "--effort" in cmds[2], cmds[3][cmds[3].index("--effort") + 1], "--effort" in cmds[4]), ("low", False, "high", False))

            agy_cmds: list[tuple[list[str], dict[str, str]]] = []
            def _fake_agy_sub(cmd: Any, **kw: Any) -> Any:
                agy_cmds.append((list(cmd), dict(kw.get("env") or {})))
                out = b"--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema" if "--help" in cmd else json.dumps({"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "pass", "summary": "ok", "findings": []}}).encode()
                return preflight._BoundedSubprocessResult(0, out, b"", False, False, False)
            with mock.patch.object(preflight, "_resolve_antigravity_cli", return_value="/usr/bin/agy"), mock.patch.object(preflight, "_run_bounded_subprocess", side_effect=_fake_agy_sub), mock.patch.dict(os.environ, {"ANTIGRAVITY_CLI_USE_AMBIENT_HOME": "1", "CODE_MOWER_ANTIGRAVITY_EFFORT": "high"}, clear=False):
                preflight.run_antigravity_lane_subprocess(mk_req("antigravity", None, True), cwd=Path(tmp), tmp_path=Path(tmp))
            self.assertEqual(("--effort" in agy_cmds[-1][0], "CODE_MOWER_ANTIGRAVITY_EFFORT" in agy_cmds[-1][1]), (False, False))

            meta = {"number": 7, "title": "Docs", "user": {"login": "bot"}, "labels": [], "base": {"ref": "main", "sha": base_sha, "repo": {"full_name": "acme/demo", "default_branch": "main"}}, "head": {"sha": head_sha, "ref": "docs"}}
            agy_calls: list[tuple[str | None, str | None]] = []
            _fake_agy = lambda **kw: (agy_calls.append((kw.get("effort"), kw.get("expected_head_sha"))), {"repo": "acme/demo", "pr_number": 7, "head_sha": head_sha, "head_sha_end": head_sha, "returncode": 0, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "pass", "summary": "ok", "findings": [], "parse_failed": False}})[1]  # noqa: E731
            with mock.patch("code_mower.provider_runners.github_pr.fetch_pull_request", return_value=meta), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=base_sha), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=base_sha), mock.patch.object(antigravity_cli_audit_pr, "run_antigravity_cli_audit", side_effect=_fake_agy):
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop(antigravity_cli_audit_pr.ANTIGRAVITY_EFFORT_ENV_VAR, None)
                    self.assertEqual(worker._exec_lane_job_with_token("antigravity", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=7, head_sha=head_sha, repo_path=repo, verdict_out=Path(tmp) / "a1.json"), 0)
                    with mock.patch("code_mower.gemini_cli_audit_pr.fetch_pull_request", return_value=meta), mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok-123"}, clear=False):
                        _git(repo, "checkout", "--detach", base_sha)
                        self.assertEqual(antigravity_cli_audit_pr.main(["--repo", "acme/demo", "--pr", "7", "--repo-path", str(repo), "--base-ref", base_sha, "--effort", "   ", "--publication", "none"]), 0)
                        self.assertEqual(antigravity_cli_audit_pr.main(["--repo", "acme/demo", "--pr", "7", "--repo-path", str(repo), "--base-ref", "nonexistent", "--publication", "none"]), 0)
                        _git(repo, "checkout", "main")
                with mock.patch.dict(os.environ, {antigravity_cli_audit_pr.ANTIGRAVITY_EFFORT_ENV_VAR: "high"}, clear=False):
                    self.assertEqual(worker._exec_lane_job_with_token("antigravity", token="tok-123", gh_cfg=None, repo="acme/demo", pr_number=7, head_sha=head_sha, repo_path=repo, verdict_out=Path(tmp) / "a2.json"), 0)
            self.assertEqual(agy_calls, [("low", head_sha), ("low", head_sha), ("high", None), (None, head_sha)])

            seen_c: list[str | None] = []
            diff_ctx = claude_audit_pr.DiffContext("docs/guide.md | 1 +", "diff", ("docs/guide.md",), False, 1000, 1000, 10, 10, fetched_base_ref=base_sha)
            with mock.patch.object(claude_audit_pr, "fetch_pull_request", return_value=meta), mock.patch.object(claude_audit_pr, "fetch_branch_head_sha", return_value=base_sha), mock.patch.object(claude_audit_pr, "fetch_issue_comments", return_value=[]), mock.patch.object(claude_audit_pr, "_build_diff_context", return_value=diff_ctx), mock.patch.object(claude_audit_pr, "run_claude_audit", side_effect=lambda cfg, *a, **k: (seen_c.append(cfg.effort), (claude_audit_pr.ClaudeVerdict("PASS", "ok"), "{}", ""))[1]), mock.patch.dict(os.environ, {claude_audit_pr.CLAUDE_EFFORT_ENV_VAR: "medium"}, clear=False):
                claude_audit_pr.audit_pr(claude_audit_pr.ClaudeAuditConfig("tok", {"acme/demo": repo}, base_ref=base_sha, dry_run=True, include_plan_context=False, include_decision_context=False, include_delta_context=False), "acme/demo", 7)
            self.assertEqual(seen_c, ["medium"])
            self.assertEqual(worker.build_auditor_env("claude", home_env={}, artifact_dir=Path(tmp), worker_env={"CLAUDE_AUDIT_EFFORT": ""}, ambient_env={}).get("CLAUDE_AUDIT_EFFORT"), "")


if __name__ == "__main__":
    unittest.main()
