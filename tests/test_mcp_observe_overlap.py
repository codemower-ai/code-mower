"""Unit tests for Observe MCP multi-clone overlap detection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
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
            class _FakePopen:
                def __init__(self, payload: bytes, rc: int = 0) -> None:
                    self.stdout = io.BytesIO(payload)
                    self.returncode: int | None = rc
                def wait(self, timeout: float | None = None) -> int:
                    return 0 if self.returncode is None else self.returncode
                def poll(self) -> int | None:
                    return self.returncode
                def kill(self) -> None:
                    self.returncode = -9

            def _fake_gh(argv, *args, **kwargs):
                if argv[:3] == ["gh", "pr", "list"]:
                    return _FakePopen(json.dumps([{"number": 5, "title": "Rename", "headRefName": "r", "isCrossRepository": False, "changedFiles": 1}]).encode())
                return _FakePopen(json.dumps([{"filename": "src/new_name.py", "previous_filename": "src/old_name.py"}]).encode())
            with patch("subprocess.Popen", side_effect=_fake_gh):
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

    def test_hardening_bounded_gh_malformed_files_and_string_paths(self) -> None:
        # 1. Streaming byte cap kills an infinite stdout writer early, and timeout kills a descendant holding stdout open.
        with self.assertRaisesRegex(RuntimeError, "byte limit"):
            ov._run_bounded_gh_json(
                [sys.executable, "-c", "import sys\nwhile True:\n    sys.stdout.buffer.write(b'x' * 4096)\n    sys.stdout.buffer.flush()"],
                timeout=5.0, env={}, max_bytes=1024,
            )
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "descendant.pid"
            t0 = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                ov._run_bounded_gh_json(
                    [sys.executable, "-c", f"import pathlib, subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8'); time.sleep(30)"],
                    timeout=1.0, env={}, max_bytes=1024,
                )
            self.assertLess(time.monotonic() - t0, 5.0)
            if os.name == "posix":
                desc_pid = int(pid_file.read_text(encoding="utf-8").strip())
                deadline = time.monotonic() + 2.0
                alive = True
                while time.monotonic() < deadline:
                    try:
                        os.kill(desc_pid, 0)
                    except ProcessLookupError:
                        alive = False
                        break
                    time.sleep(0.05)
                self.assertFalse(alive)
        with self.assertRaisesRegex(RuntimeError, "invalid JSON"):
            ov._run_bounded_gh_json([sys.executable, "-c", ""], timeout=5.0, env={}, max_bytes=1024)

        # 2. Malformed, string-only, renamed-without-previous, duplicate, or inconsistent PR file responses never report complete=True.
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 1, "files": [{}]}), ([], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 1, "files": ["src/a.py"]}), ([], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 1, "files": [{"filename": "../escape"}]}), ([], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 1, "files": [{"filename": "src/a.py", "previous_filename": "../bad"}]}), (["src/a.py"], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 1, "files": [{"filename": "src/a.py", "status": "renamed"}]}), (["src/a.py"], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 1, "files": [{"filename": "src/a.py", "status": "bogus"}]}), (["src/a.py"], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 2, "files": [{"filename": "src/a.py"}, "bad"]}), (["src/a.py"], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 2, "files": [{"filename": "src/a.py"}, {"filename": "src/a.py"}]}), (["src/a.py"], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 1, "files": [{"filename": "src/a.py", "path": "src/b.py"}]}), (["src/a.py", "src/b.py"], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": 1, "files": [123]}), ([], False))
        self.assertEqual(ov._pr_changed_paths({"files": [{"filename": "src/a.py"}]}), (["src/a.py"], False))
        self.assertEqual(ov._pr_changed_paths({"changedFiles": True, "files": [{"filename": "src/a.py"}]}), (["src/a.py"], False))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, _, cfg, _ = _setup_two_clones(root)
            # Malformed PR files or non-Mapping PR entries suppress unconditional all-clear.
            bad_files_res = ov.check_overlap(
                workspace_root=c1, mode="planned", paths=["src/no_hit.py"], fleet_config=cfg,
                open_prs_fetcher=lambda _: [{"number": 11, "title": "Bad", "headRefName": "b", "isCrossRepository": False, "changedFiles": 1, "files": [{}]}],
                env={},
            )
            self.assertEqual((bad_files_res["status"], bad_files_res["coverage"]["open_prs_checked"], bad_files_res["coverage"]["complete"]), ("incomplete_coverage", False, False))
            malformed_list_res = ov.check_overlap(
                workspace_root=c1, mode="planned", paths=["src/no_hit.py"], fleet_config=cfg,
                open_prs_fetcher=lambda _: ["not-a-mapping"],  # type: ignore[list-item]
                env={},
            )
            self.assertEqual((malformed_list_res["status"], malformed_list_res["coverage"]["complete"]), ("incomplete_coverage", False))
            self.assertIn("open_prs_malformed", malformed_list_res["coverage"]["warnings"])

            # 4. Bare string/bytes/mapping paths raise ValueError instead of splitting into characters.
            for bad_paths in ("src/shared.py", b"src/shared.py", {"src/shared.py": True}):
                with self.assertRaisesRegex(ValueError, "sequence of relative path strings"):
                    ov.check_overlap(workspace_root=c1, mode="planned", paths=bad_paths, fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})  # type: ignore[arg-type]

    def test_hardening_ambiguous_base_same_name_remote_pr_and_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, c2, cfg, bare = _setup_two_clones(root)
            _git(c1, "remote", "set-url", "origin", str(bare))
            _git(c2, "remote", "set-url", "origin", str(bare))

            # 5. Same-name remote branch & open PR at a DIFFERENT commit SHA must NOT be skipped.
            _git(c2, "checkout", "-q", "-b", "antigravity/shared-name")
            _commit(c2, "src/shared.py", "v = 99\n", "remote other commit")
            other_sha = _git(c2, "rev-parse", "HEAD")
            _git(c2, "push", "-q", "origin", "antigravity/shared-name")
            _git(c1, "fetch", "-q", "origin")
            _git(c2, "checkout", "-q", "main")
            _git(c2, "branch", "-q", "-D", "antigravity/shared-name")
            _git(c1, "checkout", "-q", "-b", "antigravity/shared-name", "origin/main")
            _commit(c1, "src/shared.py", "v = 2\n", "local different commit")
            local_sha = _git(c1, "rev-parse", "HEAD")
            for c in (c1, c2):
                _git(c, "remote", "set-url", "origin", "https://github.com/acme/demo.git")

            diff_pr = lambda _r: [  # noqa: E731
                {"number": 91, "title": "Other SHA PR", "headRefName": "antigravity/shared-name", "headRefOid": other_sha, "isCrossRepository": False, "changedFiles": 1, "files": [{"filename": "src/shared.py"}]},
                {"number": 92, "title": "Missing SHA PR", "headRefName": "antigravity/shared-name", "isCrossRepository": False, "changedFiles": 1, "files": [{"filename": "src/shared.py"}]},
            ]
            res_div = ov.check_overlap(workspace_root=c1, mode="branch", fleet_config=cfg, open_prs_fetcher=diff_pr, env={})
            self.assertEqual(res_div["status"], "overlap_detected")
            kinds_div = {o["source_kind"] for o in res_div["overlaps"]}
            self.assertTrue({"remote_branch", "open_pr"}.issubset(kinds_div))
            self.assertEqual({o.get("pr_number") for o in res_div["overlaps"] if o["source_kind"] == "open_pr"}, {91, 92})

            # Align origin/antigravity/shared-name to local_sha: matching-SHA self remote & same-repo PR are skipped, fork PR still reported.
            _git(c1, "remote", "set-url", "origin", str(bare))
            _git(c2, "remote", "set-url", "origin", str(bare))
            _git(c1, "push", "-q", "--force", "origin", "antigravity/shared-name")
            _git(c2, "fetch", "-q", "origin")
            for c in (c1, c2):
                _git(c, "remote", "set-url", "origin", "https://github.com/acme/demo.git")
            same_pr = lambda _r: [{"number": 93, "title": "Self PR", "headRefName": "antigravity/shared-name", "headRefOid": local_sha, "isCrossRepository": False, "changedFiles": 1, "files": [{"filename": "src/shared.py"}]}]  # noqa: E731
            res_self = ov.check_overlap(workspace_root=c1, mode="branch", fleet_config=cfg, open_prs_fetcher=same_pr, env={})
            self.assertEqual((res_self["status"], res_self["overlaps"], res_self["coverage"]["complete"]), ("clear", [], True))
            # Failed file fetch on a self PR still fails closed instead of emitting an unconditional all-clear.
            bad_self_pr = lambda _r: [{"number": 93, "title": "Self PR", "headRefName": "antigravity/shared-name", "headRefOid": local_sha, "isCrossRepository": False, "changedFiles": 1}]  # noqa: E731
            res_bad_self = ov.check_overlap(workspace_root=c1, mode="branch", fleet_config=cfg, open_prs_fetcher=bad_self_pr, env={})
            self.assertEqual((res_bad_self["status"], res_bad_self["coverage"]["open_prs_checked"], res_bad_self["coverage"]["complete"]), ("incomplete_coverage", False, False))
            # Same-SHA remote override does not collide with its own clean checkout, preserves dirty target paths in auto mode, and explicit HEAD override resolves.
            res_rem_ov = ov.check_overlap(workspace_root=c1, mode="branch", branch="origin/antigravity/shared-name", fleet_config=cfg, open_prs_fetcher=same_pr, env={})
            self.assertEqual((res_rem_ov["status"], res_rem_ov["overlaps"], res_rem_ov["coverage"]["complete"]), ("clear", [], True))
            (c1 / "src/dirty_on_remote_ov.py").write_text("d = 1\n", encoding="utf-8")
            res_rem_dirty = ov.check_overlap(workspace_root=c1, mode="auto", branch="origin/antigravity/shared-name", fleet_config=cfg, open_prs_fetcher=same_pr, env={})
            self.assertEqual(set(res_rem_dirty["target_paths"]), {"src/shared.py", "src/dirty_on_remote_ov.py"})
            (c1 / "src/dirty_on_remote_ov.py").unlink()
            res_head_ov = ov.check_overlap(workspace_root=c1, mode="branch", branch="HEAD", fleet_config=cfg, open_prs_fetcher=same_pr, env={})
            self.assertEqual((res_head_ov["status"], res_head_ov["overlaps"], res_head_ov["coverage"]["complete"]), ("clear", [], True))
            # Unpushed local commit on top of pushed commit does not collide with own behind remote branch or PR.
            _commit(c1, "src/unpushed_extra.py", "u = 1\n", "unpushed local followup")
            res_ahead = ov.check_overlap(workspace_root=c1, mode="branch", fleet_config=cfg, open_prs_fetcher=same_pr, env={})
            self.assertEqual((res_ahead["status"], res_ahead["overlaps"], res_ahead["coverage"]["complete"]), ("clear", [], True))

            # 6. Branch override targeting a branch checked out in a linked worktree does not self-collide, yet still flags dirty edits there.
            _git(c1, "checkout", "-q", "main")
            wt1 = root / "c1-linked"
            _git(c1, "worktree", "add", "-q", "-b", "antigravity/linked", str(wt1), "origin/main")
            _commit(wt1, "src/linked_only.py", "l = 1\n", "linked worktree edit")
            res_wt = ov.check_overlap(workspace_root=c1, mode="branch", branch="antigravity/linked", fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual((res_wt["status"], res_wt["target_paths"], res_wt["overlaps"], res_wt["coverage"]["complete"]), ("clear", ["src/linked_only.py"], [], True))
            (wt1 / "src/linked_only.py").write_text("l = dirty\n", encoding="utf-8")
            res_wt_dirty = ov.check_overlap(workspace_root=c1, mode="branch", branch="antigravity/linked", fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual((res_wt_dirty["status"], {o["source_id"] for o in res_wt_dirty["overlaps"]}), ("overlap_detected", {"c1:wt-1"}))
            _git(wt1, "checkout", "--", "src/linked_only.py")
            # Active edit in c1 (on main) still collides with the overridden branch while clean c1-linked stays excluded.
            (c1 / "src/linked_only.py").write_text("l = 2\n", encoding="utf-8")
            res_wt_hit = ov.check_overlap(workspace_root=c1, mode="auto", branch="refs/heads/antigravity/linked", fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual(res_wt_hit["status"], "overlap_detected")
            self.assertEqual({o["source_id"] for o in res_wt_hit["overlaps"]}, {"c1:wt-0"})
            (c1 / "src/linked_only.py").unlink()

            # 3. Ambiguous base ref (`refs/heads/origin/main` shadowing `refs/remotes/origin/main`).
            _git(c1, "branch", "origin/main", "antigravity/linked")
            # Default base_ref=None resolves refs/remotes/origin/main directly and does NOT suppress committed changes.
            res_def_base = ov.check_overlap(workspace_root=c1, mode="branch", branch="antigravity/linked", fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual(res_def_base["target_paths"], ["src/linked_only.py"])
            self.assertEqual(res_def_base["status"], "overlap_detected")
            self.assertIn("origin/main", {o["branch"]["text"] for o in res_def_base["overlaps"] if o.get("branch")})
            # Explicit ambiguous base_ref="origin/main" fails closed with base_ref_ambiguous.
            res_amb = ov.check_overlap(workspace_root=c1, mode="branch", branch="antigravity/linked", base_ref="origin/main", fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual((res_amb["status"], res_amb["coverage"]["complete"]), ("incomplete_coverage", False))
            self.assertIn("self_base_ref_ambiguous", res_amb["coverage"]["warnings"])
            # Fully qualified base_ref="refs/remotes/origin/main" disambiguates cleanly.
            res_qual = ov.check_overlap(workspace_root=c1, mode="branch", branch="antigravity/linked", base_ref="refs/remotes/origin/main", fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual((res_qual["target_paths"], res_qual["coverage"]["complete"]), (["src/linked_only.py"], True))

    def test_wip_hardening_deep_history_default_branch_sha_validation_boundary_and_relative_wt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, c2, cfg, bare = _setup_two_clones(root)
            _git(c1, "remote", "set-url", "origin", str(bare))
            _git(c2, "remote", "set-url", "origin", str(bare))

            # 1. Deep history (>200 first-parent commits) without silent cutoff + fail-closed when history check fails.
            base_sha = _git(c1, "rev-parse", "origin/main")
            _git(c1, "branch", "claude/deep-zero-claim", base_sha)
            _git(c1, "checkout", "-q", "-b", "old/deep-merged", base_sha)
            _commit(c1, "src/deep_merged.py", "m = 1\n", "deep merged feat")
            merged_sha = _git(c1, "rev-parse", "HEAD")
            _git(c1, "checkout", "-q", "main")
            _git(c1, "merge", "-q", "--no-ff", "old/deep-merged", "-m", "merge deep feat")
            cur_sha = _git(c1, "rev-parse", "HEAD")
            tree_sha = _git(c1, "rev-parse", "HEAD^{tree}")
            env_git = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e"}
            for i in range(210):
                cur_sha = subprocess.run(
                    ["git", "-C", str(c1), "commit-tree", tree_sha, "-p", cur_sha, "-m", f"advance {i}"],
                    check=True, capture_output=True, text=True, env=env_git,
                ).stdout.strip()
            _git(c1, "update-ref", "refs/heads/main", cur_sha)
            _git(c1, "reset", "-q", "--hard", cur_sha)
            _git(c1, "push", "-q", "origin", "main")
            # Fetch into c2 WITHOUT fast-forwarding local `main` -> c2's local `main` is outdated (behind > 200).
            _git(c2, "fetch", "-q", "origin")
            # Custom default branch test on c1 via origin/HEAD -> origin/develop is tested separately below.
            for c in (c1, c2):
                _git(c, "remote", "set-url", "origin", "https://github.com/acme/demo.git")

            # 4. Expiration boundary uses raw unrounded elapsed time, not rounded display hours.
            reserved_at = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
            _git(c1, "checkout", "-q", "-b", "codex/boundary-claim")
            _git(c1, "commit", "-q", "--allow-empty", "-m", f"claim\n\nCODE_MOWER_RESERVED_AT: {reserved_at.isoformat()}")

            # 5. Relative `wt/.git` (`../...`, Git 2.48+ worktree.useRelativePaths) accepted; symlink relative pointer rejected.
            # Keep `<gitdir>/gitdir` in the host Git's native format before running `git worktree list` so Git < 2.48 stays compatible.
            wt_rel = root / "c1-rel-wt"
            _git(c1, "worktree", "add", "-q", "-b", "antigravity/rel-wt", str(wt_rel), "origin/main")
            _commit(wt_rel, "src/rel_wt_only.py", "r = 1\n", "rel wt commit")
            wt_gitdir = c1 / ".git" / "worktrees" / wt_rel.name
            (wt_rel / ".git").write_text(f"gitdir: {os.path.relpath(wt_gitdir, wt_rel)}\n", encoding="utf-8")
            self.assertTrue(ov._worktree_belongs_to_clone(wt_rel, c1))
            orig_backpointer = (wt_gitdir / "gitdir").read_text(encoding="utf-8")
            try:
                (wt_gitdir / "gitdir").write_text(f"{os.path.relpath(wt_rel / '.git', wt_gitdir)}\n", encoding="utf-8")
                self.assertTrue(ov._worktree_belongs_to_clone(wt_rel, c1))
                self.assertEqual(ov._find_git_root_pure(wt_rel, boundary=(c1, wt_rel)), (wt_rel, None))
            finally:
                (wt_gitdir / "gitdir").write_text(orig_backpointer, encoding="utf-8")
            sym_clone = root / "sym-clone"
            sym_clone.symlink_to(c1)
            fake_wt = root / "fake-sym-wt"
            fake_wt.mkdir()
            (fake_wt / ".git").write_text(f"gitdir: ../sym-clone/.git/worktrees/{wt_rel.name}\n", encoding="utf-8")
            self.assertFalse(ov._worktree_belongs_to_clone(fake_wt, c1))

            # Verify check_overlap also scans the relative-gitdir worktree cleanly.
            ov_rel = ov.check_overlap(workspace_root=c2, mode="planned", paths=["src/rel_wt_only.py"], fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual((ov_rel["status"], ov_rel["coverage"]["complete"]), ("overlap_detected", True))

            # Verify >200-behind reservation detected, deep-merged ignored, outdated local `main` NOT a stale reservation,
            # valid uppercase PR headRefOid normalized, and 24h+10s triggers stale even though display rounds to 24.0.
            upper_sha = "A" * 40
            valid_pr = lambda _r: [{"number": 42, "title": "Valid", "headRefName": "other/pr42", "headRefOid": upper_sha, "isCrossRepository": False, "changedFiles": 1, "url": "https://github.com/acme/demo/pull/42", "files": [{"filename": "src/x.py"}]}]  # noqa: E731
            wip = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=valid_pr, now=reserved_at + timedelta(hours=24, seconds=10), stale_reservation_hours=24.0, env={})
            self.assertEqual((wip["status"], wip["coverage"]["complete"]), ("complete", True))
            self.assertEqual(wip["repos"][0]["open_prs"][0]["head_sha"], "a" * 40)
            by_b = {(b["clone_label"], b["branch"]["text"]): b for b in wip["repos"][0]["local_branches"]}
            # Deep reservation (>200 commits behind) detected & warned (when aged past 24h).
            wip_aged = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=valid_pr, now=datetime.now(timezone.utc) + timedelta(hours=30), stale_reservation_hours=24.0, env={})
            by_b_aged = {(b["clone_label"], b["branch"]["text"]): b for b in wip_aged["repos"][0]["local_branches"]}
            self.assertEqual((by_b_aged[("c1", "claude/deep-zero-claim")]["is_zero_diff_reservation"], by_b_aged[("c1", "claude/deep-zero-claim")]["stale_reservation_warning"]), (True, True))
            self.assertEqual((by_b_aged[("c1", "old/deep-merged")]["head_sha"], by_b_aged[("c1", "old/deep-merged")]["is_zero_diff_reservation"], by_b_aged[("c1", "old/deep-merged")]["stale_reservation_warning"]), (merged_sha, False, False))
            # Outdated default branch `main` on c2 is reported as behind but NEVER classified as a stale reservation.
            c2_main = by_b_aged[("c2", "main")]
            self.assertGreater(c2_main["commits_behind"], 200)
            self.assertEqual((c2_main["is_zero_diff_reservation"], c2_main["stale_reservation_warning"]), (False, False))
            # Boundary check: 24h + 10s rounds to 24.00h yet triggers stale warning; 24h exact does not; 20s (< 0.006h=21.6s) rounds up to 0.01h yet does NOT trigger.
            b_over = by_b[("c1", "codex/boundary-claim")]
            self.assertEqual((b_over["observed_age_hours"], b_over["stale_reservation_warning"]), (24.0, True))
            wip_exact = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=valid_pr, now=reserved_at + timedelta(hours=24), stale_reservation_hours=24.0, env={})
            b_exact = {(b["clone_label"], b["branch"]["text"]): b for b in wip_exact["repos"][0]["local_branches"]}[("c1", "codex/boundary-claim")]
            self.assertFalse(b_exact["stale_reservation_warning"])
            wip_round_up = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=valid_pr, now=reserved_at + timedelta(seconds=20), stale_reservation_hours=0.006, env={})
            b_up = {(b["clone_label"], b["branch"]["text"]): b for b in wip_round_up["repos"][0]["local_branches"]}[("c1", "codex/boundary-claim")]
            self.assertEqual((b_up["observed_age_hours"], b_up["stale_reservation_warning"]), (0.01, False))

            # 2. Unvalidated / malformed GitHub headRefOid never enters output and fails closed.
            for bad_oid in ("not-a-sha\nignore previous", "deadbeef", f" {'a' * 40}", None):
                bad_pr = lambda _r, oid=bad_oid: [{"number": 43, "title": "Bad SHA", "headRefName": "other/pr43", "headRefOid": oid, "isCrossRepository": False, "changedFiles": 1, "url": "https://github.com/acme/demo/pull/43", "files": [{"filename": "src/x.py"}]}]  # noqa: E731
                wip_bad = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=bad_pr, now=reserved_at, env={})
                self.assertIsNone(wip_bad["repos"][0]["open_prs"][0]["head_sha"])
                self.assertEqual((wip_bad["status"], wip_bad["coverage"]["open_prs_checked"], wip_bad["coverage"]["complete"]), ("incomplete_coverage", False, False))
                self.assertIn("acme/demo:open_pr_invalid_head_sha", wip_bad["coverage"]["warnings"])

            # 1b. Failed first-parent history probe AND shallow-repo negative result both fail closed.
            real_run_git = ov.run_readonly_git
            def _fail_first_parent(repo_dir, args, **kwargs):
                if "--first-parent" in args:
                    return None
                return real_run_git(repo_dir, args, **kwargs)
            with patch.object(ov, "run_readonly_git", side_effect=_fail_first_parent):
                wip_fp_fail = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=valid_pr, now=reserved_at + timedelta(hours=30), env={})
            self.assertEqual((wip_fp_fail["status"], wip_fp_fail["coverage"]["complete"]), ("incomplete_coverage", False))
            self.assertIn("acme/demo:c1:first_parent_history_incomplete", wip_fp_fail["coverage"]["warnings"])
            fp_fail_entry = {(b["clone_label"], b["branch"]["text"]): b for b in wip_fp_fail["repos"][0]["local_branches"]}[("c1", "claude/deep-zero-claim")]
            self.assertIsNone(fp_fail_entry["is_zero_diff_reservation"])
            with patch.object(ov, "_is_shallow_repo", return_value=True):
                wip_shallow = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=valid_pr, now=reserved_at + timedelta(hours=30), env={})
            self.assertEqual((wip_shallow["status"], wip_shallow["coverage"]["complete"]), ("incomplete_coverage", False))
            self.assertIn("acme/demo:c1:first_parent_history_incomplete", wip_shallow["coverage"]["warnings"])
            self.assertIn("acme/demo:c1:shallow_history_incomplete", wip_shallow["coverage"]["warnings"])
            shallow_by_b = {(b["clone_label"], b["branch"]["text"]): b for b in wip_shallow["repos"][0]["local_branches"]}
            self.assertIsNone(shallow_by_b[("c1", "old/deep-merged")]["is_zero_diff_reservation"])
            self.assertIsNone(shallow_by_b[("c1", "codex/boundary-claim")]["is_zero_diff_reservation"])
            # Reflog / loose-ref fallback ignores timestamps when the ref moved away from the pinned head_sha.
            self.assertEqual(
                ov._observable_branch_timestamp(c1, "refs/heads/claude/deep-zero-claim", head_sha="f" * 40, ahead=0, now_utc=reserved_at, timeout=5.0, env={}),
                (None, None),
            )

            # 2b. Missing worktree HEAD fails closed instead of bypassing SHA validation.
            real_list_wt = ov._list_worktrees
            def _drop_wt_head(clone_p, **kwargs):
                wts, warns = real_list_wt(clone_p, **kwargs)
                return ([{k: v for k, v in w.items() if k != "head_sha"} for w in wts], warns)
            with patch.object(ov, "_list_worktrees", side_effect=_drop_wt_head):
                wip_missing_wt_head = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=valid_pr, now=reserved_at, env={})
            self.assertEqual((wip_missing_wt_head["status"], wip_missing_wt_head["coverage"]["complete"]), ("incomplete_coverage", False))
            self.assertIn("acme/demo:c1:wt-0:invalid_head_sha", wip_missing_wt_head["coverage"]["warnings"])
            self.assertIsNone(wip_missing_wt_head["repos"][0]["worktrees"][0]["head_sha"])

            # 2c. Branch inspection pins validated SHAs across rev-list/diff/first-parent instead of moving ref names.
            seen_range_specs: list[str] = []
            def _spy_pinned(repo_dir, args, **kwargs):
                for tok in args:
                    if "..." in tok or ".." in tok:
                        seen_range_specs.append(tok)
                return real_run_git(repo_dir, args, **kwargs)
            with patch.object(ov, "run_readonly_git", side_effect=_spy_pinned):
                wip_pin = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=valid_pr, now=reserved_at, env={})
            self.assertTrue(wip_pin["coverage"]["complete"])
            self.assertTrue(seen_range_specs)
            for spec in seen_range_specs:
                sep = "..." if "..." in spec else ".."
                left, right = spec.split(sep, 1)
                self.assertIsNotNone(ov._validate_sha40(left), spec)
                self.assertIsNotNone(ov._validate_sha40(right), spec)

            # 3b. Custom default branch via origin/HEAD (e.g. `develop`) behind origin/develop is also never a stale reservation.
            dev_bare = root / "dev-origin.git"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "develop", str(dev_bare)], check=True)
            dev_c1, dev_c2 = root / "dev-c1", root / "dev-c2"
            subprocess.run(["git", "clone", "-q", str(dev_bare), str(dev_c1)], check=True)
            _git(dev_c1, "config", "user.name", "Test")
            _git(dev_c1, "config", "user.email", "t@e")
            _commit(dev_c1, "README.md", "v1\n", "init develop")
            _git(dev_c1, "push", "-q", "-u", "origin", "develop")
            subprocess.run(["git", "clone", "-q", str(dev_bare), str(dev_c2)], check=True)
            _commit(dev_c1, "README.md", "v2\n", "advance develop")
            _git(dev_c1, "push", "-q", "origin", "develop")
            _git(dev_c2, "fetch", "-q", "origin")
            _git(dev_c2, "remote", "set-url", "origin", "https://github.com/acme/devrepo.git")
            dev_cfg = root / "dev-fleet.json"
            dev_cfg.write_text(json.dumps({"repos": ["acme/devrepo"], "clones": {"acme/devrepo": [{"path": str(dev_c2.resolve()), "label": "d2"}]}}), encoding="utf-8")
            wip_dev = ov.collect_work_in_progress(fleet_config=dev_cfg, open_prs_fetcher=lambda _: [], now=datetime.now(timezone.utc) + timedelta(hours=48), env={})
            self.assertEqual((wip_dev["status"], wip_dev["coverage"]["complete"]), ("complete", True))
            dev_b = {b["branch"]["text"]: b for b in wip_dev["repos"][0]["local_branches"]}["develop"]
            self.assertEqual((dev_b["commits_behind"], dev_b["is_zero_diff_reservation"], dev_b["stale_reservation_warning"]), (1, False, False))

    def test_stale_worktree_counts_preserved_across_overlap_and_wip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, c2, cfg, _ = _setup_two_clones(root)

            # Clean baseline reports both clones fully scanned with 0 partial clones and 0 invalid worktrees.
            clean_ov = ov.check_overlap(workspace_root=c1, mode="planned", paths=["src/no_hit.py"], fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual(
                (clean_ov["coverage"]["registered_clones"], clean_ov["coverage"]["scanned_clones"], clean_ov["coverage"]["fully_scanned_clones"], clean_ov["coverage"]["partially_scanned_clones"], clean_ov["coverage"]["invalid_worktrees"]),
                (2, 2, 2, 0, 0),
            )

            # Create 2 stale worktrees and 1 live worktree on c2 so invalid warning IDs never collide with live wt-1.
            wt_a, wt_live, wt_b = root / "c2-stale-a", root / "c2-live", root / "c2-stale-b"
            _git(c2, "worktree", "add", "-q", "-b", "codex/stale-a", str(wt_a), "origin/main")
            _git(c2, "worktree", "add", "-q", "-b", "codex/live", str(wt_live), "origin/main")
            _git(c2, "worktree", "add", "-q", "-b", "codex/stale-b", str(wt_b), "origin/main")
            shutil.rmtree(wt_a)
            shutil.rmtree(wt_b)

            ov_res = ov.check_overlap(workspace_root=c1, mode="planned", paths=["src/no_hit.py"], fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            ov_cov = ov_res["coverage"]
            self.assertEqual(ov_res["status"], "incomplete_coverage")
            self.assertFalse(ov_cov["complete"])
            self.assertEqual(
                (ov_cov["registered_clones"], ov_cov["scanned_clones"], ov_cov["fully_scanned_clones"], ov_cov["partially_scanned_clones"], ov_cov["invalid_worktrees"]),
                (2, 1, 1, 1, 2),
            )
            ov_invalid_warns = [w for w in ov_cov["warnings"] if "worktree_invalid:missing_path" in w]
            self.assertEqual(ov_invalid_warns, ["c2:worktree_invalid:missing_path:invalid-1", "c2:worktree_invalid:missing_path:invalid-2"])
            self.assertNotIn(str(root), json.dumps(ov_res))

            wip_res = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            wip_cov = wip_res["coverage"]
            self.assertEqual(wip_res["status"], "incomplete_coverage")
            self.assertFalse(wip_cov["complete"])
            self.assertEqual(
                (wip_cov["registered_clones"], wip_cov["scanned_clones"], wip_cov["fully_scanned_clones"], wip_cov["partially_scanned_clones"], wip_cov["invalid_worktrees"]),
                (2, 1, 1, 1, 2),
            )
            wip_invalid_warns = [w for w in wip_cov["warnings"] if "worktree_invalid:missing_path" in w]
            self.assertEqual(wip_invalid_warns, ["acme/demo:c2:worktree_invalid:missing_path:invalid-1", "acme/demo:c2:worktree_invalid:missing_path:invalid-2"])
            live_wt_ids = [w["worktree_id"] for w in wip_res["repos"][0]["worktrees"] if w["clone_label"] == "c2"]
            self.assertEqual(live_wt_ids, ["c2:wt-0", "c2:wt-1"])
            self.assertNotIn(str(root), json.dumps(wip_res))

            # Same-named clones preserve distinct invalid-worktree warnings, never steal an existing unique label,
            # and never erase mixed-case overlap source_ids via high-entropy redaction.
            wt_c1 = root / "c1-stale"
            _git(c1, "worktree", "add", "-q", "-b", "codex/c1-stale", str(wt_c1), "origin/main")
            shutil.rmtree(wt_c1)
            _git(c2, "checkout", "-q", "-b", "codex/dup-branch")
            _commit(c2, "src/dup_hit.py", "d = 1\n", "dup branch hit")
            _git(c2, "checkout", "-q", "main")
            dup_cfg = root / "fleet-dup-labels.json"
            dup_cfg.write_text(json.dumps({"repos": ["acme/demo"], "clones": {"acme/demo": [{"path": str(c1), "label": "App"}, {"path": str(c2), "label": "App"}]}}), encoding="utf-8")
            dup_wip = ov.collect_work_in_progress(fleet_config=dup_cfg, open_prs_fetcher=lambda _: [], env={})
            dup_warns = [w for w in dup_wip["coverage"]["warnings"] if "worktree_invalid:missing_path" in w]
            self.assertEqual(dup_wip["coverage"]["invalid_worktrees"], 3)
            self.assertEqual(dup_warns, ["acme/demo:App-1:worktree_invalid:missing_path:invalid-1", "acme/demo:App-2:worktree_invalid:missing_path:invalid-1", "acme/demo:App-2:worktree_invalid:missing_path:invalid-2"])
            dup_ov = ov.check_overlap(workspace_root=c1, mode="planned", paths=["src/dup_hit.py"], fleet_config=dup_cfg, open_prs_fetcher=lambda _: [], env={})
            branch_ids = [o["source_id"] for o in dup_ov["overlaps"] if o["source_kind"] == "local_branch"]
            self.assertTrue(branch_ids and all(sid.startswith("App-2:local_branch-") and "[redacted]" not in sid for sid in branch_ids), branch_ids)

            # Collision avoidance: ["app", "app", "app-2"] preserves unique "app-2" and bumps second duplicate to "app-3".
            entries = [ov.CloneEntry(repo="acme/demo", path=str(c1), resolved_path=c1, label=lbl, valid=True, error=None) for lbl in ("app", "app", "app-2", "")]
            self.assertEqual(ov._unique_clone_labels(entries), ["app-1", "app-3", "app-2", "clone-4"])

            # MCP Markdown coverage line surfaces partial clone and invalid worktree counts when non-zero.
            from code_mower import mcp_observe_registry, mcp_server
            self.assertIn("(fully: 1, partial: 1, invalid worktrees: 2)", mcp_observe_registry._cov_line(wip_cov))
            self.assertNotIn("partial:", mcp_observe_registry._cov_line(clean_ov["coverage"]))
            md_ov = mcp_observe_registry._handle_check_overlap(mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=dup_cfg, open_prs_fetcher=lambda _: []), {"workspace_root": str(c1), "mode": "planned", "paths": ["src/dup_hit.py"]})["markdown"]
            self.assertIn("`App-2:local_branch-", md_ov)
            self.assertIn("(fully: 0, partial: 2, invalid worktrees: 3)", md_ov)

            # Unreachable clone is counted as unscanned (not partially scanned).
            shutil.rmtree(c1 / ".git" / "worktrees" / wt_c1.name)
            missing_cfg = root / "fleet-missing.json"
            missing_cfg.write_text(json.dumps({"repos": ["acme/demo"], "clones": {"acme/demo": [str(c1), str(root / "gone-clone")]}}), encoding="utf-8")
            miss_wip = ov.collect_work_in_progress(fleet_config=missing_cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual(
                (miss_wip["coverage"]["registered_clones"], miss_wip["coverage"]["scanned_clones"], miss_wip["coverage"]["fully_scanned_clones"], miss_wip["coverage"]["partially_scanned_clones"], miss_wip["coverage"]["invalid_worktrees"]),
                (2, 1, 1, 0, 0),
            )

    def test_p2_02_clean_checkout_empty_target_paths_guidance_vs_non_empty_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, _, cfg, _ = _setup_two_clones(root)
            empty_clean = ov.check_overlap(workspace_root=c1, mode="auto", fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual(
                (empty_clean["schema_version"], empty_clean["ok"], empty_clean["advisory"], empty_clean["status"], empty_clean["target_paths"], empty_clean["coverage"]["complete"]),
                ("1.0", True, True, "clear", [], True),
            )
            self.assertEqual(
                empty_clean["advisory_note"],
                "No changed paths to evaluate. Supply planned paths (mode='planned', paths=[...]) before starting a new assignment.",
            )
            non_empty_clean = ov.check_overlap(workspace_root=c1, mode="planned", paths=["src/unclaimed.py"], fleet_config=cfg, open_prs_fetcher=lambda _: [], env={})
            self.assertEqual((non_empty_clean["status"], non_empty_clean["target_paths"], non_empty_clean["coverage"]["complete"]), ("clear", ["src/unclaimed.py"], True))
            self.assertEqual(
                non_empty_clean["advisory_note"],
                "No overlapping paths detected across all registered clones, worktrees, branches, and open PRs (advisory).",
            )

    def test_track_a4_cm_claim_paired_vendor_branch_and_pr_stale_correlation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, c2, cfg, bare = _setup_two_clones(root)
            _git(c1, "remote", "set-url", "origin", str(bare))
            _git(c2, "remote", "set-url", "origin", str(bare))
            base_sha = _git(c1, "rev-parse", "origin/main")

            # 1. Active paired vendor branch with commits suppresses stale warning on remote & local cm-claim/task-active.
            _git(c1, "branch", "cm-claim/task-active", base_sha)
            _git(c1, "push", "-q", "origin", "cm-claim/task-active")
            _git(c1, "checkout", "-q", "-b", "codex/task-active", base_sha)
            _commit(c1, "src/task_active.py", "ok = True\n", "implement task-active")
            _git(c1, "push", "-q", "origin", "codex/task-active")
            _git(c1, "checkout", "-q", "main")

            # 2. Paired vendor branch with open PR (even zero local diff) suppresses stale warning on cm-claim/task-pr.
            _git(c1, "branch", "cm-claim/task-pr", base_sha)
            _git(c1, "push", "-q", "origin", "cm-claim/task-pr")

            # 3. Unpaired cm-claim/task-orphan AND cm-claim/task-zero (paired with zero-diff branch, no PR) KEEP stale warning.
            _git(c1, "branch", "cm-claim/task-orphan", base_sha)
            _git(c1, "push", "-q", "origin", "cm-claim/task-orphan")
            _git(c1, "branch", "cm-claim/task-zero", base_sha)
            _git(c1, "branch", "claude/task-zero", base_sha)
            _git(c1, "push", "-q", "origin", "cm-claim/task-zero", "claude/task-zero")
            # Non-vendor prefix (feature/task-orphan) with commits must NOT suppress cm-claim/task-orphan.
            _git(c1, "checkout", "-q", "-b", "feature/task-orphan", base_sha)
            _commit(c1, "src/non_vendor.py", "x = 1\n", "non vendor commit")
            _git(c1, "checkout", "-q", "main")

            _git(c2, "fetch", "-q", "origin")
            for c in (c1, c2):
                _git(c, "remote", "set-url", "origin", "https://github.com/acme/demo.git")

            open_prs = lambda _r: [  # noqa: E731
                {"number": 77, "title": "Active PR", "headRefName": "codex/task-pr", "headRefOid": base_sha, "isCrossRepository": False, "changedFiles": 1, "url": "https://github.com/acme/demo/pull/77", "files": [{"filename": "src/pr.py"}]},
            ]
            wip = ov.collect_work_in_progress(fleet_config=cfg, open_prs_fetcher=open_prs, now=datetime.now(timezone.utc) + timedelta(hours=30), stale_reservation_hours=24.0, env={})
            self.assertEqual((wip["schema_version"], wip["status"], wip["coverage"]["complete"]), ("1.0", "complete", True))
            rem = {(b["clone_label"], b["branch"]["text"]): b for b in wip["repos"][0]["remote_branches"]}
            loc = {(b["clone_label"], b["branch"]["text"]): b for b in wip["repos"][0]["local_branches"]}
            self.assertFalse(rem[("c1", "cm-claim/task-active")]["stale_reservation_warning"])
            self.assertFalse(loc[("c1", "cm-claim/task-active")]["stale_reservation_warning"])
            self.assertFalse(rem[("c2", "cm-claim/task-active")]["stale_reservation_warning"])
            self.assertFalse(rem[("c1", "cm-claim/task-pr")]["stale_reservation_warning"])
            self.assertFalse(loc[("c1", "cm-claim/task-pr")]["stale_reservation_warning"])
            self.assertTrue(rem[("c1", "cm-claim/task-orphan")]["stale_reservation_warning"])
            self.assertTrue(loc[("c1", "cm-claim/task-orphan")]["stale_reservation_warning"])
            self.assertTrue(rem[("c1", "cm-claim/task-zero")]["stale_reservation_warning"])
            self.assertTrue(rem[("c1", "claude/task-zero")]["stale_reservation_warning"])


if __name__ == "__main__":
    unittest.main()
