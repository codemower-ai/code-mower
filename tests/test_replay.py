"""Unit tests for zero-setup read-only local retroactive replay (`code-mower replay`, #1212)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from code_mower import cli, preflight, replay


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(base: Path) -> tuple[Path, list[str]]:
    repo = base / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.invalid")
    _git(repo, "config", "user.name", "Test Dev")
    shas: list[str] = []
    for fname, content, msg in (
        ("app.py", "def greet():\n    return 'hi'\n", "init: root commit"),
        ("util.py", "def add(a, b):\n    return a + b\n", "feat: café résumé helper"),
        ("big.txt", "x" * 2000 + "\n", "chore: add large fixture"),
    ):
        (repo / fname).write_text(content, encoding="utf-8")
        _git(repo, "add", fname)
        _git(repo, "commit", "-m", msg)
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return repo, shas


def _run_cli(argv: list[str], *, runner=None) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = replay.main(argv, runner=runner)
    return rc, out.getvalue(), err.getvalue()


class ReplayTests(unittest.TestCase):
    def test_collect_recent_commits_root_non_ascii_and_merge_first_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, shas = _init_repo(Path(tmp))
            _git(repo, "checkout", "-b", "side", shas[1])
            (repo / "side.py").write_text("SIDE = 1\n", encoding="utf-8")
            _git(repo, "add", "side.py")
            _git(repo, "commit", "-m", "feat: side change")
            _git(repo, "checkout", "main")
            _git(repo, "merge", "--no-ff", "side", "-m", "merge: bring side")
            merge_sha = _git(repo, "rev-parse", "HEAD")

            commits = replay.collect_recent_commits(repo, last=4, ref="HEAD")
            self.assertEqual([c.sha for c in commits], [merge_sha, shas[2], shas[1], shas[0]])
            self.assertEqual((len(commits[0].parents), commits[0].base_sha, commits[0].files), (2, shas[2], ("side.py",)))
            self.assertIn("SIDE = 1", commits[0].diff_text)
            self.assertEqual(commits[2].subject, "feat: café résumé helper")
            self.assertEqual((commits[3].parents, commits[3].base_sha, commits[3].files), ((), replay.EMPTY_TREE_SHA, ("app.py",)))

    def test_dry_run_plans_offline_without_runner_or_repo_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, shas = _init_repo(Path(tmp))
            _git(repo, "commit", "--allow-empty", "-m", "chore: empty commit")
            empty_sha = _git(repo, "rev-parse", "HEAD")
            before_head = _git(repo, "rev-parse", "HEAD")

            def fail_if_called(req: preflight.PreflightLaneRequest) -> dict:
                raise AssertionError(f"runner must not run during dry_run ({req.lane})")

            rep = replay.run_replay(repo, last=4, dry_run=True, runner=fail_if_called)
            self.assertEqual((rep.schema, rep.dry_run, rep.read_only, rep.egress, rep.commits_total), (replay.REPLAY_SCHEMA, True, True, "none", 4))
            self.assertEqual([c["sha"] for c in rep.commits], [empty_sha, *reversed(shas)])
            self.assertEqual((rep.commits[0]["status"], rep.commits[0]["lanes"]), ("skipped_empty", []))
            self.assertNotIn("planned_lanes", rep.commits[0])
            self.assertTrue(all(c["status"] == "planned" for c in rep.commits[1:]))
            self.assertEqual((_git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain")), (before_head, ""))
            self.assertIn("offline, zero code egress", replay.render_replay_text(rep))

    def test_live_replay_aggregates_full_findings_cross_vendor_oversized_empty_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, (root_sha, util_sha, big_sha) = _init_repo(Path(tmp))
            _git(repo, "commit", "--allow-empty", "-m", "chore: empty commit")
            empty_sha = _git(repo, "rev-parse", "HEAD")
            seen_calls: list[tuple[str, str]] = []

            def fake_runner(req: preflight.PreflightLaneRequest) -> dict:
                seen_calls.append((req.head_sha, req.lane))
                if req.head_sha == util_sha and req.lane == "claude":
                    # 12 findings (>10 display cap): totals & cross-vendor matching must use all 12.
                    items = [{"severity": "P2", "file": "util.py", "line": 10 * (i + 1), "title": f"Claude issue {i}"} for i in range(11)]
                    items.append({"severity": "P0", "file": "util.py", "line": 200, "title": "Shared tail issue"})
                    return {"verdict": "blocked", "findings": items}
                if req.head_sha == util_sha and req.lane == "codex":
                    return {"verdict": "blocked", "findings": [
                        {"severity": "P0", "file": "./util.py", "line": 203, "title": "Same tail issue within 5 lines"},
                        {"severity": "P1", "file": "util.py", "line": 300, "title": "Codex-only issue"},
                    ]}
                if req.head_sha == root_sha and req.lane == "codex":
                    raise RuntimeError("secret-token=should-not-leak")
                return {"verdict": "pass", "findings": []}

            rep = replay.run_replay(repo, last=4, max_diff_bytes=500, runner=fake_runner)
            self.assertEqual((rep.egress, rep.commits_total, rep.commits_skipped_oversized, rep.commits_ok, rep.commits_errored), ("selected_vendor_clis", 4, 1, 1, 1))
            by_sha = {c["sha"]: c for c in rep.commits}
            self.assertEqual((by_sha[empty_sha]["status"], by_sha[empty_sha]["lanes"]), ("skipped_empty", []))
            self.assertEqual((by_sha[big_sha]["status"], by_sha[big_sha]["truncated"]), ("skipped_oversized", True))
            self.assertNotIn((big_sha, "claude"), seen_calls)
            self.assertEqual((by_sha[util_sha]["status"], by_sha[root_sha]["status"]), ("ok", "error"))
            self.assertNotIn("should-not-leak", rep.to_json())
            claude_lane = next(ln for ln in by_sha[util_sha]["lanes"] if ln["lane"] == "claude")
            self.assertEqual((len(claude_lane["findings"]), claude_lane["findings_total"], claude_lane["findings_truncated"]), (10, 12, True))
            self.assertEqual((rep.severity_counts, rep.findings_total), ({"P0": 2, "P1": 1, "P2": 11, "P3": 0}, 14))
            self.assertEqual(rep.cross_vendor, {"comparable_commits": 1, "both": 1, "claude_only": 11, "codex_only": 1})
            txt = replay.render_replay_text(rep)
            self.assertIn("diffs sent to vendor CLIs", txt)
            self.assertNotIn("zero code egress", txt)
            self.assertIn("[claude] BLOCKED (blocking=12, findings_total=12)", txt)
            self.assertIn("2 additional finding(s) omitted from display", txt)
            # Blocked verdict with 0 findings must remain clearly distinguishable from PASS in text output.
            rep_blk = replay.run_replay(repo, last=1, ref=root_sha, lanes=("claude", "codex"), runner=lambda r: {"verdict": "blocked" if r.lane == "claude" else "pass", "findings": []})
            txt_blk = replay.render_replay_text(rep_blk)
            self.assertIn("[claude] BLOCKED (blocking=0, findings_total=0) — blocked with no structured findings", txt_blk)
            self.assertIn("[codex] PASS (blocking=0, findings_total=0)", txt_blk)
            self.assertEqual(replay._match_cross_vendor([{"file": "a.py", "line": 10, "severity": "P1", "title": "A"}, {"file": "a.py", "line": 20, "severity": "P1", "title": "B"}], [{"file": "a.py", "line": 15, "severity": "P1", "title": "C"}, {"file": "a.py", "line": 5, "severity": "P1", "title": "D"}]), (2, 0, 0))

    def test_per_commit_git_extraction_failure_is_isolated_to_that_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, (_, util_sha, _) = _init_repo(Path(tmp))
            real_git = replay._git

            def flaky_git(root: Path, args, **kw):
                if args and args[-1] == util_sha and "--name-only" in args:
                    raise replay.ReplayError("GIT_ERROR", "simulated per-commit git failure")
                return real_git(root, args, **kw)

            with mock.patch.object(replay, "_git", side_effect=flaky_git):
                rep = replay.run_replay(repo, last=3, runner=lambda _r: {"verdict": "pass", "findings": []})
            self.assertEqual((rep.commits_total, rep.commits_ok, rep.commits_errored), (3, 2, 1))
            by_sha = {c["sha"]: c for c in rep.commits}
            self.assertEqual((by_sha[util_sha]["status"], by_sha[util_sha]["error_code"]), ("error", "GIT_ERROR"))

    def test_default_replay_lane_runner_never_mutates_source_git_or_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo, _ = _init_repo(tmp_path)
            stub = tmp_path / "stub_cli.py"
            stub.write_text(
                f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "assert not os.environ.get('GITHUB_TOKEN')\n"
                f"assert pathlib.Path.cwd().resolve() != pathlib.Path({str(repo)!r}).resolve()\n"
                "payload = {'schema': 'codeMower.codexAudit.v1', 'verdict': 'pass', 'summary': 'ok', 'findings': []}\n"
                "if '--output-last-message' in args:\n"
                "    open(args[args.index('--output-last-message') + 1], 'w', encoding='utf-8').write(json.dumps(payload))\n"
                "else:\n"
                "    print(json.dumps({'structured_output': payload}))\n",
                encoding="utf-8",
            )
            stub.chmod(0o700)
            git_dir = repo / ".git"
            before_entries = sorted(p.name for p in git_dir.iterdir())
            orig_mode = stat.S_IMODE(git_dir.stat().st_mode)
            try:
                os.chmod(git_dir, 0o555)
                with mock.patch.dict(os.environ, {"CODEX_CLI_PATH": str(stub), "CLAUDE_CLI_PATH": str(stub), "GITHUB_TOKEN": "synthetic-scrub-check"}):
                    rep = replay.run_replay(repo, last=1, lanes=("claude", "codex"))
            finally:
                os.chmod(git_dir, orig_mode)
            self.assertEqual((rep.commits_ok, rep.commits_errored), (1, 0))
            self.assertFalse((git_dir / "worktrees").exists())
            self.assertEqual(sorted(p.name for p in git_dir.iterdir()), before_entries)

    def test_git_no_lazy_fetch_env_and_sha256_object_format_support(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo, _ = _init_repo(tmp_path)
            seen_cmds: list[list[str]] = []
            seen_envs: list[dict[str, str]] = []
            real_run = preflight._run_bounded_subprocess

            def spy_run(cmd, **kw):
                if cmd and cmd[0] == "git":
                    seen_cmds.append(list(cmd))
                    seen_envs.append(dict(kw.get("env") or {}))
                return real_run(cmd, **kw)

            _git(repo, "config", "log.showSignature", "true")
            with mock.patch.object(preflight, "_run_bounded_subprocess", side_effect=spy_run):
                commits_sig = replay.collect_recent_commits(repo, last=2)
            self.assertEqual(len(commits_sig), 2)
            self.assertTrue(any("log" in c and "--no-show-signature" in c for c in seen_cmds))
            self.assertTrue(all("protocol.allow=never" in c for c in seen_cmds))
            self.assertTrue(seen_envs)
            self.assertTrue(
                all(
                    e.get("GIT_NO_LAZY_FETCH") == "1"
                    and e.get("GIT_NO_REPLACE_OBJECTS") == "1"
                    and e.get("GIT_ALLOW_PROTOCOL") == ""
                    and e.get("GIT_TERMINAL_PROMPT") == "0"
                    for e in seen_envs
                )
            )

            partial_repo, _ = _init_repo(tmp_path / "partial_wrap")
            _git(partial_repo, "config", "core.repositoryformatversion", "1")
            _git(partial_repo, "config", "extensions.partialclone", "origin")
            with self.assertRaises(replay.ReplayError) as ctx:
                replay.collect_recent_commits(partial_repo, last=1)
            self.assertEqual(ctx.exception.code, "PARTIAL_CLONE")

            other_repo, _ = _init_repo(tmp_path / "other_wrap")
            (other_repo / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
            _git(other_repo, "add", "other.py")
            _git(other_repo, "commit", "-m", "feat: distinct other repo")
            repo_head, other_head = _git(repo, "rev-parse", "HEAD"), _git(other_repo, "rev-parse", "HEAD")
            self.assertNotEqual(repo_head, other_head)
            with mock.patch.dict(os.environ, {"GIT_DIR": str(other_repo / ".git"), "GIT_WORK_TREE": str(other_repo)}):
                isolated = replay.collect_recent_commits(repo, last=1)
            self.assertEqual([c.sha for c in isolated], [repo_head])

            spaced_repo = tmp_path / "repo "
            spaced_repo.mkdir()
            _git(spaced_repo, "init", "-b", "main")
            _git(spaced_repo, "config", "user.email", "dev@example.invalid")
            _git(spaced_repo, "config", "user.name", "Test Dev")
            (spaced_repo / "s.py").write_text("S = 1\n", encoding="utf-8")
            _git(spaced_repo, "add", "s.py")
            _git(spaced_repo, "commit", "-m", "spaced dir")
            self.assertEqual([c.sha for c in replay.collect_recent_commits(spaced_repo, last=1)], [_git(spaced_repo, "rev-parse", "HEAD")])

            sha256_repo = tmp_path / "repo256"
            sha256_repo.mkdir()
            init_proc = subprocess.run(["git", "init", "--object-format=sha256", "-b", "main"], cwd=sha256_repo, capture_output=True, text=True)
            if init_proc.returncode == 0:
                _git(sha256_repo, "config", "user.email", "dev@example.invalid")
                _git(sha256_repo, "config", "user.name", "Test Dev")
                (sha256_repo / "a.py").write_text("X = 1\n", encoding="utf-8")
                _git(sha256_repo, "add", "a.py")
                _git(sha256_repo, "commit", "-m", "root sha256")
                root256 = _git(sha256_repo, "rev-parse", "HEAD")
                (sha256_repo / "b.py").write_text("Y = 2\n", encoding="utf-8")
                _git(sha256_repo, "add", "b.py")
                _git(sha256_repo, "commit", "-m", "second sha256")
                head256 = _git(sha256_repo, "rev-parse", "HEAD")

                commits = replay.collect_recent_commits(sha256_repo, last=2)
                self.assertEqual([c.sha for c in commits], [head256, root256])
                self.assertEqual((len(root256), commits[1].base_sha, commits[1].files), (64, replay.EMPTY_TREE_SHA256, ("a.py",)))
                rep256 = replay.run_replay(sha256_repo, last=2, runner=lambda _r: {"verdict": "pass", "findings": []})
                self.assertEqual((rep256.commits_ok, rep256.commits_errored), (2, 0))

    def test_fail_closed_validation_and_shallow_repo_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo, _ = _init_repo(tmp_path)
            for bad_last in (0, -1, 26, True, False, "5"):
                with self.subTest(bad_last=bad_last), self.assertRaises(replay.ReplayError) as ctx:
                    replay.collect_recent_commits(repo, last=bad_last)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.code, "INVALID_LAST")
            for bad_ref in ("--exec=bad", "../x", "a..b", "a//b", "HEAD\n", "", "no-such-branch"):
                with self.subTest(bad_ref=bad_ref), self.assertRaises(replay.ReplayError) as ctx:
                    replay.collect_recent_commits(repo, ref=bad_ref)
                self.assertEqual(ctx.exception.code, "INVALID_REF")
            for bad_lanes in ((), ["unknown"], ["auto"], "claude", [""]):
                with self.subTest(bad_lanes=bad_lanes), self.assertRaises(replay.ReplayError) as ctx:
                    replay.run_replay(repo, lanes=bad_lanes, dry_run=True)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.code, "INVALID_LANES")
            non_git = tmp_path / "plain"
            non_git.mkdir()
            with self.assertRaises(replay.ReplayError) as ctx:
                replay.collect_recent_commits(non_git)
            self.assertEqual(ctx.exception.code, "GIT_ERROR")
            shallow = tmp_path / "shallow"
            _git(tmp_path, "clone", "--depth", "1", f"file://{repo}", str(shallow))
            with self.assertRaises(replay.ReplayError) as ctx:
                replay.collect_recent_commits(shallow)
            self.assertEqual(ctx.exception.code, "SHALLOW_REPO")

    def test_cli_json_text_errors_all_failed_exit_code_and_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = _init_repo(Path(tmp))
            rc, out, err = _run_cli(["--repo", str(repo), "--last", "2", "--dry-run", "--json"])
            self.assertEqual((rc, err, json.loads(out)["commits_total"]), (0, "", 2))

            rc_fail, out_fail, _ = _run_cli(["--repo", str(repo), "--last", "2", "--json"], runner=lambda _r: (_ for _ in ()).throw(RuntimeError("down")))
            fail_payload = json.loads(out_fail)
            self.assertEqual((rc_fail, fail_payload["commits_errored"], fail_payload["commits_ok"]), (replay.EXIT_FAILED, 2, 0))

            real_git = replay._git
            def fail_extract(root: Path, args, **kw):
                if "diff" in args and "--name-only" in args:
                    raise replay.ReplayError("GIT_ERROR", "simulated extraction failure")
                return real_git(root, args, **kw)
            with mock.patch.object(replay, "_git", side_effect=fail_extract):
                rc_dry_err, out_dry_err, _ = _run_cli(["--repo", str(repo), "--last", "2", "--dry-run", "--json"])
            dry_err_payload = json.loads(out_dry_err)
            self.assertEqual((rc_dry_err, dry_err_payload["commits_errored"]), (replay.EXIT_FAILED, 2))

            rc_err, out_err, _ = _run_cli(["--repo", str(repo), "--last", "99", "--json"])
            self.assertEqual((rc_err, json.loads(out_err)["error_code"]), (replay.EXIT_ERROR, "INVALID_LAST"))

            out_top = StringIO()
            with redirect_stdout(out_top):
                rc_top = cli.main(["replay", "--repo", str(repo), "--last", "1", "--dry-run", "--json"])
            self.assertEqual((rc_top, json.loads(out_top.getvalue())["commits_total"]), (0, 1))

    def test_replay_supports_antigravity_lane_with_google_model_pinning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo, _ = _init_repo(tmp_path)
            rc_dry, out_dry, _ = _run_cli(["--repo", str(repo), "--last", "1", "--lanes", "claude,codex,antigravity", "--dry-run", "--json"])
            self.assertEqual((rc_dry, json.loads(out_dry)["lanes"]), (0, ["claude", "codex", "antigravity"]))

            fake_agy = tmp_path / "agy"
            fake_agy.write_text("#!/bin/sh\necho '--print --print-timeout --sandbox --add-dir --new-project --model --settings --output-format --json-schema'\n", encoding="utf-8")
            os.chmod(fake_agy, 0o755)
            captured: dict[str, object] = {}
            real_bounded = preflight._run_bounded_subprocess

            def fake_bounded(cmd, **kwargs):
                if cmd and (cmd[0] == "git" or "--help" in cmd):
                    return real_bounded(cmd, **kwargs)
                captured.update(cmd=list(cmd), cwd=kwargs["cwd"])
                payload = {"status": "SUCCESS", "structured_output": {"schema": "codeMower.codexAudit.v1", "verdict": "blocked", "summary": "Found issue.", "findings": [{"severity": "P1", "title": "Replay finding", "file": "util.py", "line": 2, "detail": "bug"}]}}
                return preflight._BoundedSubprocessResult(0, json.dumps(payload).encode("utf-8"), b"", False, False, False)

            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CLI_COMMAND": str(fake_agy), "ANTIGRAVITY_CLI_USE_AMBIENT_HOME": "1", "CODE_MOWER_ANTIGRAVITY_MODEL": "gemini-4-neon-high"}, clear=False), mock.patch.object(preflight, "_run_bounded_subprocess", side_effect=fake_bounded):
                rep = replay.run_replay(repo, last=1, lanes=("antigravity",))
            self.assertEqual((rep.lanes, rep.commits_ok, rep.findings_total, rep.commits[0]["lanes"][0]["vendor_family"]), (("antigravity",), 1, 1, "google"))
            cmd = captured["cmd"]
            assert isinstance(cmd, list)
            self.assertIn("--sandbox", cmd)
            self.assertNotIn("--dangerously-skip-permissions", cmd)
            self.assertTrue(Path(cmd[cmd.index("--settings") + 1]).is_absolute())
            self.assertEqual((cmd[cmd.index("--output-format") + 1], cmd[cmd.index("--model") + 1]), ("json", "gemini-4-neon-high"))
            self.assertNotEqual(Path(str(captured["cwd"])).resolve(), repo.resolve())

            # Multi-lane comparison metrics include Antigravity (2-lane and 3-lane).
            def multi_runner(req: preflight.PreflightLaneRequest) -> dict:
                if req.lane == "claude":
                    return {"verdict": "blocked", "findings": [{"severity": "P1", "file": "big.txt", "line": 10, "title": "Shared with AGY"}]}
                if req.lane == "antigravity":
                    return {"verdict": "blocked", "findings": [
                        {"severity": "P1", "file": "big.txt", "line": 12, "title": "Shared with Claude"},
                        {"severity": "P2", "file": "big.txt", "line": 40, "title": "AGY unique"},
                    ]}
                return {"verdict": "blocked", "findings": [{"severity": "P1", "file": "big.txt", "line": 80, "title": "Codex unique"}]}

            rep2 = replay.run_replay(repo, last=1, lanes=("claude", "antigravity"), runner=multi_runner)
            self.assertEqual((rep2.cross_vendor["comparable_commits"], rep2.cross_vendor["both"], rep2.cross_vendor["claude_only"], rep2.cross_vendor["antigravity_only"]), (1, 1, 0, 1))
            self.assertEqual(rep2.cross_vendor["pairs"]["antigravity_vs_claude"], {"comparable_commits": 1, "both": 1, "antigravity_only": 1, "claude_only": 0})
            rep3 = replay.run_replay(repo, last=1, lanes=("claude", "codex", "antigravity"), runner=multi_runner)
            self.assertEqual((rep3.cross_vendor["comparable_commits"], rep3.cross_vendor["both"], rep3.cross_vendor["claude_only"], rep3.cross_vendor["codex_only"], rep3.cross_vendor["antigravity_only"]), (1, 1, 0, 1, 1))
            self.assertIn("antigravity_only=1", replay.render_replay_text(rep3))
            # Shared groups stay capped at one finding per lane (no transitive same-lane collapse).
            shared_n, uniq_n = replay._match_multi_vendor(
                {
                    "claude": [{"file": "a.py", "line": 10, "severity": "P1", "title": "A1"}, {"file": "a.py", "line": 20, "severity": "P1", "title": "A2"}],
                    "codex": [{"file": "a.py", "line": 15, "severity": "P1", "title": "B1"}],
                    "antigravity": [{"file": "a.py", "line": 20, "severity": "P1", "title": "C1"}],
                },
                ("claude", "codex", "antigravity"),
            )
            self.assertEqual((shared_n, uniq_n), (2, {"claude": 0, "codex": 0, "antigravity": 0}))
            # Closest within-tolerance candidates are considered before greedy grouping (10<->10 and 14<->13).
            shared_c2, uniq_c2 = replay._match_multi_vendor(
                {
                    "claude": [{"file": "a.py", "line": 10, "severity": "P1", "title": "A1"}, {"file": "a.py", "line": 14, "severity": "P1", "title": "A2"}],
                    "codex": [{"file": "a.py", "line": 13, "severity": "P1", "title": "B1"}],
                    "antigravity": [{"file": "a.py", "line": 10, "severity": "P1", "title": "C1"}],
                },
                ("claude", "codex", "antigravity"),
            )
            self.assertEqual((shared_c2, uniq_c2), (2, {"claude": 0, "codex": 0, "antigravity": 0}))
            # Partial 3-lane failure excludes commit from aggregate uniqueness while retaining successful pairs.
            def partial_runner(req: preflight.PreflightLaneRequest) -> dict:
                if req.lane == "codex":
                    raise RuntimeError("timeout")
                return multi_runner(req)
            rep_part = replay.run_replay(repo, last=1, lanes=("claude", "codex", "antigravity"), runner=partial_runner)
            self.assertEqual((rep_part.cross_vendor["comparable_commits"], rep_part.cross_vendor["claude_only"], rep_part.cross_vendor["antigravity_only"]), (0, 0, 0))
            self.assertEqual(rep_part.cross_vendor["pairs"]["antigravity_vs_claude"]["comparable_commits"], 1)
            # Two-lane aggregate uses pairwise matcher so aggregate and pairs totals always agree (10<->14, 15<->20).
            def staggered_two_lane(req: preflight.PreflightLaneRequest) -> dict:
                if req.lane == "claude":
                    return {"verdict": "blocked", "findings": [
                        {"severity": "P2", "file": "big.txt", "line": 10, "title": "C1"},
                        {"severity": "P2", "file": "big.txt", "line": 15, "title": "C2"},
                    ]}
                return {"verdict": "blocked", "findings": [
                    {"severity": "P2", "file": "big.txt", "line": 14, "title": "A1"},
                    {"severity": "P2", "file": "big.txt", "line": 20, "title": "A2"},
                ]}
            rep_pair_parity = replay.run_replay(repo, last=1, lanes=("claude", "antigravity"), runner=staggered_two_lane)
            self.assertEqual(
                (rep_pair_parity.cross_vendor["comparable_commits"], rep_pair_parity.cross_vendor["both"], rep_pair_parity.cross_vendor["claude_only"], rep_pair_parity.cross_vendor["antigravity_only"]),
                (1, 2, 0, 0),
            )
            self.assertEqual(
                rep_pair_parity.cross_vendor["pairs"]["antigravity_vs_claude"],
                {"comparable_commits": 1, "both": 2, "antigravity_only": 0, "claude_only": 0},
            )
            # Three-lane run preserves exact pairwise matching when third lane has no findings in the file or cluster.
            shared_2of3, uniq_2of3 = replay._match_multi_vendor(
                {
                    "claude": [{"file": "a.py", "line": 10, "severity": "P2", "title": "C1"}, {"file": "a.py", "line": 15, "severity": "P2", "title": "C2"}],
                    "antigravity": [{"file": "a.py", "line": 14, "severity": "P2", "title": "A1"}, {"file": "a.py", "line": 20, "severity": "P2", "title": "A2"}],
                    "codex": [],
                },
                ("claude", "codex", "antigravity"),
            )
            self.assertEqual((shared_2of3, uniq_2of3), (2, {"claude": 0, "codex": 0, "antigravity": 0}))
            shared_far, uniq_far = replay._match_multi_vendor(
                {
                    "claude": [{"file": "a.py", "line": 10, "severity": "P2", "title": "C1"}, {"file": "a.py", "line": 15, "severity": "P2", "title": "C2"}],
                    "antigravity": [{"file": "a.py", "line": 14, "severity": "P2", "title": "A1"}, {"file": "a.py", "line": 20, "severity": "P2", "title": "A2"}],
                    "codex": [{"file": "a.py", "line": 100, "severity": "P2", "title": "X1"}],
                },
                ("claude", "codex", "antigravity"),
            )
            self.assertEqual((shared_far, uniq_far), (2, {"claude": 0, "codex": 1, "antigravity": 0}))
            # Dense nearby findings across all three lanes run in O(N log N) without quadratic candidate explosion.
            dense = {
                ln: [{"file": "dense.py", "line": 10 + (i % 5), "severity": "P2", "title": f"{ln}-{i}"} for i in range(5000)]
                for ln in ("claude", "codex", "antigravity")
            }
            shared_dense, uniq_dense = replay._match_multi_vendor(dense, ("claude", "codex", "antigravity"))
            self.assertEqual((shared_dense, uniq_dense), (5000, {"claude": 0, "codex": 0, "antigravity": 0}))
            # Maximize matched findings over closest-first pairing in 3-lane clusters (10<->14 and 15<->20<->25).
            shared_max, uniq_max = replay._match_multi_vendor(
                {
                    "claude": [{"file": "a.py", "line": 10, "severity": "P2", "title": "C1"}, {"file": "a.py", "line": 15, "severity": "P2", "title": "C2"}],
                    "antigravity": [{"file": "a.py", "line": 14, "severity": "P2", "title": "A1"}, {"file": "a.py", "line": 20, "severity": "P2", "title": "A2"}],
                    "codex": [{"file": "a.py", "line": 25, "severity": "P2", "title": "X1"}],
                },
                ("claude", "codex", "antigravity"),
            )
            self.assertEqual((shared_max, uniq_max), (2, {"claude": 0, "codex": 0, "antigravity": 0}))
            # Pure-pair augmentation before triple attachment finds 3 pairs (5<->10, 6<->11, 8<->13) covering all 6 findings.
            shared_regroup, uniq_regroup = replay._match_multi_vendor(
                {
                    "claude": [{"file": "a.py", "line": 5, "severity": "P2", "title": "C1"}, {"file": "a.py", "line": 6, "severity": "P2", "title": "C2"}],
                    "codex": [{"file": "a.py", "line": 8, "severity": "P2", "title": "X1"}],
                    "antigravity": [
                        {"file": "a.py", "line": 10, "severity": "P2", "title": "A1"},
                        {"file": "a.py", "line": 11, "severity": "P2", "title": "A2"},
                        {"file": "a.py", "line": 13, "severity": "P2", "title": "A3"},
                    ],
                },
                ("claude", "codex", "antigravity"),
            )
            self.assertEqual((shared_regroup, uniq_regroup), (3, {"claude": 0, "codex": 0, "antigravity": 0}))


if __name__ == "__main__":
    unittest.main()
