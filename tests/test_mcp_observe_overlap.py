"""Unit tests for Observe MCP multi-clone overlap detection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from code_mower import mcp_observe_overlap as ov

FORBIDDEN_CLI_BINS = frozenset({"claude", "codex", "gemini", "antigravity", "devin", "grok", "curl", "wget"})


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, rel: str, content: str, msg: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", msg)


def _setup_two_clones(root: Path, *, slug: str = "acme/demo") -> tuple[Path, Path, Path, Path]:
    bare = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    clone1, clone2 = root / "clone1", root / "clone2"
    subprocess.run(["git", "clone", "-q", str(bare), str(clone1)], check=True)
    _git(clone1, "config", "user.name", "Test User")
    _git(clone1, "config", "user.email", "test@example.com")
    _commit(clone1, "src/shared.py", "v = 1\n", "init")
    _commit(clone1, "src/rename_me.py", "r = 1\n", "add rename target")
    _commit(clone1, "src/delete_me.py", "d = 1\n", "add delete target")
    _git(clone1, "push", "-q", "-u", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(bare), str(clone2)], check=True)
    _git(clone2, "config", "user.name", "Test User")
    _git(clone2, "config", "user.email", "test@example.com")
    for c in (clone1, clone2):
        _git(c, "remote", "set-url", "origin", f"https://github.com/{slug}.git")
    cfg = root / "fleet.json"
    cfg.write_text(json.dumps({"repos": [slug], "clones": {slug: [{"path": str(clone1.resolve()), "label": "c1"}, {"path": str(clone2.resolve()), "label": "c2"}]}}), encoding="utf-8")
    return clone1.resolve(), clone2.resolve(), cfg, bare


class McpObserveOverlapTests(unittest.TestCase):
    def test_check_overlap_across_clones_worktrees_remotes_and_open_prs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, c2, cfg, bare = _setup_two_clones(root)

            # Remote-only branch pushed to origin and fetched into c2.
            _git(c1, "remote", "set-url", "origin", str(bare))
            _git(c2, "remote", "set-url", "origin", str(bare))
            _git(c1, "checkout", "-q", "-b", "devin/remote-only")
            _commit(c1, "src/remote_only.py", "rem = 1\n", "remote branch edit")
            _git(c1, "push", "-q", "origin", "devin/remote-only")
            _git(c2, "fetch", "-q", "origin")
            _git(c1, "checkout", "-q", "main")
            _git(c1, "branch", "-q", "-D", "devin/remote-only")
            for c in (c1, c2):
                _git(c, "remote", "set-url", "origin", "https://github.com/acme/demo.git")

            # Clone 1: branch commit + working-tree untracked file.
            _git(c1, "checkout", "-q", "-b", "antigravity/work1")
            _commit(c1, "src/shared.py", "v = 2\n", "branch edit\n\nCODE_MOWER_BUILDER:antigravity")
            (c1 / "src/untracked.py").write_text("u = 1\n", encoding="utf-8")

            # Clone 2: unpushed commit on local main, plus staged rename/delete/unstaged/untracked + linked worktree.
            _commit(c2, "src/local_main.py", "lm = 1\n", "unpushed local main commit")
            _git(c2, "checkout", "-q", "-b", "codex/work2", "origin/main")
            (c2 / "src/shared.py").write_text("v = 3\n", encoding="utf-8")
            _git(c2, "mv", "src/rename_me.py", "src/renamed.py")
            _git(c2, "rm", "-q", "src/delete_me.py")
            (c2 / "src/untracked.py").write_text("u = 2\n", encoding="utf-8")
            wt2 = root / "c2-wt"
            _git(c2, "worktree", "add", "-q", "-b", "claude/wt", str(wt2), "origin/main")
            _commit(wt2, "src/wt_only.py", "w = 1\n", "wt commit")

            def mock_prs(_repo: str):
                return [
                    {"number": 77, "title": "PR rename", "headRefName": "devin/pr77", "isCrossRepository": False, "changedFiles": 1, "url": "https://github.com/acme/demo/pull/77", "files": [{"path": "src/pr_new.py", "previousPath": "src/pr_old.py"}]},
                    {"number": 88, "title": "Fork PR same branch", "headRefName": "antigravity/work1", "isCrossRepository": True, "changedFiles": 1, "url": "https://github.com/acme/demo/pull/88", "files": [{"path": "src/fork_hit.py"}]},
                ]

            planned = ov.check_overlap(
                workspace_root=c1, mode="planned",
                paths=["src/rename_me.py", "src/delete_me.py", "src/wt_only.py", "src/pr_old.py", "src/fork_hit.py", "src/remote_only.py", "src/local_main.py"],
                fleet_config=cfg, open_prs_fetcher=mock_prs, env={},
            )
            self.assertEqual(planned["status"], "overlap_detected")
            self.assertTrue(planned["coverage"]["complete"])
            hit_paths = {item["path"] for o in planned["overlaps"] for item in o["overlapping_paths"]}
            self.assertEqual(hit_paths, {"src/rename_me.py", "src/delete_me.py", "src/wt_only.py", "src/pr_old.py", "src/fork_hit.py", "src/remote_only.py", "src/local_main.py"})

            # working_tree, branch, auto, and explicit paths override.
            self.assertEqual(ov.check_overlap(workspace_root=c1, mode="working_tree", fleet_config=cfg, open_prs_fetcher=mock_prs, env={})["target_paths"], ["src/untracked.py"])
            self.assertEqual(ov.check_overlap(workspace_root=c1, mode="branch", fleet_config=cfg, open_prs_fetcher=mock_prs, env={})["target_paths"], ["src/shared.py"])
            self.assertEqual(set(ov.check_overlap(workspace_root=c1, mode="auto", fleet_config=cfg, open_prs_fetcher=mock_prs, env={})["target_paths"]), {"src/shared.py", "src/untracked.py"})
            clean = ov.check_overlap(workspace_root=c1, mode="auto", paths=["src/clean_new.py"], fleet_config=cfg, open_prs_fetcher=mock_prs, env={})
            self.assertEqual((clean["status"], clean["target_source"]), ("clear", "explicit_paths"))

    def test_fail_closed_incomplete_coverage_and_zero_llm_subprocesses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, _, cfg, _ = _setup_two_clones(root)

            # Empty paths list never emits unconditional all-clear.
            empty_res = ov.check_overlap(workspace_root=c1, mode="planned", paths=[], fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual((empty_res["status"], empty_res["coverage"]["complete"]), ("incomplete_coverage", False))

            # Truncated PR files list marks open_prs_checked False.
            def trunc_prs(_repo: str):
                return [{"number": 9, "title": "Huge PR", "headRefName": "x", "isCrossRepository": False, "changedFiles": 120, "files": [{"path": "src/a.py"}]}]
            trunc_res = ov.check_overlap(workspace_root=c1, mode="planned", paths=["src/no_hit.py"], fleet_config=cfg, open_prs_fetcher=trunc_prs, env={})
            self.assertEqual((trunc_res["status"], trunc_res["coverage"]["open_prs_checked"], trunc_res["coverage"]["complete"]), ("incomplete_coverage", False, False))

            # Offline GitHub query fails closed.
            def _boom(_repo: str):
                raise RuntimeError("offline")
            offline = ov.check_overlap(workspace_root=c1, mode="planned", paths=["src/no_hit.py"], fleet_config=cfg, open_prs_fetcher=_boom, env={})
            self.assertEqual((offline["status"], offline["coverage"]["complete"]), ("incomplete_coverage", False))

            # Default PR fetcher enriches PRs via REST pulls/<n>/files to preserve previous_filename on renames.
            def _fake_gh(argv, *args, **kwargs):
                if argv[:3] == ["gh", "pr", "list"]:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([{"number": 5, "title": "Rename", "headRefName": "r", "isCrossRepository": False, "changedFiles": 1}]), "")
                return subprocess.CompletedProcess(argv, 0, json.dumps([{"filename": "src/new_name.py", "previous_filename": "src/old_name.py"}]), "")
            with patch("subprocess.run", side_effect=_fake_gh):
                fetched = ov._default_open_prs_fetcher("acme/demo", env={})
            self.assertEqual(ov._pr_changed_paths(fetched[0]), (["src/new_name.py", "src/old_name.py"], True))

            # Missing registered clone fails closed and invokes zero LLM binaries.
            bad_cfg = root / "fleet-missing.json"
            bad_cfg.write_text(json.dumps({"repos": ["acme/demo"], "clones": {"acme/demo": [str(c1), str(root / "gone-clone")]}}), encoding="utf-8")
            invoked, real_popen = [], subprocess.Popen
            def _spy(argv, *args, **kwargs):
                invoked.append(Path(str(argv[0])).name)
                return real_popen(argv, *args, **kwargs)
            with patch("subprocess.Popen", side_effect=_spy):
                missing = ov.check_overlap(workspace_root=c1, mode="planned", paths=["src/no_hit.py"], fleet_config=bad_cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual((missing["status"], missing["coverage"]["registered_clones"], missing["coverage"]["scanned_clones"], missing["coverage"]["complete"]), ("incomplete_coverage", 2, 1, False))
            self.assertEqual(set(invoked), {"git"})
            self.assertTrue(set(invoked).isdisjoint(FORBIDDEN_CLI_BINS))

    def test_collect_work_in_progress_reservations_merged_branches_and_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, c2, cfg, bare = _setup_two_clones(root)

            # Create a genuinely merged feature branch (--no-ff merge into main) AND a zero-commit reservation before main advances.
            _git(c1, "remote", "set-url", "origin", str(bare))
            _git(c2, "remote", "set-url", "origin", str(bare))
            _git(c1, "branch", "claude/zero-before-advance", "origin/main")
            _git(c1, "checkout", "-q", "-b", "old/already-merged", "origin/main")
            _commit(c1, "src/merged_feat.py", "m = 1\n", "merged feature")
            _git(c1, "checkout", "-q", "main")
            _git(c1, "merge", "-q", "--no-ff", "old/already-merged", "-m", "merge old/already-merged")
            _git(c1, "push", "-q", "origin", "main")
            _git(c2, "fetch", "-q", "origin")
            _git(c2, "reset", "-q", "--hard", "origin/main")
            for c in (c1, c2):
                _git(c, "remote", "set-url", "origin", "https://github.com/acme/demo.git")

            # Active diff branch on c1.
            _git(c1, "checkout", "-q", "-b", "antigravity/active")
            _commit(c1, "src/new.py", "1\n", "active work\n\nCODE_MOWER_BUILDER:antigravity")
            # Zero-diff reservation branch (>24h via explicit trailer) on c2 without an open PR.
            _git(c2, "checkout", "-q", "-b", "codex/stale-claim")
            _git(c2, "commit", "-q", "--allow-empty", "-m", "claim: reserve task\n\nCODE_MOWER_RESERVED_AT: 2026-01-01T00:00:00Z")
            # Fresh zero-diff branch at base_sha (commits_ahead=0, behind=0, changed_files=0).
            _git(c2, "branch", "claude/fresh-claim", "origin/main")

            invoked, real_popen = [], subprocess.Popen
            def _spy(argv, *args, **kwargs):
                invoked.append(Path(str(argv[0])).name)
                return real_popen(argv, *args, **kwargs)
            now = datetime.now(timezone.utc)
            with patch("subprocess.Popen", side_effect=_spy):
                wip = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=lambda _: [], now=now, env={})
            self.assertEqual((wip["status"], wip["coverage"]["complete"]), ("complete", True))
            by_branch = {b["branch"]["text"]: b for b in wip["repos"][0]["local_branches"]}
            self.assertNotIn("main", by_branch)
            self.assertEqual((by_branch["antigravity/active"]["commits_ahead"], by_branch["antigravity/active"]["changed_files"], by_branch["antigravity/active"]["stale_reservation_warning"]), (1, 1, False))
            self.assertEqual((by_branch["codex/stale-claim"]["commits_ahead"], by_branch["codex/stale-claim"]["changed_files"], by_branch["codex/stale-claim"]["is_zero_diff_reservation"], by_branch["codex/stale-claim"]["stale_reservation_warning"]), (1, 0, True, True))
            self.assertEqual((by_branch["claude/fresh-claim"]["commits_ahead"], by_branch["claude/fresh-claim"]["changed_files"], by_branch["claude/fresh-claim"]["stale_reservation_warning"]), (0, 0, False))
            self.assertTrue(by_branch["claude/zero-before-advance"]["is_zero_diff_reservation"])
            self.assertEqual((by_branch["old/already-merged"]["commits_ahead"], by_branch["old/already-merged"]["is_zero_diff_reservation"], by_branch["old/already-merged"]["stale_reservation_warning"]), (0, False, False))

            # Advance clock 25h -> both zero-commit reservations trigger stale warning; merged branch does NOT.
            wip_future = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=lambda _: [], now=now + timedelta(hours=25), env={})
            future_by_branch = {b["branch"]["text"]: b for b in wip_future["repos"][0]["local_branches"]}
            self.assertTrue(future_by_branch["claude/fresh-claim"]["stale_reservation_warning"])
            self.assertTrue(future_by_branch["claude/zero-before-advance"]["stale_reservation_warning"])
            self.assertFalse(future_by_branch["old/already-merged"]["stale_reservation_warning"])

            # Explicit empty repos=[] must not scan the whole fleet; active uncommitted edits suppress stale warnings.
            empty_sel = ov.collect_work_in_progress(repos=[], fleet_config=cfg, open_prs_fetcher=lambda _: [], now=now, env={})
            self.assertEqual((empty_sel["repos"], empty_sel["coverage"]["complete"]), ([], False))
            (c2 / "src/wip_uncommitted.py").write_text("draft = 1\n", encoding="utf-8")
            dirty_wip = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=lambda _: [], now=now, env={})
            dirty_by_b = {b["branch"]["text"]: b for b in dirty_wip["repos"][0]["local_branches"]}
            self.assertFalse(dirty_by_b["codex/stale-claim"]["stale_reservation_warning"])

            # Offline degradation sets coverage.complete False cleanly.
            def _boom(_repo: str):
                raise RuntimeError("offline")
            offline = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=_boom, now=now, env={})
            self.assertEqual((offline["status"], offline["coverage"]["open_prs_checked"], offline["coverage"]["complete"]), ("incomplete_coverage", False, False))
            self.assertEqual(set(invoked), {"git"})
            self.assertTrue(set(invoked).isdisjoint(FORBIDDEN_CLI_BINS))


if __name__ == "__main__":
    unittest.main()
