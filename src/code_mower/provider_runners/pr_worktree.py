"""Shared PR fetch and worktree helpers for provider audit runners."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Sequence

from .git import local_head_sha, run_git

_SHA40_RE = re.compile(r"[0-9a-fA-F]{40}")
_SAFE_BRANCH_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9/_.-]*")
_UNSAFE_BRANCH_CHAR_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


def is_safe_branch_ref(ref_name: object) -> bool:
    """Return True when ``ref_name`` is a valid, non-HEAD Git branch name."""

    if not isinstance(ref_name, str) or not ref_name or len(ref_name) > 200 or ref_name != ref_name.strip():
        return False
    if (
        ref_name == "HEAD"
        or ref_name.startswith(("-", "/"))
        or ref_name.endswith(("/", "."))
        or _UNSAFE_BRANCH_CHAR_RE.search(ref_name) is not None
        or any(bad in ref_name for bad in ("..", "//", "@{"))
        or _SHA40_RE.fullmatch(ref_name) is not None
        or ref_name.lower().startswith(("refs/", "pull/"))
    ):
        return False
    return all(part and not part.startswith(".") and not part.endswith(".lock") for part in ref_name.split("/"))


def ensure_pr_base_commit(
    repo_path: Path,
    pr_meta: Mapping[str, Any],
    *,
    remote: str = "origin",
) -> None:
    """Ensure ``pr_meta['base']['sha']`` is present locally when it differs from ``--base-ref``."""

    base = pr_meta.get("base") if isinstance(pr_meta, Mapping) else None
    if not isinstance(base, Mapping):
        return
    base_sha = base.get("sha")
    if not isinstance(base_sha, str) or not _SHA40_RE.fullmatch(base_sha.strip()):
        return
    base_sha = base_sha.strip()
    if run_git(repo_path, ["cat-file", "-e", f"{base_sha}^{{commit}}"], check=False).returncode == 0:
        return
    base_ref = base.get("ref")
    if isinstance(base_ref, str):
        ref_name = base_ref.strip()
        if (
            0 < len(ref_name) <= 200
            and _SAFE_BRANCH_REF_RE.fullmatch(ref_name)
            and not any(bad in ref_name for bad in ("..", "//", "@{"))
            and not ref_name.endswith(("/", ".lock"))
        ):
            run_git(
                repo_path,
                ["fetch", "--no-tags", remote, f"+refs/heads/{ref_name}:refs/remotes/{remote}/{ref_name}"],
                check=False,
            )
            if run_git(repo_path, ["cat-file", "-e", f"{base_sha}^{{commit}}"], check=False).returncode == 0:
                return
    run_git(repo_path, ["fetch", "--no-tags", remote, base_sha], check=False)


class FetchedHeadMismatch(RuntimeError):
    """Raised when a freshly fetched PR head differs from the expected SHA."""

    def __init__(self, expected_sha: str, actual_sha: str) -> None:
        self.expected_sha = expected_sha
        self.actual_sha = actual_sha
        super().__init__(
            f"fetched PR head {actual_sha} does not match expected {expected_sha}"
        )


def run_git_text(
    repo_path: Path,
    args: Sequence[str],
    *,
    timeout: int = 60,
) -> str:
    """Run ``git`` in ``repo_path`` and return stdout text."""

    return run_git(repo_path, args, timeout=timeout).stdout


def _base_ref_target(base_ref: str, *, remote: str = "origin") -> tuple[str | None, str, str, bool]:
    """Map ``base_ref`` to ``(remote_branch, local_ref, fetch_refspec, temporary)``."""

    remote_tracking_prefix = f"refs/remotes/{remote}/"
    if base_ref.startswith(remote_tracking_prefix):
        remote_branch = base_ref[len(remote_tracking_prefix) :]
        return remote_branch, base_ref, f"+{remote_branch}:{base_ref}", False
    if base_ref.startswith(f"{remote}/"):
        remote_branch = base_ref[len(f"{remote}/") :]
        local_ref = f"refs/remotes/{remote}/{remote_branch}"
        return remote_branch, local_ref, f"+{remote_branch}:{local_ref}", False
    if base_ref.startswith("refs/heads/"):
        remote_branch = base_ref[len("refs/heads/") :]
        local_ref = f"refs/remotes/{remote}/{remote_branch}"
        return remote_branch, local_ref, f"+{base_ref}:{local_ref}", False
    if "/" not in base_ref:
        local_ref = f"refs/remotes/{remote}/{base_ref}"
        return base_ref, local_ref, f"+{base_ref}:{local_ref}", False
    local_ref = f"refs/code-mower/base/{os.getpid()}-{secrets.token_hex(8)}"
    fetch_refspec = f"+{base_ref}:{local_ref}"
    return None, local_ref, fetch_refspec, True


def _local_base_ref_matching_sha(
    repo_path: Path,
    remote_branch: str | None,
    local_ref: str,
    expected_base_sha: str | None,
    expected_base_ref: str | None,
    *,
    revalidate_base_sha: Callable[[], str | None] | None = None,
) -> str | None:
    """Return local commit SHA when ``local_ref`` already resolves to ``expected_base_sha``."""

    if not isinstance(expected_base_sha, str) or remote_branch in (None, "", "HEAD"):
        return None
    normalized = expected_base_sha.strip()
    if not _SHA40_RE.fullmatch(normalized):
        return None
    if expected_base_ref is not None and (
        not isinstance(expected_base_ref, str) or remote_branch != expected_base_ref.strip()
    ):
        return None
    completed = run_git(repo_path, ["rev-parse", "--verify", f"{local_ref}^{{commit}}"], check=False)
    if completed.returncode != 0:
        return None
    resolved = completed.stdout.strip()
    if resolved.lower() != normalized.lower():
        return None
    if revalidate_base_sha is not None:
        try:
            fresh_sha = revalidate_base_sha()
        except Exception:  # noqa: BLE001 - revalidation failure must fall back to git fetch.
            return None
        if (
            not isinstance(fresh_sha, str)
            or not _SHA40_RE.fullmatch(fresh_sha.strip())
            or fresh_sha.strip().lower() != resolved.lower()
        ):
            return None
    return resolved


def _local_commit_sha(repo_path: Path, ref_or_sha: str) -> str | None:
    """Return normalized 40-hex SHA when ``ref_or_sha`` is already a local commit object."""

    if not isinstance(ref_or_sha, str):
        return None
    norm = ref_or_sha.strip().lower()
    if not _SHA40_RE.fullmatch(norm):
        return None
    completed = run_git(repo_path, ["cat-file", "-t", norm], check=False)
    if completed.returncode == 0 and completed.stdout.strip() == "commit":
        return norm
    return None


def _verified_local_base_sha(
    repo_path: Path,
    base_ref: str,
    *,
    expected_base_sha: str | None,
    revalidate_base_sha: Callable[[], str | None] | None = None,
) -> str | None:
    """Return local 40-hex commit SHA when compatible with ``expected_base_sha`` and live target, raising on drift."""

    pinned = _local_commit_sha(repo_path, base_ref)
    if pinned is None:
        return None
    authoritative = pinned
    if revalidate_base_sha is not None:
        fresh_sha = revalidate_base_sha()
        if not isinstance(fresh_sha, str) or not _SHA40_RE.fullmatch(fresh_sha.strip()):
            raise ValueError("GitHub base branch head SHA unavailable")
        authoritative = fresh_sha.strip().lower()
    if expected_base_sha is not None:
        if not verify_base_sha_is_ancestor(
            repo_path,
            expected_base_sha,
            pinned,
            authoritative_base_sha=authoritative,
        ):
            raise ValueError(
                f"verified base revision {pinned} does not match live target or PR base SHA {expected_base_sha}"
            )
    elif authoritative != pinned:
        raise ValueError(
            f"verified base revision {pinned} does not match live base branch head {authoritative}"
        )
    return pinned


def fetch_base_ref(
    repo_path: Path,
    base_ref: str,
    *,
    remote: str = "origin",
    expected_base_sha: str | None = None,
    expected_base_ref: str | None = None,
    revalidate_base_sha: Callable[[], str | None] | None = None,
    allow_verified_local_sha: bool = False,
) -> str | None:
    """Refresh ``base_ref`` from ``remote`` unless local tracking ref already matches.

    Only explicit remote-tracking refs (``<remote>/<branch>`` or
    ``refs/remotes/<remote>/<branch>``) are eligible for the skip-fetch fast path
    so bare local branches and ``refs/heads/*`` preserve their existing resolution
    semantics. Immutable 40-hex local commit SHAs are returned directly only when
    ``allow_verified_local_sha=True`` (for callers that already verified the base
    revision against GitHub). Returns the validated immutable commit SHA when the
    remote fetch is skipped so callers can pin it directly without re-reading a
    mutable ref.
    """

    if allow_verified_local_sha:
        pinned = _verified_local_base_sha(
            repo_path,
            base_ref,
            expected_base_sha=expected_base_sha,
            revalidate_base_sha=revalidate_base_sha,
        )
        if pinned is not None:
            return pinned
    remote_tracking_prefix = f"refs/remotes/{remote}/"
    is_explicit_remote_tracking = base_ref.startswith(
        (f"{remote}/", remote_tracking_prefix)
    )
    if is_explicit_remote_tracking:
        remote_branch, local_ref, _refspec, temporary_ref = _base_ref_target(
            base_ref, remote=remote
        )
        if not temporary_ref:
            matched = _local_base_ref_matching_sha(
                repo_path,
                remote_branch,
                local_ref,
                expected_base_sha,
                expected_base_ref,
                revalidate_base_sha=revalidate_base_sha,
            )
            if matched is not None:
                return matched
    if base_ref.startswith(remote_tracking_prefix):
        branch_name = base_ref[len(remote_tracking_prefix) :]
        refspec = "HEAD" if branch_name == "HEAD" else f"+refs/heads/{branch_name}:{base_ref}"
        run_git(repo_path, ["fetch", remote, refspec])
        return None
    if "/" in base_ref and base_ref.startswith(f"{remote}/"):
        branch_name = base_ref[len(f"{remote}/") :]
        refspec = (
            "HEAD"
            if branch_name == "HEAD"
            else f"+refs/heads/{branch_name}:refs/remotes/{remote}/{branch_name}"
        )
        run_git(repo_path, ["fetch", remote, refspec])
        return None
    run_git(repo_path, ["fetch", remote, base_ref])
    return None


def fetch_base_ref_sha(
    repo_path: Path,
    base_ref: str,
    *,
    remote: str = "origin",
    expected_base_sha: str | None = None,
    expected_base_ref: str | None = None,
    revalidate_base_sha: Callable[[], str | None] | None = None,
    allow_verified_local_sha: bool = False,
) -> str:
    """Fetch ``base_ref`` and return the resolved commit SHA.

    Skips remote ``git fetch`` when ``expected_base_sha`` matches the local
    remote-tracking ref commit (and ``expected_base_ref`` / live
    ``revalidate_base_sha`` if provided), or when ``allow_verified_local_sha=True``
    and ``base_ref`` is already a local 40-hex commit SHA.
    """

    if allow_verified_local_sha:
        pinned = _verified_local_base_sha(
            repo_path,
            base_ref,
            expected_base_sha=expected_base_sha,
            revalidate_base_sha=revalidate_base_sha,
        )
        if pinned is not None:
            return pinned
    remote_branch, local_ref, fetch_refspec, temporary_ref = _base_ref_target(
        base_ref, remote=remote
    )
    if not temporary_ref:
        matched = _local_base_ref_matching_sha(
            repo_path,
            remote_branch,
            local_ref,
            expected_base_sha,
            expected_base_ref,
            revalidate_base_sha=revalidate_base_sha,
        )
        if matched is not None:
            return matched
    try:
        run_git(repo_path, ["fetch", remote, fetch_refspec])
        return run_git_text(repo_path, ["rev-parse", "--verify", f"{local_ref}^{{commit}}"]).strip()
    finally:
        if temporary_ref:
            run_git(repo_path, ["update-ref", "-d", local_ref], check=False)


def verify_base_sha_is_ancestor(
    repo_path: Path,
    expected_base_sha: str,
    fetched_base_sha: str,
    *,
    authoritative_base_sha: str | None,
) -> bool:
    """Return True when ``fetched_base_sha`` matches ``authoritative_base_sha`` and equals or descends from ``expected_base_sha``.

    ``authoritative_base_sha`` is always required and must be a valid 40-hex SHA
    matching ``fetched_base_sha``, and ``fetched_base_sha`` must be a valid local
    commit object before either an exact match or an ancestor match can succeed.
    When the base branch has advanced past the PR's recorded ``base.sha``,
    ``expected_base_sha`` must also be a valid local commit and an ancestor of
    ``fetched_base_sha``. Unavailable live branch SHAs, stale local mirrors,
    unconfirmed descendants, force-pushed/diverged bases, non-commit objects, or
    unknown SHAs fail closed.
    """

    if (
        not isinstance(expected_base_sha, str)
        or not isinstance(fetched_base_sha, str)
        or not isinstance(authoritative_base_sha, str)
    ):
        return False
    norm_expected = expected_base_sha.strip().lower()
    norm_fetched = fetched_base_sha.strip().lower()
    norm_auth = authoritative_base_sha.strip().lower()
    if (
        not _SHA40_RE.fullmatch(norm_expected)
        or not _SHA40_RE.fullmatch(norm_fetched)
        or not _SHA40_RE.fullmatch(norm_auth)
        or norm_fetched != norm_auth
    ):
        return False
    try:
        fetched_type = run_git(repo_path, ["cat-file", "-t", norm_fetched], check=False)
        if fetched_type.returncode != 0 or fetched_type.stdout.strip() != "commit":
            return False
        if norm_fetched == norm_expected:
            return True
        expected_type = run_git(repo_path, ["cat-file", "-t", norm_expected], check=False)
        if expected_type.returncode != 0 or expected_type.stdout.strip() != "commit":
            return False
        ancestor = run_git(
            repo_path,
            ["merge-base", "--is-ancestor", norm_expected, norm_fetched],
            check=False,
        )
        return ancestor.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def fetch_pr_head(repo_path: Path, pr_number: int, *, remote: str = "origin") -> None:
    """Ensure ``pull/<pr_number>/head`` is locally available."""

    run_git(repo_path, ["fetch", remote, f"pull/{pr_number}/head"])


def local_checkout_matches_head(repo_path: Path, expected_head_sha: str) -> bool:
    """Return whether ``repo_path`` is already checked out at ``expected_head_sha``."""

    return local_head_sha(repo_path).lower() == expected_head_sha.lower()


def fetch_pr_head_unless_local_matches(
    repo_path: Path,
    pr_number: int,
    *,
    expected_head_sha: str,
    remote: str = "origin",
) -> str:
    """Fetch ``pull/<pr_number>/head`` unless the checkout is already at the head."""

    if local_checkout_matches_head(repo_path, expected_head_sha):
        return expected_head_sha
    fetch_pr_head(repo_path, pr_number, remote=remote)
    return run_git_text(repo_path, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"]).strip()


def fetch_pr_head_sha(repo_path: Path, pr_number: int, *, remote: str = "origin") -> str:
    """Fetch a PR head into a temporary ref and return its commit SHA."""

    local_ref = (
        f"refs/code-mower/pr/{pr_number}/{os.getpid()}-{secrets.token_hex(8)}"
    )
    try:
        run_git(repo_path, ["fetch", remote, f"+pull/{pr_number}/head:{local_ref}"])
        return run_git_text(
            repo_path,
            ["rev-parse", "--verify", f"{local_ref}^{{commit}}"],
        ).strip()
    finally:
        run_git(repo_path, ["update-ref", "-d", local_ref], check=False)


def fetch_pr_head_sha_unless_local_matches(
    repo_path: Path,
    pr_number: int,
    *,
    expected_head_sha: str,
    remote: str = "origin",
) -> str:
    """Resolve the PR head, skipping remote fetch when local HEAD is already exact."""

    if local_checkout_matches_head(repo_path, expected_head_sha):
        return expected_head_sha
    return fetch_pr_head_sha(repo_path, pr_number, remote=remote)


def fetch_pr_head_sha_or_raise(
    repo_path: Path,
    pr_number: int,
    *,
    expected_head_sha: str,
    remote: str = "origin",
) -> str:
    """Fetch a PR head and raise if it moved from ``expected_head_sha``."""

    fetched_head_sha = fetch_pr_head_sha(repo_path, pr_number, remote=remote)
    if fetched_head_sha.lower() != expected_head_sha.lower():
        raise FetchedHeadMismatch(expected_head_sha, fetched_head_sha)
    return fetched_head_sha


def create_temp_worktree(
    repo_path: Path,
    head_sha: str,
    *,
    prefix: str = "code-mower-audit-",
) -> Path:
    """Create a detached worktree for ``head_sha`` and return its path."""

    tmp_root = Path(tempfile.mkdtemp(prefix=prefix))
    worktree_path = tmp_root / "wt"
    try:
        run_git(repo_path, ["worktree", "add", "--detach", str(worktree_path), head_sha])
    except Exception:
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise
    return worktree_path


def remove_worktree(repo_path: Path, worktree_path: Path) -> None:
    """Best-effort remove of a temporary provider worktree."""

    try:
        run_git(
            repo_path,
            ["worktree", "remove", "--force", str(worktree_path)],
            check=False,
        )
    except Exception:  # noqa: BLE001 - cleanup must not mask audit failures.
        pass
    try:
        worktree_path.parent.rmdir()
    except Exception:  # noqa: BLE001 - temp parent may already be gone.
        pass
