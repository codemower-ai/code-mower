"""Offline unit tests for `code-mower smoke` (`red -> fixed -> green` verification)."""
from __future__ import annotations

import io, json, subprocess, unittest  # noqa: E401
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from code_mower import cli, smoke

def _cp(cmd: list[str], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

def _mock_live_runner(*, red_states: list[str], green_states: list[str] | None = None, fail_on: str | None = None) -> tuple[smoke.CommandRunner, list[list[str]]]:
    calls: list[list[str]] = []
    red_q, green_q, rev_count = list(red_states), list(green_states or ["success"]), 0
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
            assert "--body-file" in argv
            body_path = Path(argv[argv.index("--body-file") + 1])
            assert body_path.is_file() and ".code-mower-smoke/" in body_path.read_text(encoding="utf-8")
            return _cp(argv, stdout="https://github.com/owner/repo/pull/77\n")
        if argv[:2] == ["gh", "api"] and argv[2].endswith("/status"):
            if fail_on == "status_api":
                return _cp(argv, rc=1, stderr="api error")
            is_red = ("a" * 40) in argv[2]
            q = red_q if is_red else green_q
            st = q.pop(0) if q else ("failure" if is_red else "success")
            return _cp(argv, stdout=json.dumps({"state": st, "statuses": [{"context": smoke.GATE_CONTEXT, "state": st}]}))
        return _cp(argv)
    return runner, calls

class SmokeTests(unittest.TestCase):
    def test_local_smoke_full_red_fixed_green_cycle_and_cleanup(self) -> None:
        created: list[Path] = []
        orig_mkdtemp = smoke.tempfile.mkdtemp
        def track_mkdtemp(*args, **kwargs):
            path = orig_mkdtemp(*args, **kwargs)
            if str(kwargs.get("prefix", "")).startswith("code-mower-smoke-"):
                created.append(Path(path))
            return path
        with mock.patch.object(smoke.tempfile, "mkdtemp", side_effect=track_mkdtemp):
            report = smoke.run_local_smoke(runner_mode="deterministic", builder="antigravity", lane="codex")
        self.assertEqual((report["schema"], report["ok"], report["exit_code"]), (smoke.SMOKE_SCHEMA, True, 0))
        self.assertEqual(report["transition"], "red -> fixed -> green")
        self.assertEqual([s["step"] for s in report["steps"]], ["red", "fixed", "green"])
        self.assertEqual((report["steps"][0]["actual"], report["steps"][2]["actual"]), ("blocked", "pass"))
        self.assertGreaterEqual(report["steps"][0]["blocking_findings"], 1)
        self.assertEqual(report["steps"][0]["cited_findings"][0]["file"], smoke.SMOKE_TARGET_PATH)
        self.assertTrue(report["cleanup"]["temp_dir_removed"])
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())

    def test_local_smoke_fails_when_red_does_not_block_or_green_stays_blocked(self) -> None:
        def silent(_req):
            return {"verdict": "PASS", "findings": []}
        def noisy(_req):
            return {"verdict": "BLOCKED", "findings": [{"severity": "P1", "title": "Always blocks", "file": smoke.SMOKE_TARGET_PATH, "line": 1}]}
        r_silent = smoke.run_local_smoke(runner_mode="preflight", lane="codex", preflight_runner=silent)
        self.assertEqual((r_silent["ok"], r_silent["exit_code"], r_silent["failed_step"]), (False, 1, "red"))
        self.assertTrue(r_silent["cleanup"]["temp_dir_removed"])
        r_noisy = smoke.run_local_smoke(runner_mode="preflight", lane="codex", preflight_runner=noisy)
        self.assertEqual((r_noisy["ok"], r_noisy["exit_code"], r_noisy["failed_step"]), (False, 1, "green"))
        self.assertTrue(r_noisy["cleanup"]["temp_dir_removed"])

    def test_live_dry_run_plan_touches_nothing_and_uses_body_file(self) -> None:
        def forbidden(*args):
            raise AssertionError("dry-run must not execute commands")
        report = smoke.run_live_smoke(repo="owner/repo", base="main", dry_run=True, cmd_runner=forbidden)
        self.assertEqual((report["ok"], report["dry_run"]), (True, True))
        self.assertTrue(report["branch"].startswith("code-mower-smoke-"))
        self.assertTrue(report["target_file"].startswith(".code-mower-smoke/"))
        steps = {s["step"]: s for s in report["planned_steps"]}
        self.assertIn("--body-file", steps["open_pr"]["command"])
        self.assertEqual((steps["cleanup"]["skip"], len(steps["cleanup"]["commands"])), (False, 2))
        kept = smoke.run_live_smoke(repo="owner/repo", dry_run=True, keep_pr=True, cmd_runner=forbidden)
        self.assertEqual((kept["planned_steps"][-1]["skip"], kept["planned_steps"][-1]["commands"]), (True, []))

    def test_live_mocked_lifecycle_passes_and_cleans_up(self) -> None:
        runner, calls = _mock_live_runner(red_states=["pending", "failure"], green_states=["pending", "success"])
        report = smoke.run_live_smoke(repo="owner/repo", base="main", cmd_runner=runner, sleep_fn=lambda _: None)
        self.assertEqual((report["ok"], report["exit_code"], report["pr_number"], report["transition"]), (True, 0, 77, "red -> fixed -> green"))
        self.assertEqual((report["cleanup"]["pr_closed"], report["cleanup"]["branch_deleted"], report["cleanup"]["temp_dir_removed"]), (True, True, True))
        self.assertTrue(any(c[:4] == ["gh", "pr", "close", "77"] for c in calls))
        self.assertTrue(any(c[:4] == ["gh", "api", "-X", "DELETE"] and "/git/refs/heads/code-mower-smoke-" in c[4] for c in calls))

    def test_live_cleanup_always_runs_on_step_error_or_unexpected_gate_state(self) -> None:
        for fail_on, red_states, exp_code in (("status_api", ["failure"], 2), ("fix_push", ["failure"], 2), (None, ["success"], 1)):
            with self.subTest(fail_on=fail_on, red_states=red_states):
                runner, calls = _mock_live_runner(red_states=red_states, fail_on=fail_on)
                report = smoke.run_live_smoke(repo="owner/repo", cmd_runner=runner, sleep_fn=lambda _: None)
                self.assertEqual((report["ok"], report["exit_code"]), (False, exp_code))
                self.assertEqual((report["cleanup"]["pr_closed"], report["cleanup"]["branch_deleted"], report["cleanup"]["temp_dir_removed"]), (True, True, True))
                self.assertTrue(any(c[:4] == ["gh", "pr", "close", "77"] for c in calls))
                self.assertTrue(any(c[:4] == ["gh", "api", "-X", "DELETE"] for c in calls))
        runner_keep, calls_keep = _mock_live_runner(red_states=["failure"], green_states=["success"])
        rep_keep = smoke.run_live_smoke(repo="owner/repo", keep_pr=True, cmd_runner=runner_keep, sleep_fn=lambda _: None)
        self.assertEqual((rep_keep["ok"], rep_keep["cleanup"]["kept_pr"]), (True, True))
        self.assertFalse(any(c[:3] == ["gh", "pr", "close"] for c in calls_keep))

    def test_cli_dispatch_json_text_and_validation_errors(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["smoke", "--lane", "codex", "--json"]), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual((payload["schema"], payload["transition"]), (smoke.SMOKE_SCHEMA, "red -> fixed -> green"))
        out_live = io.StringIO()
        with redirect_stdout(out_live):
            self.assertEqual(cli.main(["smoke", "--live", "--dry-run", "--repo", "owner/repo", "--json"]), 0)
        live_payload = json.loads(out_live.getvalue())
        self.assertEqual((live_payload["mode"], live_payload["dry_run"]), ("live", True))
        self.assertIn("Code Mower smoke (live): PASS", smoke.render_smoke_text(live_payload))
        for bad_argv in (["--live", "--mode", "local", "--json"], ["--dry-run", "--json"], ["--live", "--repo", "bad/../repo", "--json"], ["--live", "--repo", "owner/repo", "--base", "-bad", "--json"]):
            err_out = io.StringIO()
            with redirect_stdout(err_out), redirect_stderr(io.StringIO()):
                self.assertEqual(smoke.main(bad_argv), 2)
            self.assertEqual(json.loads(err_out.getvalue())["schema"], smoke.SMOKE_ERROR_SCHEMA)

if __name__ == "__main__":
    unittest.main()
