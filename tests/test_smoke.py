"""Offline unit tests for `code-mower smoke` (`red -> fixed -> green` verification)."""
from __future__ import annotations

import io, json, os, subprocess, tempfile, unittest  # noqa: E401
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from code_mower import cli, smoke
def _cp(cmd: list[str], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]: return subprocess.CompletedProcess(cmd, rc, stdout, stderr)
def _mock_live_runner(*, red_states: list[tuple[str, str]], green_states: list[tuple[str, str]] | None = None, fail_on: str | None = None, paginated: bool = False) -> tuple[smoke.CommandRunner, list[list[str]]]:
    calls: list[list[str]] = []
    red_q, green_q, rev_count = list(red_states), list(green_states or [("success", "Independent exact-HEAD gate passed (codex).")]), 0
    def runner(cmd, cwd, env, timeout):
        nonlocal rev_count
        argv = list(cmd)
        calls.append(argv)
        if argv[:3] == ["gh", "repo", "clone"]:
            Path(argv[4]).mkdir(parents=True, exist_ok=True)
            return _cp(argv)
        if argv[0] == "git" and "rev-parse" in argv:
            rev_count += 1
            return _cp(argv, stdout=f"{'a' * 40 if rev_count == 1 else 'b' * 40}\n")
        if argv[0] == "git" and "push" in argv and fail_on == "fix_push" and rev_count >= 2:
            return _cp(argv, rc=1, stderr="push rejected")
        if argv[:3] == ["gh", "pr", "create"]:
            assert "--body-file" in argv and ".code-mower-smoke/" in Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8")
            return _cp(argv, rc=1, stderr="timeout") if fail_on == "pr_create" else _cp(argv, stdout="https://github.com/owner/repo/pull/77\n")
        if argv[:3] == ["gh", "pr", "list"]:
            return _cp(argv, stdout="77\n")
        if argv[:2] == ["gh", "api"] and "/status" in argv[-1]:
            if fail_on == "status_api":
                return _cp(argv, rc=1, stderr="api error")
            is_red = ("a" * 40) in argv[-1]
            q = red_q if is_red else green_q
            st, desc = q.pop(0) if q else (("failure", "Audit blocked: codex") if is_red else ("success", "Code Mower merge gate passed"))
            entry = {"context": smoke.GATE_CONTEXT, "state": st, "description": desc}
            body = [{"statuses": [{"context": "ci/lint", "state": "success"}]}, {"statuses": [entry]}] if paginated else {"state": st, "statuses": [entry]}
            return _cp(argv, stdout=json.dumps(body))
        return _cp(argv)
    return runner, calls
