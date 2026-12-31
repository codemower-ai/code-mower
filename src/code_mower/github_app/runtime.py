"""Shared mutable runtime state and lock primitives for GitHub App reconciliation.

Lock ordering invariant:
    Always acquire ``policy_lock`` before ``checkpoint_lock``; NEVER acquire
    ``policy_lock`` while holding ``checkpoint_lock``.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .auth import (
    GitHubAppAuthError,
    GitHubAppRateLimitError,
    InstallationPermissionError,
    InstallationRevokedError,
    MutationsHaltedError,
    RepositoryNotAllowedError,
)
from .client import GitHubAPIError

if TYPE_CHECKING:
    from .policy_parity import RepoPolicy
    from .state_store import GateStateStore

MAX_HEAD_RACE_RETRIES = 3

_FATAL_AUTH_ERRORS = (
    InstallationRevokedError,
    InstallationPermissionError,
    MutationsHaltedError,
    RepositoryNotAllowedError,
)


def _transient_error_label(exc: GitHubAPIError | GitHubAppAuthError) -> str:
    if isinstance(exc, GitHubAPIError):
        return f"HTTP {exc.status}"
    if isinstance(exc, GitHubAppRateLimitError):
        return f"HTTP {exc.http_status}"
    return "auth_unavailable"


@dataclass
class _RefCountedLock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    waiters: int = 0


@dataclass
class ReconcilerRuntime:
    """Shared locks and mutable caches for ``Reconciler`` and its collaborators.

    Strict lock ordering invariant: ``policy_lock`` -> ``checkpoint_lock``
    (never reversed).
    """

    policy_lock: threading.RLock = field(default_factory=threading.RLock)
    checkpoint_lock: threading.RLock = field(default_factory=threading.RLock)
    head_locks_guard: threading.Lock = field(default_factory=threading.Lock)
    head_locks: dict[tuple[str, str], _RefCountedLock] = field(default_factory=dict)
    repo_inventory_locks_guard: threading.Lock = field(default_factory=threading.Lock)
    repo_inventory_locks: dict[str, threading.Lock] = field(default_factory=dict)
    workflow_meta_lock: threading.Lock = field(default_factory=threading.Lock)
    workflow_meta_cache: OrderedDict[
        tuple[str, int], tuple[Mapping[str, Any] | None, float | None]
    ] = field(default_factory=OrderedDict)
    steward_comment_lock: threading.Lock = field(default_factory=threading.Lock)
    steward_comment_inflight: dict[tuple[str, int], float] = field(default_factory=dict)
    worker_heartbeat_lock: threading.Lock = field(default_factory=threading.Lock)
    worker_heartbeat_last_emitted: OrderedDict[tuple[int, str], float] = field(
        default_factory=OrderedDict
    )
    installation_sync_lock: threading.Lock = field(default_factory=threading.Lock)
    synced_wildcard_repos: OrderedDict[tuple[int, int], tuple[str, ...]] = field(
        default_factory=OrderedDict
    )
    state_store: GateStateStore | None = None
    repo_policies: dict[str, RepoPolicy] = field(default_factory=dict)
    pinned_policy_repos: set[str] = field(default_factory=set)
    policy_generations: dict[str, int] = field(default_factory=dict)
    policy_branches: dict[str, str] = field(default_factory=dict)
    policy_cached_at: dict[str, float] = field(default_factory=dict)
    dirty_store_policy_repos: set[str] = field(default_factory=set)
    p2_followup_identity_mismatch_repos: set[str] = field(default_factory=set)
    p2_graduated_claims: OrderedDict[Any, Any] = field(default_factory=OrderedDict)
    pr_poll_freshness: OrderedDict[str, tuple[str, str, str, float]] = field(
        default_factory=OrderedDict
    )
    repo_poll_cursor: int = 0
    open_pulls_cache: dict[str, tuple[str, tuple[Mapping[str, Any], ...]]] = field(
        default_factory=dict
    )

    @contextmanager
    def head_coordination_lock(self, slug: str, head_sha: str) -> Iterator[None]:
        """Acquire a ref-counted per-(repo, head_sha) lock spanning evaluation and publication."""
        key = (slug, head_sha.lower())
        with self.head_locks_guard:
            entry = self.head_locks.get(key)
            if entry is None:
                entry = _RefCountedLock()
                self.head_locks[key] = entry
            entry.waiters += 1
        entry.lock.acquire()
        try:
            yield
        finally:
            entry.lock.release()
            with self.head_locks_guard:
                entry.waiters -= 1
                if entry.waiters == 0 and self.head_locks.get(key) is entry:
                    del self.head_locks[key]

    def get_repo_inventory_lock(self, slug: str) -> threading.Lock:
        with self.repo_inventory_locks_guard:
            lock = self.repo_inventory_locks.get(slug)
            if lock is None:
                lock = threading.Lock()
                self.repo_inventory_locks[slug] = lock
            return lock


__all__ = [
    "MAX_HEAD_RACE_RETRIES",
    "ReconcilerRuntime",
    "_FATAL_AUTH_ERRORS",
    "_RefCountedLock",
    "_transient_error_label",
]
