"""Tests for BareMirrorManager clone timeouts, atomic staging, and corrupt-mirror recovery."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from code_mower import worker  # noqa: E402
from tests.test_worker_daemon import _create_remote_bare_repo, _git  # noqa: E402


class BareMirrorResilienceTests(unittest.TestCase):
    def test_clone_and_lock_timeout_defaults_env_and_validation(self) -> None:
        self.assertEqual((worker.DEFAULT_CLONE_TIMEOUT_SECONDS, worker.DEFAULT_LOCK_TIMEOUT_SECONDS), (600.0, 600.0))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(worker.CLONE_TIMEOUT_ENV_KEY, None)
            mgr = worker.BareMirrorManager()
            self.assertEqual((mgr._clone_timeout, mgr._lock_timeout, mgr._git_timeout), (600.0, 600.0, worker.DEFAULT_GIT_TIMEOUT_SECONDS))

        with mock.patch.dict(os.environ, {worker.CLONE_TIMEOUT_ENV_KEY: "900"}, clear=False):
            mgr_env = worker.BareMirrorManager()
            self.assertEqual((mgr_env._clone_timeout, mgr_env._lock_timeout), (900.0, 900.0))
            mgr_explicit = worker.BareMirrorManager(clone_timeout_seconds=333.5, lock_timeout_seconds=45.0)
            self.assertEqual((mgr_explicit._clone_timeout, mgr_explicit._lock_timeout), (333.5, 45.0))

        self.assertEqual(worker._resolve_clone_timeout(env={worker.CLONE_TIMEOUT_ENV_KEY: "510"}), 510.0)
        for bad_val in ("0", "-10", "nan", "inf", "not-a-number"):
            with mock.patch.dict(os.environ, {worker.CLONE_TIMEOUT_ENV_KEY: bad_val}, clear=False):
                with self.assertRaises(worker.WorkerError):
                    worker.BareMirrorManager()
        for bad_kw in (0, -1.0, True, float("nan"), float("inf")):
            with self.assertRaises(worker.WorkerError):
                worker.BareMirrorManager(clone_timeout_seconds=bad_kw)  # type: ignore[arg-type]

    def test_initial_clone_uses_clone_timeout_while_fetch_uses_git_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, sha = _create_remote_bare_repo(root, pr_number=12)
            mgr = worker.BareMirrorManager(root / "mirrors", url_builder=lambda _r: remote.as_uri(), git_timeout_seconds=180.0, clone_timeout_seconds=600.0)
            recorded: list[tuple[list[str], float]] = []
            real_run = subprocess.run

            def _spy_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                recorded.append((list(cmd), float(kw["timeout"])))
                return real_run(cmd, **kw)

            with mock.patch.object(worker.subprocess, "run", side_effect=_spy_run):
                with mgr.checkout("acme/large", pr_number=12, head_sha=sha, worktree_root=root, timeout_seconds=900.0) as wt:
                    self.assertEqual((wt / "hello.txt").read_text(encoding="utf-8").strip(), "hello worker")

            clone_timeouts = [t for cmd, t in recorded if "clone" in cmd]
            fetch_timeouts = [t for cmd, t in recorded if "fetch" in cmd]
            self.assertEqual(len(clone_timeouts), 1)
            self.assertAlmostEqual(clone_timeouts[0], 600.0, delta=2.0)
            self.assertTrue(fetch_timeouts and all(abs(t - 180.0) <= 2.0 for t in fetch_timeouts))

            recorded.clear()
            with mock.patch.object(worker.subprocess, "run", side_effect=_spy_run):
                with mgr.checkout("acme/other", pr_number=12, head_sha=sha, worktree_root=root, timeout_seconds=250.0):
                    pass
            capped = [t for cmd, t in recorded if "clone" in cmd]
            self.assertEqual(len(capped), 1)
            self.assertTrue(240.0 < capped[0] <= 250.0)

    def test_failed_or_timed_out_clone_leaves_no_partial_mirror_and_next_checkout_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, sha = _create_remote_bare_repo(root, pr_number=19)
            mirrors_dir = root / "mirrors"
            mgr = worker.BareMirrorManager(mirrors_dir, url_builder=lambda _r: remote.as_uri())
            real_run, fail_once = subprocess.run, {"triggered": False}

            def _timeout_on_first_clone(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                if "clone" in cmd and not fail_once["triggered"]:
                    fail_once["triggered"] = True
                    dest = Path(cmd[-1])
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=kw["timeout"])
                return real_run(cmd, **kw)

            with mock.patch.object(worker.subprocess, "run", side_effect=_timeout_on_first_clone):
                with self.assertRaisesRegex(worker.WorkerError, "TimeoutExpired"):
                    with mgr.checkout("acme/large", pr_number=19, head_sha=sha, worktree_root=root):
                        pass

            mirror = mgr.mirror_path("acme/large")
            self.assertFalse(mirror.exists())
            self.assertEqual([p.name for p in mirrors_dir.iterdir() if ".clone-" in p.name], [])

            with mgr.checkout("acme/large", pr_number=19, head_sha=sha, worktree_root=root) as wt:
                self.assertEqual((wt / "hello.txt").read_text(encoding="utf-8").strip(), "hello worker")
            self.assertTrue(mirror.is_dir())

    def test_corrupt_mirrors_including_missing_and_corrupt_objects_are_replaced(self) -> None:
        for case in ("zero_refs", "corrupt_head", "missing_objects", "missing_remote_url", "missing_tip_blob", "missing_historical_blob", "corrupt_blob"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                remote, sha = _create_remote_bare_repo(root, pr_number=21)
                seed = root / "seed"
                if case == "missing_historical_blob":
                    (seed / "hello.txt").write_text("second commit\n", encoding="utf-8")
                    _git(seed, "add", "hello.txt")
                    _git(seed, "commit", "-m", "second")
                    _git(seed, "push", "origin", "HEAD:refs/heads/main")
                mirrors_dir, remote_uri = root / "mirrors", remote.as_uri()
                mgr = worker.BareMirrorManager(mirrors_dir, url_builder=lambda _r, uri=remote_uri: uri)
                mirror = mgr.mirror_path("acme/corrupt")
                if case in ("missing_tip_blob", "missing_historical_blob", "corrupt_blob"):
                    _git(root, "clone", "--bare", "--no-hardlinks", str(remote), str(mirror))
                    _git(mirror, "remote", "set-url", "origin", remote_uri)
                    blob = _git(seed, "rev-parse", f"{sha}:hello.txt")
                    blob_path = mirror / "objects" / blob[:2] / blob[2:]
                    if case == "corrupt_blob":
                        os.chmod(blob_path, 0o600)
                        blob_path.write_bytes(b"corrupted-zlib-payload")
                    else:
                        blob_path.unlink()
                else:
                    mirror.mkdir(parents=True)
                    _git(mirror, "init", "--bare")
                    if case == "zero_refs":
                        _git(mirror, "remote", "add", "origin", remote_uri)
                    elif case == "corrupt_head":
                        (mirror / "HEAD").write_text("not-a-valid-head\n", encoding="utf-8")
                    elif case == "missing_objects":
                        shutil.rmtree(mirror / "objects")
                    elif case == "missing_remote_url":
                        _git(mirror, "fetch", remote_uri, "refs/heads/main:refs/heads/main")

                (mirror / "description").write_text("corrupt-sentinel\n", encoding="utf-8")
                stale = mirrors_dir / ".acme__corrupt.clone-0123456789abcdef"
                other_active = mirrors_dir / ".acme__corrupt.clone-other.clone-fedcba9876543210"
                stale.mkdir(mode=0o700)
                other_active.mkdir(mode=0o700)

                seen_cmds: list[list[str]] = []
                real_run = subprocess.run

                def _spy(cmd: list[str], _r=real_run, _s=seen_cmds, **kw: Any) -> subprocess.CompletedProcess[str]:
                    _s.append(list(cmd))
                    return _r(cmd, **kw)

                with mock.patch.object(worker.subprocess, "run", side_effect=_spy):
                    with mgr.checkout("acme/corrupt", pr_number=21, head_sha=sha, worktree_root=root) as wt:
                        self.assertEqual((wt / "hello.txt").read_text(encoding="utf-8").strip(), "hello worker")
                self.assertTrue(any("clone" in c for c in seen_cmds))
                self.assertNotEqual((mirror / "description").read_text(encoding="utf-8"), "corrupt-sentinel\n")
                self.assertFalse(stale.exists())
                self.assertTrue(other_active.is_dir())
                self.assertTrue(mgr._is_valid_bare_mirror(mirror, rem_fn=lambda: 30.0))

    def test_unrelated_dir_symlinks_traversal_and_expired_validation_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mirrors_dir, outside = root / "mirrors", root / "outside"
            mirrors_dir.mkdir(mode=0o700)
            outside.mkdir(mode=0o700)
            (outside / "keep.txt").write_text("important\n", encoding="utf-8")
            remote, sha = _create_remote_bare_repo(root, pr_number=22)
            mgr = worker.BareMirrorManager(mirrors_dir, url_builder=lambda _r: remote.as_uri())

            # Unrelated directories (including those with git-like subdir names like logs/) must never be deleted.
            for slug, rel in (("acme/unrelated", "user_data.txt"), ("acme/logsdir", "logs/app.log")):
                unrelated = mgr.mirror_path(slug)
                (unrelated / rel).parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                (unrelated / rel).write_text("do not delete\n", encoding="utf-8")
                with self.assertRaisesRegex(worker.WorkerError, "non-mirror directory"):
                    with mgr.checkout(slug, pr_number=22, head_sha=sha, worktree_root=root):
                        pass
                self.assertTrue((unrelated / rel).exists())

            # Invalid mirror with an active worktree must not be deleted out from under sibling jobs.
            active_mirror = mgr.mirror_path("acme/active")
            with mgr.checkout("acme/active", pr_number=22, head_sha=sha, worktree_root=root):
                (active_mirror / "HEAD").write_text("broken-head\n", encoding="utf-8")
                with self.assertRaisesRegex(worker.WorkerError, "active worktrees"):
                    mgr._safe_remove_corrupt_mirror(active_mirror, rem_fn=lambda: 30.0)
                self.assertTrue(active_mirror.is_dir())

            symlink_mirror = mirrors_dir / "acme__sym.git"
            symlink_mirror.symlink_to(outside)
            with self.assertRaisesRegex(worker.WorkerError, "symlink"):
                mgr._remove_mirror_dir(symlink_mirror)
            with self.assertRaisesRegex(worker.WorkerError, "outside mirrors_dir"):
                mgr._remove_mirror_dir(mirrors_dir / ".." / "outside")
            with self.assertRaisesRegex(worker.WorkerError, "outside mirrors_dir"):
                mgr._remove_mirror_dir(mirrors_dir)

            regular_file = mirrors_dir / "acme__file.git"
            regular_file.write_text("not a dir\n", encoding="utf-8")
            with self.assertRaisesRegex(worker.WorkerError, "not a directory"):
                mgr._remove_mirror_dir(regular_file)
            with self.assertRaisesRegex(worker.WorkerError, "symlink"):
                with mgr.checkout("acme/sym", pr_number=22, head_sha=sha, worktree_root=root):
                    pass
            self.assertTrue((outside / "keep.txt").exists() and regular_file.exists())

            # Expired job deadline stops mirror validation between git steps.
            valid_mirror = mgr.mirror_path("acme/valid")
            _git(root, "clone", "--bare", remote.as_uri(), str(valid_mirror))
            calls = {"n": 0}

            def _expiring_rem() -> float:
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise worker.WorkerError("checkout timed out")
                return 5.0

            with self.assertRaisesRegex(worker.WorkerError, "checkout timed out"):
                mgr._is_valid_bare_mirror(valid_mirror, rem_fn=_expiring_rem)


if __name__ == "__main__":
    unittest.main()
