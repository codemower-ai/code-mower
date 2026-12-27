"""Pluggable task-dispatch interface for GitHub App reconciliation.

Core stays 100% vendor-neutral (zero GCP/AWS SDK lock-in):
- ``InlineTaskDispatcher`` executes reconciliation tasks synchronously
  in-process (default for OSS, self-hosted, and ``--once`` invocations).
- ``HttpCallbackTaskDispatcher`` dispatches a Cloud Tasks / HTTP queue
  compatible JSON payload to an arbitrary HTTPS worker callback endpoint.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from .auth import GitHubAppAuthError, HttpTransport, default_http_transport, normalize_repo_slug

if TYPE_CHECKING:
    from .audit_dispatch import IdempotentAuditDispatchLedger

RECONCILE_TASK_SCHEMA = "code_mower.githubAppReconcileTask.v1"
_OPTIONAL_TASK_FIELDS = ("installation_id", "lane", "action", "previous_head_sha", "base_ref_changed", "label_name")
_ALLOWED_TASK_FIELDS = frozenset(
    {
        "schema",
        "task_id",
        "repo",
        "repo_id",
        "pr_number",
        "head_sha",
        "source",
        "delivery_id",
        "enqueued_at",
        *_OPTIONAL_TASK_FIELDS,
    }
)


class TaskDispatchError(RuntimeError):
    """Raised when task validation or remote HTTP callback dispatch fails."""


def _utc_iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


@dataclass(frozen=True)
class ReconciliationTask:
    """Closed, metadata-only task payload compatible with Cloud Tasks / HTTP queues."""

    task_id: str
    repo: str
    pr_number: int | None
    head_sha: str | None
    source: str
    enqueued_at: str
    repo_id: int | None = None
    installation_id: int | None = None
    delivery_id: str | None = None
    schema: str = RECONCILE_TASK_SCHEMA
    lane: str = ""
    action: str = ""
    previous_head_sha: str = ""
    base_ref_changed: bool = False
    label_name: str = ""

    def __post_init__(self) -> None:
        if self.schema != RECONCILE_TASK_SCHEMA:
            raise TaskDispatchError(f"unsupported task schema: {self.schema!r}")
        if not str(self.task_id or "").strip():
            raise TaskDispatchError("task_id must be non-empty")
        object.__setattr__(self, "repo", normalize_repo_slug(self.repo))
        if self.pr_number is not None and (type(self.pr_number) is not int or self.pr_number <= 0):
            raise TaskDispatchError("pr_number must be a positive integer or None")
        if self.repo_id is not None and (type(self.repo_id) is not int or self.repo_id <= 0):
            raise TaskDispatchError("repo_id must be a positive integer or None")
        if self.installation_id is not None and (type(self.installation_id) is not int or self.installation_id <= 0):
            raise TaskDispatchError("installation_id must be a positive integer or None")
        if self.source not in {"webhook", "poll"}:
            raise TaskDispatchError(f"invalid task source: {self.source!r}")
        for name in ("lane", "action", "previous_head_sha", "label_name"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TaskDispatchError(f"{name} must be a string")
            object.__setattr__(self, name, value.strip().lower() if name == "previous_head_sha" else value.strip())
        if type(self.base_ref_changed) is not bool:
            raise TaskDispatchError("base_ref_changed must be a boolean")

    @classmethod
    def create(
        cls,
        *,
        repo: str,
        pr_number: int | None,
        head_sha: str | None,
        source: str,
        repo_id: int | None = None,
        installation_id: int | None = None,
        delivery_id: str | None = None,
        now: float | None = None,
        lane: str = "",
        action: str = "",
        previous_head_sha: str = "",
        base_ref_changed: bool = False,
        label_name: str = "",
    ) -> ReconciliationTask:
        ts = time.time() if now is None else float(now)
        slug = normalize_repo_slug(repo)
        material = f"{slug}:{pr_number or ''}:{head_sha or ''}:{source}:{delivery_id or ts}"
        if isinstance(lane, str) and lane.strip():
            material += f":{lane.strip()}"
        task_id = "reconcile-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]
        return cls(
            task_id=task_id,
            repo=slug,
            repo_id=repo_id,
            installation_id=installation_id,
            pr_number=pr_number,
            head_sha=head_sha.lower() if isinstance(head_sha, str) and head_sha else None,
            source=source,
            delivery_id=delivery_id,
            enqueued_at=_utc_iso(ts),
            lane=lane, action=action, previous_head_sha=previous_head_sha,
            base_ref_changed=base_ref_changed, label_name=label_name,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "task_id": self.task_id,
            "repo": self.repo,
            "repo_id": self.repo_id,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "source": self.source,
            "delivery_id": self.delivery_id,
            "enqueued_at": self.enqueued_at,
            **{name: value for name in _OPTIONAL_TASK_FIELDS if (value := getattr(self, name))},
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ReconciliationTask:
        if not isinstance(payload, Mapping):
            raise TaskDispatchError("task payload must be a mapping")
        unexpected = set(payload.keys()) - _ALLOWED_TASK_FIELDS
        if unexpected:
            raise TaskDispatchError(
                f"task payload contains unexpected fields: {sorted(unexpected)}"
            )
        return cls(
            schema=str(payload.get("schema") or ""),
            task_id=str(payload.get("task_id") or ""),
            repo=str(payload.get("repo") or ""),
            repo_id=payload.get("repo_id"),
            pr_number=payload.get("pr_number"),
            head_sha=payload.get("head_sha"),
            source=str(payload.get("source") or ""),
            delivery_id=payload.get("delivery_id"),
            enqueued_at=str(payload.get("enqueued_at") or ""),
            **{name: payload[name] for name in _OPTIONAL_TASK_FIELDS if name in payload},
        )


@dataclass(frozen=True)
class DispatchReceipt:
    """Result of dispatching a reconciliation task."""

    accepted: bool
    mode: str
    task_id: str
    http_status: int | None = None
    result: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "mode": self.mode,
            "task_id": self.task_id,
            "http_status": self.http_status,
        }


class TaskDispatcher(Protocol):
    """Pluggable task-dispatch boundary for webhook and poll reconciliation."""

    def dispatch(self, task: ReconciliationTask) -> DispatchReceipt: ...


class IdempotentAuditDispatcher:
    """Claim each PR head and canonical lane until accepted or released for retry."""

    def __init__(self, sender: TaskDispatcher | Callable[[ReconciliationTask], Any], *,
                 ledger: IdempotentAuditDispatchLedger | None = None) -> None:
        from .audit_dispatch import IdempotentAuditDispatchLedger

        dispatch = getattr(sender, "dispatch", None)
        self._send = dispatch if callable(dispatch) else sender
        if not callable(self._send):
            raise TaskDispatchError("sender must be callable or provide dispatch")
        if ledger is not None and not isinstance(ledger, IdempotentAuditDispatchLedger):
            raise TaskDispatchError("invalid audit dispatch ledger")
        self._ledger = ledger if ledger is not None else IdempotentAuditDispatchLedger()

    @property
    def ledger(self) -> IdempotentAuditDispatchLedger:
        return self._ledger

    def dispatch(self, task: ReconciliationTask, *, force_retry: bool = False) -> DispatchReceipt:
        from .audit_dispatch import AuditDispatchError, AuditDispatchKey

        if not isinstance(task, ReconciliationTask) or type(force_retry) is not bool:
            raise TaskDispatchError("invalid audit task or force_retry")
        try:
            key = AuditDispatchKey(task.repo, task.pr_number, task.head_sha, task.lane)
            claimed = self._ledger.try_claim(key, force_retry=force_retry)
        except AuditDispatchError as exc:
            raise TaskDispatchError(str(exc)) from exc
        if not claimed:
            return DispatchReceipt(False, "deduped", task.task_id)
        try:
            result = self._send(task)
        except BaseException:
            self._ledger.release(key)
            raise
        if not isinstance(result, DispatchReceipt):
            return DispatchReceipt(True, "audit_dispatch", task.task_id, result=result)
        if not result.accepted:
            self._ledger.release(key)
        return result


class InlineTaskDispatcher:
    """Default OSS/self-hosted dispatcher executing tasks synchronously in-process."""

    def __init__(self, handler: Callable[[ReconciliationTask], Any]) -> None:
        self._handler = handler

    def dispatch(self, task: ReconciliationTask) -> DispatchReceipt:
        result = self._handler(task)
        return DispatchReceipt(
            accepted=True,
            mode="inline",
            task_id=task.task_id,
            http_status=None,
            result=result,
        )


DEFAULT_MAX_QUEUE_SIZE = 256
DEFAULT_MAX_WORKERS = 4


class QueuedTaskDispatcher:
    """Bounded in-process coalescing worker queue for non-blocking webhook acks."""

    def __init__(
        self,
        handler: Callable[[ReconciliationTask], Any],
        *,
        max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE,
        max_workers: int = DEFAULT_MAX_WORKERS,
        inline_sources: Iterable[str] = (),
        on_result: Callable[[ReconciliationTask, Any], None] | None = None,
        on_error: Callable[[ReconciliationTask, Exception], None] | None = None,
        forget_delivery: Callable[[str], None] | None = None,
        ack_delivery: Callable[[str], None] | None = None,
        is_result_incomplete: Callable[[Any], bool] | None = None,
    ) -> None:
        if type(max_queue_size) is not int or max_queue_size < 1:
            raise ValueError(f"max_queue_size must be a positive integer: {max_queue_size!r}")
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError(f"max_workers must be a positive integer: {max_workers!r}")
        self._handler, self._max_queue_size = handler, max_queue_size
        self._inline_sources = frozenset(str(s).strip() for s in inline_sources if str(s).strip())
        self._on_result, self._on_error = on_result, on_error
        self._forget_delivery, self._ack_delivery, self._is_result_incomplete = forget_delivery, ack_delivery, is_result_incomplete
        self._cond = threading.Condition()
        self._pending: OrderedDict[tuple[str, int | None, str], ReconciliationTask] = OrderedDict()
        self._pending_deliveries: dict[tuple[str, int | None, str], set[str]] = {}
        self._active_keys: set[tuple[str, int | None, str]] = set()
        self._max_tracked_deliveries, self._tracked_delivery_count = max(16, max_queue_size * 4), 0
        self._in_flight, self._closed = 0, False
        self._workers = tuple(threading.Thread(target=self._worker_loop, name=f"github-app-worker-{i + 1}", daemon=True) for i in range(max_workers))
        for worker in self._workers:
            worker.start()

    @staticmethod
    def _coalesce_key(task: ReconciliationTask) -> tuple[str, int | None, str]:
        return (task.repo, task.pr_number, "") if task.pr_number is not None else (task.repo, None, task.head_sha or "")

    @property
    def pending_count(self) -> int:
        with self._cond:
            return len(self._pending)

    def _forget_deliveries(self, delivery_ids: Iterable[str]) -> None:
        if self._forget_delivery is None:
            return
        for did in delivery_ids:
            try:
                self._forget_delivery(did)
            except Exception:
                pass

    def _ack_deliveries(self, delivery_ids: Iterable[str]) -> None:
        if self._ack_delivery is None:
            return
        for did in delivery_ids:
            try:
                self._ack_delivery(did)
            except Exception:
                pass

    def dispatch(self, task: ReconciliationTask) -> DispatchReceipt:
        if task.source in self._inline_sources:
            with self._cond:
                if self._closed:
                    raise TaskDispatchError("queued task dispatcher is closed")
                self._in_flight += 1
            try:
                return DispatchReceipt(accepted=True, mode="inline", task_id=task.task_id, result=self._handler(task))
            finally:
                with self._cond:
                    self._in_flight -= 1
                    self._cond.notify_all()
        key = self._coalesce_key(task)
        with self._cond:
            if self._closed:
                raise TaskDispatchError("queued task dispatcher is closed")
            if key not in self._pending and len(self._pending) >= self._max_queue_size:
                return DispatchReceipt(accepted=False, mode="queued", task_id=task.task_id)
            if task.delivery_id:
                dids = self._pending_deliveries.get(key)
                if dids is None or task.delivery_id not in dids:
                    if self._tracked_delivery_count >= self._max_tracked_deliveries:
                        return DispatchReceipt(accepted=False, mode="queued", task_id=task.task_id)
                    self._pending_deliveries.setdefault(key, set()).add(task.delivery_id)
                    self._tracked_delivery_count += 1
            self._pending[key] = task
            self._cond.notify_all()
        return DispatchReceipt(accepted=True, mode="queued", task_id=task.task_id)

    def wait_idle(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._pending or self._in_flight > 0:
                if deadline is not None and (rem := deadline - time.monotonic()) <= 0:
                    return False
                self._cond.wait(timeout=None if deadline is None else rem)
            return True

    def close(self, *, timeout: float = 5.0, drain: bool = False) -> None:
        dropped: list[str] = []
        with self._cond:
            self._closed = True
            if not drain:
                self._pending.clear()
                for dids in self._pending_deliveries.values():
                    dropped.extend(dids)
                self._pending_deliveries.clear()
                self._tracked_delivery_count = 0
            self._cond.notify_all()
        deadline = time.monotonic() + max(0.0, float(timeout))
        for worker in self._workers:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._cond:
            self._pending.clear()
            for dids in self._pending_deliveries.values():
                dropped.extend(dids)
            self._pending_deliveries.clear()
            self._tracked_delivery_count = 0
        self._forget_deliveries(dropped)

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while (next_key := next((k for k in self._pending if k not in self._active_keys), None)) is None:
                    if self._closed and not self._pending:
                        return
                    self._cond.wait()
                task = self._pending.pop(next_key)
                popped_dids = self._pending_deliveries.pop(next_key, ())
                self._tracked_delivery_count = max(0, self._tracked_delivery_count - len(popped_dids))
                deliveries = tuple(sorted(popped_dids))
                self._active_keys.add(next_key)
                self._in_flight += 1
            try:
                result = self._handler(task)
            except Exception as exc:
                self._forget_deliveries(deliveries)
                if self._on_error is not None:
                    try:
                        self._on_error(task, exc)
                    except Exception:
                        pass
            else:
                incomplete = False
                if self._is_result_incomplete is not None:
                    try:
                        incomplete = bool(self._is_result_incomplete(result))
                    except Exception:
                        incomplete = True
                if incomplete:
                    self._forget_deliveries(deliveries)
                else:
                    self._ack_deliveries(deliveries)
                if self._on_result is not None:
                    try:
                        self._on_result(task, result)
                    except Exception:
                        pass
            finally:
                with self._cond:
                    self._active_keys.discard(next_key)
                    self._in_flight -= 1
                    self._cond.notify_all()


class HttpCallbackTaskDispatcher:
    """Vendor-neutral HTTP callback dispatcher compatible with Cloud Tasks / queue workers.

    Sends the closed ``code_mower.githubAppReconcileTask.v1`` JSON payload via
    HTTP POST with ``X-Code-Mower-Task-Id`` and optional caller-supplied auth
    headers (for example OIDC or bearer tokens) without requiring any cloud SDK.
    """

    def __init__(
        self,
        callback_url: str,
        *,
        headers_provider: Callable[[ReconciliationTask], Mapping[str, str]] | None = None,
        transport: HttpTransport | None = None,
        timeout_seconds: float = 15.0,
        allow_insecure_localhost: bool = False,
    ) -> None:
        cleaned = str(callback_url or "").strip()
        parsed = urlsplit(cleaned)
        is_localhost = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if parsed.scheme == "https" and parsed.netloc:
            pass
        elif allow_insecure_localhost and parsed.scheme == "http" and is_localhost:
            pass
        else:
            raise TaskDispatchError(
                "callback_url must use https (or localhost with allow_insecure_localhost=True)"
            )
        self._callback_url = cleaned
        self._headers_provider = headers_provider
        self._transport = transport or default_http_transport
        self._timeout_seconds = float(timeout_seconds)

    @property
    def callback_url(self) -> str:
        return self._callback_url

    def dispatch(self, task: ReconciliationTask) -> DispatchReceipt:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": "code-mower-github-app/1.7",
            "X-Code-Mower-Task-Id": task.task_id,
            "X-Code-Mower-Task-Schema": task.schema,
        }
        if self._headers_provider is not None:
            for key, value in self._headers_provider(task).items():
                headers[str(key)] = str(value)

        encoded = json.dumps(task.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        try:
            response = self._transport(
                "POST",
                self._callback_url,
                headers,
                encoded,
                self._timeout_seconds,
            )
        except TaskDispatchError:
            raise
        except (GitHubAppAuthError, urllib.error.URLError, OSError) as exc:
            raise TaskDispatchError(
                f"HTTP callback task dispatch transport error: {type(exc).__name__}"
            ) from exc
        if not 200 <= response.status < 300:
            raise TaskDispatchError(
                f"HTTP callback task dispatch failed with HTTP {response.status}"
            )
        return DispatchReceipt(
            accepted=True,
            mode="http_callback",
            task_id=task.task_id,
            http_status=response.status,
            result=None,
        )
