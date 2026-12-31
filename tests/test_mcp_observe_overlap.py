"""Unit tests for Observe MCP multi-clone overlap detection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()
