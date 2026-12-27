"""Coordination and checkpoint primitives for GitHub App reconciliation."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_DELIVERY_TTL_SECONDS = 86_400
DEFAULT_MAX_DELIVERIES = 10_000


class DeliveryDeduplicator:
    """Bounded TTL cache suppressing exact webhook redeliveries by X-GitHub-Delivery."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_DELIVERIES,
        ttl_seconds: int = DEFAULT_DELIVERY_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, float] = OrderedDict()

    def _evict_expired_locked(self, now: float) -> None:
        cutoff = now - self._ttl_seconds
        while self._seen:
            oldest_key, oldest_ts = next(iter(self._seen.items()))
            if oldest_ts > cutoff:
                break
            self._seen.popitem(last=False)

    def check_and_record(self, delivery_id: str) -> bool:
        """Return True if ``delivery_id`` was already seen within TTL; else record and return False.

        Preserves strict chronological insertion ordering so ``_evict_expired_locked``
        always evicts expired delivery IDs accurately on TTL boundary.
        """

        cleaned = str(delivery_id or "").strip()
        if not cleaned:
            return False
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            if cleaned in self._seen:
                return True
            self._seen[cleaned] = now
            while len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
            return False

    def forget(self, delivery_id: str) -> None:
        """Remove a delivery ID (used when dispatch fails so retries are not dropped)."""

        cleaned = str(delivery_id or "").strip()
        if not cleaned:
            return
        with self._lock:
            self._seen.pop(cleaned, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


EvaluationKey = tuple[str, int, str]
_UNSET = object()


@dataclass
class _LatchSlot:
    dirty: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    last_result: Any = None
    last_error: BaseException | None = None
    active_trigger: Any = None
    has_active_trigger: bool = False
    pending_trigger: Any = None
    has_pending_trigger: bool = False


class EvaluationCoordinator:
    """Serialize evaluations per ``(repo_id, pr_number, head_sha)`` with a fresh-state latch.

    When a second trigger arrives while an evaluation for the same key is
    in-flight (for example a reviewer completion or policy label update on the
    same ``head_sha``), the latch sets ``dirty = True`` so the runner performs
    one fresh re-evaluation immediately after the current pass finishes rather
    than dropping or suppressing the update.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[EvaluationKey, _LatchSlot] = {}
        self._local = threading.local()

    def current_trigger(self, default: Any = None) -> Any:
        """Return the trigger metadata bound to the active pass on this thread."""

        return getattr(self._local, "active_trigger", default)

    def run_with_trigger(
        self,
        key: EvaluationKey,
        fn: Callable[[], Any],
        *,
        trigger: Any,
    ) -> tuple[Any, int, bool]:
        """Run ``fn`` serialized for ``key`` while tracking per-pass trigger metadata."""

        prev = getattr(self._local, "caller_trigger", _UNSET)
        self._local.caller_trigger = trigger
        try:
            return self.run(key, fn)
        finally:
            if prev is _UNSET:
                with suppress(AttributeError):
                    del self._local.caller_trigger
            else:
                self._local.caller_trigger = prev

    def run(
        self,
        key: EvaluationKey,
        fn: Callable[[], Any],
    ) -> tuple[Any, int, bool]:
        """Run ``fn`` serialized for ``key``.

        Returns ``(result, passes_executed, coalesced_into_inflight)``.
        """

        caller_trigger = getattr(self._local, "caller_trigger", _UNSET)
        if caller_trigger is not _UNSET:
            with suppress(AttributeError):
                del self._local.caller_trigger

        with self._lock:
            existing = self._active.get(key)
            if existing is not None:
                existing.dirty = True
                if caller_trigger is not _UNSET:
                    existing.pending_trigger = caller_trigger
                    existing.has_pending_trigger = True
                wait_slot = existing
            else:
                wait_slot = None
                slot = _LatchSlot(
                    active_trigger=None if caller_trigger is _UNSET else caller_trigger,
                    has_active_trigger=caller_trigger is not _UNSET,
                )
                self._active[key] = slot

        if wait_slot is not None:
            wait_slot.done.wait()
            if wait_slot.last_error is not None:
                raise wait_slot.last_error
            return wait_slot.last_result, 0, True

        passes = 0
        prev_active = getattr(self._local, "active_trigger", _UNSET)
        try:
            while True:
                passes += 1
                if slot.has_active_trigger:
                    self._local.active_trigger = slot.active_trigger
                elif hasattr(self._local, "active_trigger"):
                    with suppress(AttributeError):
                        del self._local.active_trigger
                result = fn()
                with self._lock:
                    slot.last_result = result
                    if slot.dirty:
                        slot.dirty = False
                        if slot.has_pending_trigger:
                            slot.active_trigger = slot.pending_trigger
                            slot.has_active_trigger = True
                            slot.pending_trigger = None
                            slot.has_pending_trigger = False
                        else:
                            slot.active_trigger = None
                            slot.has_active_trigger = False
                        continue
                    self._active.pop(key, None)
                    slot.done.set()
                    return result, passes, False
        except BaseException as exc:
            with self._lock:
                slot.last_error = exc
                self._active.pop(key, None)
                slot.done.set()
            raise
        finally:
            if prev_active is _UNSET:
                with suppress(AttributeError):
                    del self._local.active_trigger
            else:
                self._local.active_trigger = prev_active


@dataclass
class ReconciliationCheckpoint:
    """Stateless in-memory reconciliation cursor with optional JSON file persistence.

    Stores metadata-only cursors (ETags, timestamps, latest observed PR head
    SHAs, and last verdict states). Never persists diffs, comments, or tokens.
    """

    etags: dict[str, str] = field(default_factory=dict)
    last_poll_at: dict[str, str] = field(default_factory=dict)
    last_seen_updated_at: dict[str, str] = field(default_factory=dict)
    pr_heads: dict[str, str] = field(default_factory=dict)
    open_prs_by_repo: dict[str, list[int]] = field(default_factory=dict)
    last_verdicts: dict[str, dict[str, str]] = field(default_factory=dict)
    path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "code_mower.githubAppCheckpoint.v1",
            "etags": dict(sorted(self.etags.items())),
            "last_poll_at": dict(sorted(self.last_poll_at.items())),
            "last_seen_updated_at": dict(sorted(self.last_seen_updated_at.items())),
            "pr_heads": dict(sorted(self.pr_heads.items())),
            "open_prs_by_repo": {
                k: sorted(set(v)) for k, v in sorted(self.open_prs_by_repo.items())
            },
            "last_verdicts": dict(sorted(self.last_verdicts.items())),
        }

    @classmethod
    def load(cls, path: Path) -> ReconciliationCheckpoint:
        resolved = Path(path).expanduser()
        checkpoint = cls(path=resolved)
        if not resolved.is_file():
            return checkpoint
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return checkpoint
        for field_name in ("etags", "last_poll_at", "last_seen_updated_at", "pr_heads"):
            mapping = raw.get(field_name)
            if isinstance(mapping, dict):
                setattr(
                    checkpoint,
                    field_name,
                    {str(k): str(v) for k, v in mapping.items() if isinstance(k, str)},
                )
        raw_open_prs = raw.get("open_prs_by_repo")
        if isinstance(raw_open_prs, dict):
            cleaned_open: dict[str, list[int]] = {}
            for repo_key, pr_list in raw_open_prs.items():
                if isinstance(repo_key, str) and isinstance(pr_list, list):
                    nums = sorted(
                        {num for num in pr_list if type(num) is int and num > 0}
                    )
                    cleaned_open[repo_key] = nums
            checkpoint.open_prs_by_repo = cleaned_open
        raw_verdicts = raw.get("last_verdicts")
        if isinstance(raw_verdicts, dict):
            cleaned_verdicts: dict[str, dict[str, str]] = {}
            for key, value in raw_verdicts.items():
                if isinstance(key, str) and isinstance(value, dict):
                    cleaned_verdicts[key] = {
                        str(k): str(v)
                        for k, v in value.items()
                        if k in {"head_sha", "state", "description", "updated_at"}
                    }
            checkpoint.last_verdicts = cleaned_verdicts
        return checkpoint

    def save(self) -> None:
        if self.path is None:
            return
        target = self.path.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".cm-ckpt-", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_path, target)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


__all__ = [
    "DEFAULT_DELIVERY_TTL_SECONDS",
    "DEFAULT_MAX_DELIVERIES",
    "DeliveryDeduplicator",
    "EvaluationCoordinator",
    "EvaluationKey",
    "ReconciliationCheckpoint",
]