class SmokeTests(unittest.TestCase):
    def test_local_smoke_cycle_cleanup_and_git_env_isolation(self) -> None:
        created: list[Path] = []
        orig_mkdtemp = smoke.tempfile.mkdtemp
        def track(*args, **kwargs):
            p = orig_mkdtemp(*args, **kwargs)
            if str(kwargs.get("prefix", "")).startswith("code-mower-smoke-"):
                created.append(Path(p))
            return p
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent/outside.git"}), mock.patch.object(smoke.tempfile, "mkdtemp", side_effect=track):
            report = smoke.run_local_smoke(runner_mode="deterministic", builder="antigravity", lane="codex")
        self.assertEqual((report["schema"], report["ok"], report["exit_code"], report["transition"]), (smoke.SMOKE_SCHEMA, True, 0, "red -> fixed -> green"))
        self.assertEqual(([s["step"] for s in report["steps"]], report["steps"][0]["actual"], report["steps"][2]["actual"]), (["red", "fixed", "green"], "blocked", "pass"))
        self.assertEqual(report["steps"][0]["cited_findings"][0]["file"], smoke.SMOKE_TARGET_PATH)
        self.assertTrue(report["cleanup"]["temp_dir_removed"] and len(created) == 1 and not created[0].exists())
    def test_local_smoke_fails_on_silent_unrelated_or_noisy_reviewers(self) -> None:
        for fn, exp_step in ((lambda _r: {"verdict": "PASS", "findings": []}, "red"), (lambda _r: {"verdict": "BLOCKED", "findings": [{"severity": "P1", "title": "Unrelated line", "file": smoke.SMOKE_TARGET_PATH, "line": 1}]}, "red"), (lambda _r: {"verdict": "BLOCKED", "findings": [{"severity": "P1", "title": "Always blocks", "file": smoke.SMOKE_TARGET_PATH, "line": smoke.SMOKE_DEFECT_LINE}]}, "green")):
            rep = smoke.run_local_smoke(runner_mode="preflight", lane="codex", preflight_runner=fn)
            self.assertEqual((rep["ok"], rep["exit_code"], rep["failed_step"], rep["cleanup"]["temp_dir_removed"]), (False, 1, exp_step, True))
    def test_live_dry_run_plan_and_symlink_escape_refusal(self) -> None:
        def forbidden(*args): raise AssertionError("dry-run must not execute commands")
        report = smoke.run_live_smoke(repo="owner/repo", base="main", dry_run=True, cmd_runner=forbidden)
        self.assertEqual((report["ok"], report["dry_run"]), (True, True))
        self.assertTrue(report["branch"].startswith("code-mower-smoke-") and report["target_file"].startswith(".code-mower-smoke/"))
        steps = {s["step"]: s for s in report["planned_steps"]}
        self.assertIn("--body-file", steps["open_pr"]["command"])
        self.assertEqual((steps["cleanup"]["skip"], len(steps["cleanup"]["commands"])), (False, 2))
        kept = smoke.run_live_smoke(repo="owner/repo", dry_run=True, keep_pr=True, cmd_runner=forbidden)
        self.assertEqual((kept["planned_steps"][-1]["skip"], kept["planned_steps"][-1]["commands"]), (True, []))
        with tempfile.TemporaryDirectory() as d:
            outside, repo_dir = Path(d) / "outside", Path(d) / "repo"
            outside.mkdir(), repo_dir.mkdir()
            (repo_dir / ".code-mower-smoke").symlink_to(outside)
            with self.assertRaises(smoke.SmokeError) as ctx:
                smoke._safe_write_repo_file(repo_dir, ".code-mower-smoke/smoke_1.py", "x = 1\n")
            self.assertEqual(ctx.exception.code, "UNSAFE_PATH")
    def test_live_mocked_paginated_lifecycle_and_error_cleanup(self) -> None:
        runner, calls = _mock_live_runner(red_states=[("pending", "waiting"), ("failure", "Audit blocked: codex")], green_states=[("failure", "Audit blocked: stale"), ("success", "Code Mower merge gate passed")], paginated=True)
        report = smoke.run_live_smoke(repo="owner/repo", base="main", cmd_runner=runner, sleep_fn=lambda _: None)
        self.assertEqual((report["ok"], report["exit_code"], report["pr_number"], report["transition"]), (True, 0, 77, "red -> fixed -> green"))
        self.assertEqual((report["cleanup"]["pr_closed"], report["cleanup"]["branch_deleted"], report["cleanup"]["temp_dir_removed"]), (True, True, True))
        self.assertTrue(any(c[:4] == ["gh", "pr", "close", "77"] for c in calls) and any(c[:4] == ["gh", "api", "-X", "DELETE"] and "/git/refs/heads/code-mower-smoke-" in c[4] for c in calls))

        for fail_on, red_st, green_st, exp_code, exp_step in (("status_api", [("failure", "Audit blocked: codex")], None, 2, "red"), ("fix_push", [("failure", "Audit blocked: codex")], None, 2, "fixed"), ("pr_create", [("failure", "Audit blocked: codex")], None, 2, "red"), (None, [("failure", "CI checks failed: lint")], None, 1, "red"), (None, [("failure", "Audit blocked: codex")], [("success", "owner gate override")], 1, "green"), (None, [("success", "Code Mower merge gate passed")], None, 1, "red")):
            with self.subTest(fail_on=fail_on, red_st=red_st, green_st=green_st):
                r2, c2 = _mock_live_runner(red_states=red_st, green_states=green_st, fail_on=fail_on)
                rep = smoke.run_live_smoke(repo="owner/repo", cmd_runner=r2, sleep_fn=lambda _: None)
                self.assertEqual((rep["ok"], rep["exit_code"], rep["failed_step"]), (False, exp_code, exp_step))
                self.assertEqual((rep["cleanup"]["pr_closed"], rep["cleanup"]["branch_deleted"], rep["cleanup"]["temp_dir_removed"]), (True, True, True))
                self.assertTrue(any(c[:4] == ["gh", "pr", "close", "77"] for c in c2) and any(c[:4] == ["gh", "api", "-X", "DELETE"] for c in c2))

        rk, ck = _mock_live_runner(red_states=[("failure", "blocked audit: codex")], green_states=[("success", "Independent exact-HEAD gate passed (codex).")])
        rep_k = smoke.run_live_smoke(repo="owner/repo", keep_pr=True, cmd_runner=rk, sleep_fn=lambda _: None)
        self.assertEqual((rep_k["ok"], rep_k["cleanup"]["kept_pr"], any(c[:3] == ["gh", "pr", "close"] for c in ck)), (True, True, False))
    def test_cli_dispatch_json_text_and_structured_errors(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["smoke", "--lane", "codex", "--json"]), 0)
        self.assertEqual((json.loads(out.getvalue())["schema"], json.loads(out.getvalue())["transition"]), (smoke.SMOKE_SCHEMA, "red -> fixed -> green"))
        out_live = io.StringIO()
        with redirect_stdout(out_live):
            self.assertEqual(cli.main(["smoke", "--live", "--dry-run", "--repo", "owner/repo", "--json"]), 0)
        live_payload = json.loads(out_live.getvalue())
        self.assertIn("Code Mower smoke (live): PASS", smoke.render_smoke_text(live_payload))
        for bad in (["--live", "--mode", "local", "--json"], ["--dry-run", "--json"], ["--live", "--lane", "codex", "--json"], ["--live", "--repo", "bad/../repo", "--json"], ["--live", "--repo", "owner/repo", "--base", "-bad", "--json"]):
            err = io.StringIO()
            with redirect_stdout(err), redirect_stderr(io.StringIO()):
                self.assertEqual(smoke.main(bad), 2)
            self.assertEqual(json.loads(err.getvalue())["schema"], smoke.SMOKE_ERROR_SCHEMA)
        io_err = io.StringIO()
        with mock.patch.object(smoke.tempfile, "mkdtemp", side_effect=OSError("disk full")), redirect_stdout(io_err):
            self.assertEqual(smoke.main(["--json"]), 2)
        self.assertEqual((json.loads(io_err.getvalue())["schema"], json.loads(io_err.getvalue())["error_code"]), (smoke.SMOKE_ERROR_SCHEMA, "IO_ERROR"))
if __name__ == "__main__":
    unittest.main()
