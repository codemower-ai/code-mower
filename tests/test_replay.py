"""Unit tests for zero-setup read-only local retroactive replay (`code-mower replay`, #1212)."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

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
            self.assertIn("def greet()", commits[3].diff_text)

    def test_dry_run_plans_without_runner_calls_or_repo_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, shas = _init_repo(Path(tmp))
            before_head = _git(repo, "rev-parse", "HEAD")

            def fail_if_called(req: preflight.PreflightLaneRequest) -> dict:
                raise AssertionError(f"runner must not run during dry_run ({req.lane})")

            rep = replay.run_replay(repo, last=3, dry_run=True, runner=fail_if_called)
            self.assertEqual((rep.schema, rep.dry_run, rep.read_only, rep.commits_total), (replay.REPLAY_SCHEMA, True, True, 3))
            self.assertEqual([c["sha"] for c in rep.commits], list(reversed(shas)))
            self.assertTrue(all(c["status"] == "planned" for c in rep.commits))
            self.assertEqual((_git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain")), (before_head, ""))

    def test_live_replay_aggregates_severities_cross_vendor_oversized_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, (root_sha, util_sha, big_sha) = _init_repo(Path(tmp))
            seen_calls: list[tuple[str, str]] = []

            def fake_runner(req: preflight.PreflightLaneRequest) -> dict:
                seen_calls.append((req.head_sha, req.lane))
                if req.head_sha == util_sha and req.lane == "claude":
                    return {"verdict": "blocked", "findings": [
                        {"severity": "P0", "file": "util.py", "line": 2, "title": "Shared overflow bug"},
                        {"severity": "P1", "file": "util.py", "line": 20, "title": "Claude-only validation miss"},
                        {"severity": "P3", "file": "util.py", "line": 0, "title": "Unknown line nit"},
                    ]}
                if req.head_sha == util_sha and req.lane == "codex":
                    return {"verdict": "blocked", "findings": [
                        {"severity": "P0", "file": "./util.py", "line": 4, "title": "Same bug within 5 lines"},
                        {"severity": "P2", "file": "util.py", "line": 50, "title": "Codex-only edge case"},
                    ]}
                if req.head_sha == root_sha and req.lane == "codex":
                    raise RuntimeError("secret-token=should-not-leak")
                return {"verdict": "pass", "findings": []}

            rep = replay.run_replay(repo, last=3, max_diff_bytes=500, runner=fake_runner)
            self.assertEqual((rep.commits_total, rep.commits_skipped_oversized, rep.commits_ok, rep.commits_errored), (3, 1, 1, 1))
            by_sha = {c["sha"]: c for c in rep.commits}
            self.assertEqual((by_sha[big_sha]["status"], by_sha[big_sha]["truncated"]), ("skipped_oversized", True))
            self.assertNotIn((big_sha, "claude"), seen_calls)
            self.assertEqual((by_sha[util_sha]["status"], by_sha[root_sha]["status"]), ("ok", "error"))
            self.assertNotIn("should-not-leak", rep.to_json())
            self.assertEqual((rep.severity_counts, rep.findings_total), ({"P0": 2, "P1": 1, "P2": 1, "P3": 1}, 5))
            self.assertEqual(rep.cross_vendor, {"comparable_commits": 1, "both": 1, "claude_only": 2, "codex_only": 1})
            # Exact max-cardinality 1D matching: lines [10, 20] vs [15, 5] matches both within tolerance 5.
            self.assertEqual(
                replay._match_cross_vendor(
                    [{"file": "a.py", "line": 10, "severity": "P1", "title": "A"}, {"file": "a.py", "line": 20, "severity": "P1", "title": "B"}],
                    [{"file": "a.py", "line": 15, "severity": "P1", "title": "C"}, {"file": "a.py", "line": 5, "severity": "P1", "title": "D"}],
                ),
                (2, 0, 0),
            )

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

    def test_cli_json_text_errors_and_top_level_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = _init_repo(Path(tmp))
            rc, out, err = _run_cli(["--repo", str(repo), "--last", "2", "--dry-run", "--json"])
            self.assertEqual((rc, err), (0, ""))
            payload = json.loads(out)
            self.assertEqual((payload["schema"], payload["commits_total"], payload["dry_run"]), (replay.REPLAY_SCHEMA, 2, True))

            rc_txt, out_txt, _ = _run_cli(["--repo", str(repo), "--last", "2", "--dry-run"])
            self.assertEqual(rc_txt, 0)
            self.assertIn("DRY-RUN PLAN", out_txt)
            self.assertIn("Cross-vendor unique catches", out_txt)

            rc_err, out_err, _ = _run_cli(["--repo", str(repo), "--last", "99", "--json"])
            self.assertEqual((rc_err, json.loads(out_err)["error_code"]), (replay.EXIT_ERROR, "INVALID_LAST"))

            out_top = StringIO()
            with redirect_stdout(out_top):
                rc_top = cli.main(["replay", "--repo", str(repo), "--last", "1", "--dry-run", "--json"])
            self.assertEqual((rc_top, json.loads(out_top.getvalue())["commits_total"]), (0, 1))


if __name__ == "__main__":
    unittest.main()
