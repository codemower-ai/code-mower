import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from code_mower.provider_runners.github_pr import fetch_branch_head_sha
from code_mower.provider_runners.pr_worktree import (
    FetchedHeadMismatch,
    create_temp_worktree,
    fetch_base_ref,
    fetch_base_ref_sha,
    fetch_pr_head,
    fetch_pr_head_sha,
    fetch_pr_head_sha_or_raise,
    fetch_pr_head_sha_unless_local_matches,
    fetch_pr_head_unless_local_matches,
    is_safe_branch_ref,
    remove_worktree,
    run_git_text,
    verify_base_sha_is_ancestor,
)


class ProviderRunnersPrWorktreeTests(unittest.TestCase):
    def _make_remote_and_checkout(self) -> tuple[Path, Path, str, str]:
        root = Path(tempfile.mkdtemp(prefix="code-mower-pr-worktree-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        remote = root / "remote.git"
        checkout = root / "checkout"
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(checkout)], check=True)
        subprocess.run(
            ["git", "config", "user.name", "Code Mower Test"],
            cwd=checkout,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.email", "code-mower-test@example.com"],
            cwd=checkout,
            check=True,
        )
        subprocess.run(["git", "config", "commit.gpgSign", "false"], cwd=checkout, check=True)

        (checkout / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=checkout, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=checkout, check=True)
        subprocess.run(["git", "branch", "-M", "main"], cwd=checkout, check=True)
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=checkout, check=True)
        base_sha = run_git_text(checkout, ["rev-parse", "HEAD"]).strip()

        subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=checkout, check=True)
        (checkout / "README.md").write_text("base\nfeature\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=checkout, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feature"], cwd=checkout, check=True)
        pr_sha = run_git_text(checkout, ["rev-parse", "HEAD"]).strip()
        subprocess.run(
            ["git", "push", "-q", "origin", "HEAD:refs/pull/7/head"],
            cwd=checkout,
            check=True,
        )

        return remote, checkout, base_sha, pr_sha

    def test_fetch_base_ref_sha_resolves_remote_branch(self) -> None:
        _remote, checkout, base_sha, _pr_sha = self._make_remote_and_checkout()

        fetched_base = fetch_base_ref_sha(checkout, "origin/main")

        self.assertEqual(fetched_base, base_sha)

    def test_fetch_base_ref_sha_skips_remote_fetch_when_local_matches(self) -> None:
        _remote, checkout, base_sha, _pr_sha = self._make_remote_and_checkout()
        subprocess.run(
            ["git", "remote", "set-url", "origin", str(checkout.parent / "missing.git")],
            cwd=checkout,
            check=True,
        )

        for ref in ("origin/main", "main", "refs/heads/main"):
            with self.subTest(ref=ref):
                self.assertEqual(
                    fetch_base_ref_sha(
                        checkout, ref, expected_base_sha=base_sha.upper(), expected_base_ref="main"
                    ),
                    base_sha,
                )
        # Legacy fetch_base_ref skips ONLY for explicit remote-tracking refs; bare
        # local branch names and refs/heads/* fall through to remote fetch.
        for remote_ref in ("origin/main", "refs/remotes/origin/main"):
            with self.subTest(remote_ref=remote_ref):
                self.assertEqual(
                    fetch_base_ref(
                        checkout, remote_ref, expected_base_sha=base_sha, expected_base_ref="main"
                    ),
                    base_sha,
                )
        for non_tracking_ref in ("main", "refs/heads/main"):
            with self.subTest(non_tracking_ref=non_tracking_ref):
                with self.assertRaises(subprocess.CalledProcessError):
                    fetch_base_ref(
                        checkout,
                        non_tracking_ref,
                        expected_base_sha=base_sha,
                        expected_base_ref="main",
                    )

    def test_fetch_base_ref_sha_fetches_when_stale_missing_or_mismatched_ref(self) -> None:
        _remote, checkout, base_sha, pr_sha = self._make_remote_and_checkout()
        # Advance remote main while local refs/remotes/origin/main remains at old base_sha.
        subprocess.run(["git", "checkout", "-q", "main"], cwd=checkout, check=True)
        (checkout / "README.md").write_text("base\nupdated\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=checkout, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "advance main"], cwd=checkout, check=True)
        new_base_sha = run_git_text(checkout, ["rev-parse", "HEAD"]).strip()
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=checkout, check=True)
        # Reset local tracking ref back to stale base_sha -> must fetch new_base_sha.
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", base_sha], cwd=checkout, check=True
        )
        self.assertEqual(
            fetch_base_ref_sha(checkout, "origin/main", expected_base_sha=new_base_sha),
            new_base_sha,
        )
        # Delete local tracking ref completely -> must fetch new_base_sha.
        subprocess.run(
            ["git", "update-ref", "-d", "refs/remotes/origin/main"], cwd=checkout, check=True
        )
        self.assertEqual(
            fetch_base_ref_sha(checkout, "origin/main", expected_base_sha=new_base_sha),
            new_base_sha,
        )
        # Mismatched expected_base_ref must NOT skip remote fetch (broken remote fails).
        subprocess.run(
            ["git", "remote", "set-url", "origin", str(checkout.parent / "missing.git")],
            cwd=checkout,
            check=True,
        )
        with self.assertRaises(subprocess.CalledProcessError):
            fetch_base_ref_sha(
                checkout, "origin/main", expected_base_sha=new_base_sha, expected_base_ref="release"
            )
        # Non-40-hex expected_base_sha must NOT skip remote fetch.
        with self.assertRaises(subprocess.CalledProcessError):
            fetch_base_ref_sha(checkout, "origin/main", expected_base_sha=pr_sha[:12])

    def test_fetch_base_ref_revalidates_live_base_before_skipping_fetch(self) -> None:
        _remote, checkout, base_sha, _pr_sha = self._make_remote_and_checkout()
        # Advance upstream main while local refs/remotes/origin/main still equals old base_sha.
        subprocess.run(["git", "checkout", "-q", "main"], cwd=checkout, check=True)
        (checkout / "README.md").write_text("base\nadvanced\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=checkout, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "advance upstream"], cwd=checkout, check=True)
        new_base_sha = run_git_text(checkout, ["rev-parse", "HEAD"]).strip()
        subprocess.run(["git", "push", "-q", "origin", "main"], cwd=checkout, check=True)
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", base_sha], cwd=checkout, check=True
        )

        # Revalidation reports advanced upstream SHA -> must NOT skip git fetch!
        resolved = fetch_base_ref_sha(
            checkout,
            "origin/main",
            expected_base_sha=base_sha,
            expected_base_ref="main",
            revalidate_base_sha=lambda: new_base_sha,
        )
        self.assertEqual(resolved, new_base_sha)

        # Reset local tracking ref to stale base_sha with no default remote fetch refspec
        # and verify fallback fetch_base_ref still updates refs/remotes/origin/main explicitly.
        subprocess.run(
            ["git", "config", "--unset-all", "remote.origin.fetch"], cwd=checkout, check=True
        )
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", base_sha], cwd=checkout, check=True
        )
        fetch_base_ref(
            checkout,
            "refs/remotes/origin/main",
            expected_base_sha=base_sha,
            expected_base_ref="main",
            revalidate_base_sha=lambda: (_ for _ in ()).throw(RuntimeError("api down")),
        )
        self.assertEqual(
            run_git_text(checkout, ["rev-parse", "refs/remotes/origin/main"]).strip(),
            new_base_sha,
        )

        # When revalidation confirms unchanged fresh SHA, remote git fetch IS skipped.
        subprocess.run(
            ["git", "remote", "set-url", "origin", str(checkout.parent / "missing.git")],
            cwd=checkout,
            check=True,
        )
        self.assertEqual(
            fetch_base_ref_sha(
                checkout,
                "origin/main",
                expected_base_sha=new_base_sha,
                expected_base_ref="main",
                revalidate_base_sha=lambda: new_base_sha,
            ),
            new_base_sha,
        )
        # Even if another process mutates origin/main during revalidation, fetch_base_ref
        # returns the validated immutable commit SHA so callers do not re-read the mutable ref.
        def mutate_tracking_ref_during_revalidation() -> str:
            subprocess.run(
                ["git", "update-ref", "refs/remotes/origin/main", base_sha],
                cwd=checkout,
                check=True,
            )
            return new_base_sha

        self.assertEqual(
            fetch_base_ref(
                checkout,
                "origin/main",
                expected_base_sha=new_base_sha,
                expected_base_ref="main",
                revalidate_base_sha=mutate_tracking_ref_during_revalidation,
            ),
            new_base_sha,
        )

    def test_fetch_base_ref_preserves_symbolic_origin_head_fetch(self) -> None:
        _remote, checkout, base_sha, _pr_sha = self._make_remote_and_checkout()
        subprocess.run(
            ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
            cwd=checkout,
            check=True,
        )
        calls: list[list[str]] = []

        def fake_run_git(_repo: Path, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(args))
            return subprocess.CompletedProcess(["git", *args], 0, stdout="", stderr="")

        with mock.patch("code_mower.provider_runners.pr_worktree.run_git", side_effect=fake_run_git):
            for ref in ("origin/HEAD", "refs/remotes/origin/HEAD"):
                with self.subTest(ref=ref):
                    calls.clear()
                    self.assertIsNone(
                        fetch_base_ref(
                            checkout, ref, expected_base_sha=base_sha, expected_base_ref="HEAD"
                        )
                    )
                    self.assertEqual(calls, [["fetch", "origin", "HEAD"]])

    def test_fetch_branch_head_sha_validates_response_and_branch_path(self) -> None:
        sha = "a" * 40
        with mock.patch(
            "code_mower.provider_runners.github_pr._gh_request",
            return_value={"ref": "refs/heads/release/v1", "object": {"type": "commit", "sha": sha}},
        ) as mocked:
            self.assertEqual(
                fetch_branch_head_sha("owner/repo", "release/v1", token="tok"),
                sha,
            )
            mocked.assert_called_once_with(
                "GET", "/repos/owner/repo/git/ref/heads/release/v1", token="tok"
            )
        # Reject path traversal, empty token, mismatched ref, or non-commit object.
        self.assertIsNone(fetch_branch_head_sha("owner/repo", "../main", token="tok"))
        self.assertIsNone(fetch_branch_head_sha("owner/repo", "main", token=""))
        with mock.patch(
            "code_mower.provider_runners.github_pr._gh_request",
            return_value={"ref": "refs/heads/main", "object": {"type": "tag", "sha": sha}},
        ):
            self.assertIsNone(fetch_branch_head_sha("owner/repo", "main", token="tok"))

    def test_fetch_pr_head_sha_resolves_pull_ref(self) -> None:
        _remote, checkout, _base_sha, pr_sha = self._make_remote_and_checkout()

        fetched_head = fetch_pr_head_sha(checkout, 7)

        self.assertEqual(fetched_head, pr_sha)

    def test_fetch_pr_head_sha_or_raise_rejects_moved_head(self) -> None:
        _remote, checkout, _base_sha, pr_sha = self._make_remote_and_checkout()

        with self.assertRaises(FetchedHeadMismatch) as raised:
            fetch_pr_head_sha_or_raise(
                checkout,
                7,
                expected_head_sha="0" * 40,
            )

        self.assertEqual(raised.exception.expected_sha, "0" * 40)
        self.assertEqual(raised.exception.actual_sha, pr_sha)

    def test_fetch_pr_head_sha_unless_local_matches_skips_remote_fetch(self) -> None:
        _remote, checkout, _base_sha, pr_sha = self._make_remote_and_checkout()
        subprocess.run(
            [
                "git",
                "remote",
                "set-url",
                "origin",
                str(checkout.parent / "missing.git"),
            ],
            cwd=checkout,
            check=True,
        )

        fetched_head = fetch_pr_head_sha_unless_local_matches(
            checkout,
            7,
            expected_head_sha=pr_sha,
        )

        self.assertEqual(fetched_head, pr_sha)

    def test_fetch_pr_head_unless_local_matches_skips_legacy_fetch(self) -> None:
        _remote, checkout, _base_sha, pr_sha = self._make_remote_and_checkout()
        subprocess.run(
            [
                "git",
                "remote",
                "set-url",
                "origin",
                str(checkout.parent / "missing.git"),
            ],
            cwd=checkout,
            check=True,
        )

        fetched_head = fetch_pr_head_unless_local_matches(
            checkout,
            7,
            expected_head_sha=pr_sha,
        )

        self.assertEqual(fetched_head, pr_sha)

    def test_fetch_pr_head_sha_unless_local_matches_fetches_mismatch(self) -> None:
        _remote, checkout, _base_sha, pr_sha = self._make_remote_and_checkout()
        subprocess.run(["git", "checkout", "-q", "main"], cwd=checkout, check=True)

        fetched_head = fetch_pr_head_sha_unless_local_matches(
            checkout,
            7,
            expected_head_sha=pr_sha,
        )

        self.assertEqual(fetched_head, pr_sha)

    def test_fetch_helpers_keep_legacy_fetch_api_available(self) -> None:
        _remote, checkout, _base_sha, _pr_sha = self._make_remote_and_checkout()

        fetch_base_ref(checkout, "origin/main")
        fetch_pr_head(checkout, 7)

        self.assertEqual(
            run_git_text(checkout, ["rev-parse", "--verify", "FETCH_HEAD"]).strip(),
            fetch_pr_head_sha(checkout, 7),
        )

    def test_temp_worktree_create_and_remove(self) -> None:
        _remote, checkout, _base_sha, pr_sha = self._make_remote_and_checkout()

        worktree_path = create_temp_worktree(checkout, pr_sha, prefix="code-mower-test-")
        self.addCleanup(shutil.rmtree, worktree_path.parent, ignore_errors=True)

        self.assertTrue((worktree_path / "README.md").exists())
        self.assertEqual(run_git_text(worktree_path, ["rev-parse", "HEAD"]).strip(), pr_sha)

        parent = worktree_path.parent
        remove_worktree(checkout, worktree_path)

        self.assertFalse(worktree_path.exists())
        self.assertFalse(parent.exists())

    def test_verify_base_sha_is_ancestor_accepts_exact_and_ancestor_and_fails_closed(self) -> None:
        _remote, checkout, base_sha, pr_sha = self._make_remote_and_checkout()
        subprocess.run(["git", "checkout", "-q", "main"], cwd=checkout, check=True)
        (checkout / "README.md").write_text("base\nmain-advanced\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=checkout, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "advance main"], cwd=checkout, check=True)
        new_base_sha = run_git_text(checkout, ["rev-parse", "HEAD"]).strip()
        tree_sha = run_git_text(checkout, ["rev-parse", f"{base_sha}^{{tree}}"]).strip()
        subprocess.run(["git", "tag", "-a", "v-ann", "-m", "annotated tag", base_sha], cwd=checkout, check=True)
        tag_sha = run_git_text(checkout, ["rev-parse", "refs/tags/v-ann"]).strip()

        # Exact match (case-insensitive) and confirmed strict ancestor both pass when authoritative_base_sha matches.
        self.assertTrue(verify_base_sha_is_ancestor(checkout, base_sha.upper(), base_sha, authoritative_base_sha=base_sha))
        self.assertTrue(verify_base_sha_is_ancestor(checkout, base_sha, new_base_sha, authoritative_base_sha=new_base_sha))
        # Exact SHA matches STILL fail closed if the object is missing or not a commit (tree/tag).
        for non_commit in ("f" * 40, tree_sha, tag_sha):
            with self.subTest(exact_non_commit=non_commit):
                self.assertFalse(verify_base_sha_is_ancestor(checkout, non_commit, non_commit, authoritative_base_sha=non_commit))
        # Exact match and descendant both fail closed when authoritative GitHub confirmation is unavailable/mismatched.
        for bad_auth in (None, "", "not-a-sha", new_base_sha):
            with self.subTest(exact_bad_auth=bad_auth):
                self.assertFalse(verify_base_sha_is_ancestor(checkout, base_sha, base_sha, authoritative_base_sha=bad_auth))
        for bad_auth in (None, "", base_sha):
            with self.subTest(descendant_bad_auth=bad_auth):
                self.assertFalse(verify_base_sha_is_ancestor(checkout, base_sha, new_base_sha, authoritative_base_sha=bad_auth))
        # Local 40-hex commit SHAs must NOT skip remote fetch by default (unverified callers fail closed on unreachable remote),
        # and stay pinned only when allow_verified_local_sha=True is explicitly opted in.
        subprocess.run(["git", "remote", "set-url", "origin", str(checkout.parent / "missing.git")], cwd=checkout, check=True)
        with self.assertRaises(subprocess.CalledProcessError):
            fetch_base_ref(checkout, new_base_sha, expected_base_sha=base_sha, expected_base_ref="main")
        with self.assertRaises(subprocess.CalledProcessError):
            fetch_base_ref_sha(checkout, new_base_sha, expected_base_sha=base_sha, expected_base_ref="main")
        self.assertEqual(fetch_base_ref(checkout, new_base_sha, expected_base_sha=base_sha, expected_base_ref="main", revalidate_base_sha=lambda: new_base_sha, allow_verified_local_sha=True), new_base_sha)
        self.assertEqual(fetch_base_ref_sha(checkout, new_base_sha, expected_base_sha=base_sha, expected_base_ref="main", revalidate_base_sha=lambda: new_base_sha, allow_verified_local_sha=True), new_base_sha)
        # Missing or non-commit pinned SHA with allow_verified_local_sha=True fails closed with ValueError without falling back to git fetch!
        for missing_pin in ("a" * 40, tree_sha, tag_sha, "origin/main"):
            with self.subTest(missing_pin=missing_pin):
                with self.assertRaisesRegex(ValueError, "not a valid local commit"):
                    fetch_base_ref(checkout, missing_pin, expected_base_sha=base_sha, expected_base_ref="main", revalidate_base_sha=lambda: new_base_sha, allow_verified_local_sha=True)
                with self.assertRaisesRegex(ValueError, "not a valid local commit"):
                    fetch_base_ref_sha(checkout, missing_pin, expected_base_sha=base_sha, expected_base_ref="main", revalidate_base_sha=lambda: new_base_sha, allow_verified_local_sha=True)
        # Revalidation reporting a moved target branch or unavailable SHA fails closed even with allow_verified_local_sha=True!
        for bad_live in (base_sha, pr_sha, None, ""):
            with self.subTest(bad_live=bad_live):
                with self.assertRaises(ValueError):
                    fetch_base_ref(checkout, new_base_sha, expected_base_sha=base_sha, expected_base_ref="main", revalidate_base_sha=lambda v=bad_live: v, allow_verified_local_sha=True)
                with self.assertRaises(ValueError):
                    fetch_base_ref_sha(checkout, new_base_sha, expected_base_sha=base_sha, expected_base_ref="main", revalidate_base_sha=lambda v=bad_live: v, allow_verified_local_sha=True)
        # Even with allow_verified_local_sha=True, a diverged or advanced expected_base_sha fails closed!
        for incompatible_base in (pr_sha, "f" * 40, tree_sha, "not-a-sha"):
            with self.subTest(incompatible_base=incompatible_base):
                with self.assertRaises(ValueError):
                    fetch_base_ref(checkout, new_base_sha, expected_base_sha=incompatible_base, expected_base_ref="main", allow_verified_local_sha=True)
                with self.assertRaises(ValueError):
                    fetch_base_ref_sha(checkout, new_base_sha, expected_base_sha=incompatible_base, expected_base_ref="main", allow_verified_local_sha=True)
        with self.assertRaises(ValueError):
            fetch_base_ref(checkout, base_sha, expected_base_sha=new_base_sha, expected_base_ref="main", allow_verified_local_sha=True)
        with self.assertRaises(ValueError):
            fetch_base_ref_sha(checkout, base_sha, expected_base_sha=new_base_sha, expected_base_ref="main", allow_verified_local_sha=True)
        # Valid Git branch names (including +, @, =, leading _) are accepted; unsafe refs fail closed.
        for valid_ref in ("main", "release/v1.0+hotfix", "_internal", "feat@v2", "release/2026=q4"):
            self.assertTrue(is_safe_branch_ref(valid_ref), valid_ref)
        for bad_ref in ("", "HEAD", "-bad", "../main", "a/.hidden", "a/b.lock", "feat~1", "refs/pull/1/head", base_sha):
            self.assertFalse(is_safe_branch_ref(bad_ref), bad_ref)
        # Stale local base behind PR base SHA, diverged branch, unknown SHA, non-commit objects, and malformed inputs fail closed even when authoritative_base_sha matches fetched.
        for expected, fetched in (
            (new_base_sha, base_sha),
            (pr_sha, new_base_sha),
            ("f" * 40, new_base_sha),
            (base_sha, "e" * 40),
            (tree_sha, new_base_sha),
            (tag_sha, new_base_sha),
            ("--all", new_base_sha),
            (base_sha[:12], new_base_sha),
            ("", new_base_sha),
        ):
            with self.subTest(expected=expected, fetched=fetched):
                self.assertFalse(
                    verify_base_sha_is_ancestor(checkout, expected, fetched, authoritative_base_sha=fetched)
                )


if __name__ == "__main__":
    unittest.main()
