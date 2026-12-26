"""Bounded trailing-edge commit-SHA webhook debouncer."""

from __future__ import annotations

import math
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .dispatcher import DispatchReceipt, ReconciliationTask, TaskDispatchError

DEBOUNCEABLE_EVENTS: frozenset[str] = frozenset({"check_run", "check_suite", "workflow_run", "status"})
_TERMINAL_OR_RERUN_ACTIONS: frozenset[str] = frozenset({"completed", "rerequested"})
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
DEFAULT_WEBHOOK_DEBOUNCE_SECONDS: float = 5.0
MAX_WEBHOOK_DEBOUNCE_SECONDS: float = 10.0
MAX_WEBHOOK_DEBOUNCE_MAX_WAIT_SECONDS: float = 20.0
DEFAULT_MAX_PENDING_DEBOUNCE_KEYS: int = 1024
MAX_DELIVERIES_PER_KEY: int = 256
_MAX_BACKPRESSURE_RETRIES: int = 3


def _default_timer_factory(delay: float, callback: Callable[[], None]) -> threading.Timer:
    timer = threading.Timer(delay, callback)
    timer.daemon = True
    timer.start()
    return timer

def _bounded_float(value: object, lo: float, hi: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or not (lo <= float(value) <= hi):
        raise ValueError(f"{label} must be finite in [{lo:g}, {hi:g}]: {value!r}")
    return float(value)

def validate_webhook_debounce_seconds(value: object) -> float:
    return _bounded_float(value, 0.0, MAX_WEBHOOK_DEBOUNCE_SECONDS, "webhook_debounce_seconds")

def resolve_webhook_debounce_seconds(raw_value: object, *, default: float = DEFAULT_WEBHOOK_DEBOUNCE_SECONDS, allow_blank_default: bool = True) -> float:
    if raw_value is None:
        return validate_webhook_debounce_seconds(default)
    if isinstance(raw_value, str):
        if not (stripped := raw_value.strip()):
            if allow_blank_default:
                return validate_webhook_debounce_seconds(default)
            raise ValueError(f"webhook_debounce_seconds cannot be blank: {raw_value!r}")
        try:
            raw_value = float(stripped)
        except ValueError as exc:
            raise ValueError(f"invalid webhook_debounce_seconds {raw_value!r}") from exc
    return validate_webhook_debounce_seconds(raw_value)

def _cancel(timer: Any) -> None:
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass


@dataclass
class _PendingEntry:
    task: ReconciliationTask
    first_seen: float
    generation: int
    delivery_ids: list[str]
    has_terminal_or_rerun: bool
    timer: Any = None
    retries: int = 0


@dataclass(frozen=True)
class DebounceSubmitResult:
    debounced: bool
    receipt: DispatchReceipt | None = None
    coalesced_count: int = 1


class CommitShaWebhookDebouncer:
    """Trailing-edge debouncer keyed by ``(repo_slug.lower(), head_sha.lower())``."""

    def __init__(
        self, dispatch_fn: Callable[[ReconciliationTask], DispatchReceipt], *,
        debounce_seconds: float = DEFAULT_WEBHOOK_DEBOUNCE_SECONDS, max_wait_seconds: float | None = None,
        max_pending_keys: int = DEFAULT_MAX_PENDING_DEBOUNCE_KEYS, forget_delivery: Callable[[str], None] | None = None,
        on_dispatch_error: Callable[[ReconciliationTask, tuple[str, ...], BaseException], None] | None = None,
        can_buffer: Callable[[int], bool] | None = None,
        clock: Callable[[], float] | None = None, timer_factory: Callable[[float, Callable[[], None]], Any] | None = None,
    ) -> None:
        if not callable(dispatch_fn) or type(max_pending_keys) is not int or max_pending_keys < 1:
            raise ValueError("dispatch_fn must be callable and max_pending_keys >= 1")
        self.debounce_seconds = validate_webhook_debounce_seconds(debounce_seconds)
        default_mw = 0.0 if self.debounce_seconds == 0.0 else min(self.debounce_seconds * 2.0, 15.0)
        self.max_wait_seconds = default_mw if max_wait_seconds is None else _bounded_float(max_wait_seconds, self.debounce_seconds, MAX_WEBHOOK_DEBOUNCE_MAX_WAIT_SECONDS, "max_wait_seconds")
        self._dispatch_fn, self._max_pending_keys, self._forget_delivery, self._on_dispatch_error = dispatch_fn, max_pending_keys, forget_delivery, on_dispatch_error
        self._can_buffer, self._clock, self._timer_factory, self._cond = can_buffer, clock or time.monotonic, timer_factory or _default_timer_factory, threading.Condition()
        self._pending: dict[tuple[str, str], _PendingEntry] = {}
        self._inflight: OrderedDict[str, tuple[str, ...]] = OrderedDict()
        self._next_gen, self._inflight_dispatches, self._closed = 0, 0, False
        self._counts = {"debounced_events": 0, "coalesced_events": 0, "flushed_batches": 0, "overflow_flushes": 0, "dispatch_failures": 0}

    @property
    def pending_count(self) -> int:
        with self._cond:
            return len(self._pending)
    def stats(self) -> dict[str, int | float]:
        with self._cond:
            return {"debounce_seconds": self.debounce_seconds, "max_wait_seconds": self.max_wait_seconds, "pending_keys": len(self._pending), **self._counts}
    @staticmethod
    def is_debounceable(task: ReconciliationTask, event_name: str) -> bool:
        return task.pr_number is None and isinstance(task.head_sha, str) and _SHA40_RE.fullmatch(task.head_sha) is not None and str(event_name or "").strip().lower() in DEBOUNCEABLE_EVENTS
    def _forget_all(self, delivery_ids: tuple[str, ...]) -> None:
        for did in (dict.fromkeys(d for d in delivery_ids if d) if self._forget_delivery is not None else ()):
            try:
                self._forget_delivery(did)
            except Exception:
                pass
    def forget_delivery(self, delivery_id: str) -> None:
        with self._cond:
            grouped = self._inflight.pop(delivery_id, ())
        self._forget_all((*grouped, delivery_id))
    def ack_delivery(self, delivery_id: str | None) -> None:
        if delivery_id:
            with self._cond:
                self._inflight.pop(delivery_id, None)
    def _dec_inflight(self) -> None:
        with self._cond:
            self._inflight_dispatches = max(0, self._inflight_dispatches - 1)
            self._cond.notify_all()
    def _fail_entry(self, task: ReconciliationTask, delivery_ids: tuple[str, ...], exc: BaseException) -> None:
        with self._cond:
            self._counts["dispatch_failures"] += 1
            if task.delivery_id:
                self._inflight.pop(task.delivery_id, None)
        self._forget_all(delivery_ids)
        if self._on_dispatch_error is not None:
            try:
                self._on_dispatch_error(task, delivery_ids, exc)
            except Exception:
                pass
    def _dispatch_entry(self, task: ReconciliationTask, delivery_ids: tuple[str, ...], *, raise_on_error: bool, allow_reject: bool = False) -> DispatchReceipt | None:
        try:
            if task.delivery_id and len(delivery_ids) > 1:
                with self._cond:
                    self._inflight.pop(task.delivery_id, None)
                    self._inflight[task.delivery_id] = delivery_ids
                    while len(self._inflight) > 4096:
                        self._inflight.popitem(last=False)
            receipt = self._dispatch_fn(task)
            if isinstance(receipt, DispatchReceipt) and not receipt.accepted and allow_reject:
                self.ack_delivery(task.delivery_id)
                return receipt
            if not isinstance(receipt, DispatchReceipt) or not receipt.accepted:
                raise TaskDispatchError(f"debounced task rejected (task_id={task.task_id})")
        except BaseException as exc:
            self._fail_entry(task, delivery_ids, exc)
            if raise_on_error or not isinstance(exc, Exception):
                raise
            return None
        with self._cond:
            self._counts["flushed_batches"] += 1
            if receipt.mode != "queued" and task.delivery_id:
                self._inflight.pop(task.delivery_id, None)
        return receipt
    def _schedule_locked(self, key: tuple[str, str], entry: _PendingEntry, delay: float) -> bool:
        self._next_gen += 1
        gen = entry.generation = self._next_gen
        try:
            entry.timer = self._timer_factory(delay, lambda k=key, g=gen: self._on_timer(k, g))
            return True
        except Exception:
            self._pending.pop(key, None)
            return False
    def _on_timer(self, key: tuple[str, str], generation: int) -> None:
        with self._cond:
            entry = self._pending.get(key)
            if entry is None or entry.generation != generation:
                return
            self._pending.pop(key, None)
            self._inflight_dispatches += 1
            task, dids, retries, had_term = entry.task, tuple(entry.delivery_ids), entry.retries, entry.has_terminal_or_rerun
        try:
            receipt = self._dispatch_entry(task, dids, raise_on_error=False, allow_reject=retries < _MAX_BACKPRESSURE_RETRIES)
            if receipt is not None and not receipt.accepted:
                with self._cond:
                    if not self._closed:
                        if (existing := self._pending.get(key)) is not None:
                            existing.delivery_ids = list(dict.fromkeys((*dids, *existing.delivery_ids)))
                            if had_term and not existing.has_terminal_or_rerun:
                                existing.task, existing.has_terminal_or_rerun = task, True
                            return
                        retry_entry = _PendingEntry(task, float(self._clock()), 0, list(dids), had_term, retries=retries + 1)
                        if self._schedule_locked(key, retry_entry, min(1.0, self.debounce_seconds)):
                            self._pending[key] = retry_entry
                            return
                self._fail_entry(task, dids, TaskDispatchError(f"debounced task rejected (task_id={task.task_id})"))
        finally:
            self._dec_inflight()
    def submit(self, task: ReconciliationTask, *, event_name: str) -> DebounceSubmitResult:
        norm_event = str(event_name or "").strip().lower()
        single = (task.delivery_id,) if task.delivery_id else ()
        if not self.is_debounceable(task, norm_event) or self.debounce_seconds <= 0.0:
            receipt = self._dispatch_entry(task, single, raise_on_error=True)
            if task.head_sha:
                self.flush_key(task.repo, task.head_sha)
            return DebounceSubmitResult(False, receipt, 1)
        assert task.head_sha is not None
        key, is_term, now = (task.repo.lower(), task.head_sha.lower()), (norm_event == "status" or task.action in _TERMINAL_OR_RERUN_ACTIONS), float(self._clock())
        old_timer, flush_pair, coalesced = None, None, 1
        with self._cond:
            entry = self._pending.get(key)
            at_cap = entry is None and (len(self._pending) >= self._max_pending_keys or (self._can_buffer is not None and not self._can_buffer(len(self._pending))))
            if self._closed or at_cap:
                if not self._closed:
                    self._counts["overflow_flushes"] += 1
                flush_pair = (task, single)
            else:
                is_new = entry is None
                if is_new:
                    entry = self._pending[key] = _PendingEntry(task, now, 0, [], False)
                    self._counts["debounced_events"] += 1
                else:
                    old_timer = entry.timer
                    self._counts["coalesced_events"] += 1
                if task.delivery_id and task.delivery_id not in entry.delivery_ids:
                    entry.delivery_ids.append(task.delivery_id)
                if is_term or not entry.has_terminal_or_rerun:
                    entry.task, entry.has_terminal_or_rerun = task, entry.has_terminal_or_rerun or is_term
                delay = min(self.debounce_seconds, self.debounce_seconds if is_new else (self.max_wait_seconds - max(0.0, now - entry.first_seen)))
                if delay <= 0.0 or len(entry.delivery_ids) >= MAX_DELIVERIES_PER_KEY or not self._schedule_locked(key, entry, delay):
                    self._pending.pop(key, None)
                    flush_pair = (entry.task, tuple(entry.delivery_ids))
                else:
                    coalesced = len(entry.delivery_ids)
            if flush_pair is not None:
                self._inflight_dispatches += 1
        _cancel(old_timer)
        if flush_pair is None:
            return DebounceSubmitResult(True, None, max(1, coalesced))
        try:
            receipt = self._dispatch_entry(flush_pair[0], flush_pair[1], raise_on_error=True)
        finally:
            self._dec_inflight()
        return DebounceSubmitResult(False, receipt, max(1, len(flush_pair[1])))
    def _pop_and_flush(self, match: Callable[[tuple[str, str]], bool], *, flush: bool = True, mark_closed: bool = False, timeout: float = 5.0) -> int:
        with self._cond:
            if mark_closed:
                self._closed = True
            entries = [self._pending.pop(k) for k in list(self._pending) if match(k)]
            if flush and entries:
                self._inflight_dispatches += 1
        for entry in entries:
            _cancel(entry.timer)
        if not flush:
            for entry in entries:
                self._forget_all(tuple(entry.delivery_ids))
        elif entries:
            try:
                for entry in entries:
                    self._dispatch_entry(entry.task, tuple(entry.delivery_ids), raise_on_error=False)
            finally:
                self._dec_inflight()
        if mark_closed and flush:
            deadline = time.monotonic() + max(0.0, float(timeout))
            with self._cond:
                while self._inflight_dispatches > 0 and (rem := deadline - time.monotonic()) > 0.0:
                    self._cond.wait(timeout=rem)
        return len(entries)
    def flush_key(self, repo: str, head_sha: str | None) -> bool:
        target = (str(repo or "").strip().lower(), str(head_sha or "").strip().lower())
        return bool(head_sha and self._pop_and_flush(lambda k: k == target))
    def flush_repo(self, repo: str) -> int:
        slug = str(repo or "").strip().lower()
        return self._pop_and_flush(lambda k: bool(slug) and k[0] == slug)
    def discard_where(self, match: Callable[[str, str], bool]) -> int:
        return self._pop_and_flush(lambda k: match(k[0], k[1]), flush=False)
    def close(self, *, flush: bool = True, timeout: float = 5.0) -> int:
        return self._pop_and_flush(lambda _: True, flush=flush, mark_closed=True, timeout=timeout)
