"""Polling-first deterministic reconciliation with webhook acceleration.

Design guarantees (ADR #1146 & Operator contract v1 #1101):
1. **Polling-first source of truth:** Periodic polling sweeps list open PRs for
   allowlisted repositories using conditional GETs (ETag / 304) and evaluate
   live GitHub metadata, so duplicate, reordered, delayed, or missing webhooks
   always converge cleanly.
2. **Strict separation of webhook deduplication and evaluation serialization:**
   - ``DeliveryDeduplicator`` suppresses exact webhook redeliveries keyed on
     ``X-GitHub-Delivery``.
   - ``EvaluationCoordinator`` serializes concurrent evaluations keyed on
     ``(repo_id_or_slug, pr_number, head_sha)`` with a **fresh-state latch**
     so reviewer completions or policy changes arriving for the same
     ``head_sha`` are NEVER suppressed.
3. **DB-free by default:** All state lives in memory unless an operator opts in
   to a lightweight metadata-only JSON checkpoint file.
4. **Fail-closed authority:** Strictly enforces the repository allowlist,
   profile posture (``shadow`` vs ``active``), exact-``HEAD`` binding, and
   immediate halt on installation revocation/401/403.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .auth import (
    InstallationPermissionError,
    InstallationRevokedError,
    MutationsHaltedError,
    OwnerActionDiagnostic,
    RepositoryNotAllowedError,
    normalize_repo_slug,
)
from .client import GitHubAppClient, StatusPublishResult
from .dispatcher import (
    DispatchReceipt,
    InlineTaskDispatcher,
    ReconciliationTask,
    TaskDispatcher,
)
from .profiles import GATE_STATUS_CONTEXT
from .webhook import (
    INSTALLATION_LIFECYCLE_EVENTS,
    SUPPORTED_RECONCILE_EVENTS,
    WebhookEvent,
    parse_webhook_event,
)

DEFAULT_DELIVERY_TTL_SECONDS = 86_400
DEFAULT_MAX_DELIVERIES = 10_000
NON_TERMINAL_CHECK_STATUSES = frozenset({"queued", "requested", "waiting", "pending", "in_progress"})
FAILING_CHECK_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
)


def _utc_iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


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
        """Return True if ``delivery_id`` was already seen within TTL; else record and return False."""

        cleaned = str(delivery_id or "").strip()
        if not cleaned:
            return False
        now = self._clock()
        with self._lock:
            self._evict_expired_locked(now)
            if cleaned in self._seen:
                self._seen.move_to_end(cleaned)
                return True
            self._seen[cleaned] = now
            while len(self._seen) > self._max_entries:
                self._seen.popitem(last=False)
            return False

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


EvaluationKey = tuple[str, int, str]


@dataclass
class _LatchSlot:
    dirty: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    last_result: Any = None
    last_error: BaseException | None = None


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

    def run(
        self,
        key: EvaluationKey,
        fn: Callable[[], Any],
    ) -> tuple[Any, int, bool]:
        """Run ``fn`` serialized for ``key``.

        Returns ``(result, passes_executed, coalesced_into_inflight)``.
        """

        with self._lock:
            existing = self._active.get(key)
            if existing is not None:
                existing.dirty = True
                wait_slot = existing
            else:
                wait_slot = None
                slot = _LatchSlot()
                self._active[key] = slot

        if wait_slot is not None:
            wait_slot.done.wait()
            if wait_slot.last_error is not None:
                raise wait_slot.last_error
            return wait_slot.last_result, 0, True

        passes = 0
        try:
            while True:
                passes += 1
                result = fn()
                with self._lock:
                    slot.last_result = result
                    if slot.dirty:
                        slot.dirty = False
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
    last_verdicts: dict[str, dict[str, str]] = field(default_factory=dict)
    path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "code_mower.githubAppCheckpoint.v1",
            "etags": dict(sorted(self.etags.items())),
            "last_poll_at": dict(sorted(self.last_poll_at.items())),
            "last_seen_updated_at": dict(sorted(self.last_seen_updated_at.items())),
            "pr_heads": dict(sorted(self.pr_heads.items())),
            "last_verdicts": dict(sorted(self.last_verdicts.items())),
        }

    @classmethod
    def load(cls, path: Path) -> ReconciliationCheckpoint:
        checkpoint = cls(path=path)
        if not path.is_file():
            return checkpoint
        raw = json.loads(path.read_text(encoding="utf-8"))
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


@dataclass(frozen=True)
class PullRequestSnapshot:
    """Metadata-only live pull request snapshot (zero diff/patch content)."""

    repo: str
    repo_id: int | None
    pr_number: int
    head_sha: str
    state: str
    draft: bool
    author: str
    labels: tuple[str, ...]
    head_ref: str
    base_ref: str
    updated_at: str
    changed_files: tuple[str, ...] = ()
    check_runs: tuple[Mapping[str, Any], ...] = ()
    commit_statuses: tuple[Mapping[str, Any], ...] = ()
    comments: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class GateVerdict:
    """Computed deterministic merge-bar verdict bound to an exact ``head_sha``."""

    repo: str
    pr_number: int
    head_sha: str
    state: str  # "success" | "pending" | "failure" | "error"
    description: str
    context: str = GATE_STATUS_CONTEXT
    target_url: str | None = None
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "context": self.context,
            "state": self.state,
            "description": self.description,
            "target_url": self.target_url,
            "reasons": list(self.reasons),
        }


GateEvaluator = Callable[[PullRequestSnapshot], GateVerdict]


def default_metadata_gate_evaluator(snapshot: PullRequestSnapshot) -> GateVerdict:
    """Deterministic metadata-only merge-bar evaluator enforcing exact-HEAD and green CI.

    Checks (fail-closed):
    - Draft PR -> ``pending``.
    - Non-gate check runs failing -> ``failure``; non-terminal -> ``pending``.
    - Any ``*-audit-blocked`` label -> ``failure``.
    - Independent cross-vendor audit done labels (excluding PR builder lane) ->
      ``success`` only when required independent review is satisfied; otherwise
      ``pending`` (fail closed).
    """

    if snapshot.draft:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description="PR is in draft; waiting until ready for review.",
            reasons=("pr_draft",),
        )

    failing_checks: list[str] = []
    pending_checks: list[str] = []
    for run in snapshot.check_runs:
        name = str(run.get("name") or "")
        if name == GATE_STATUS_CONTEXT:
            continue
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status in NON_TERMINAL_CHECK_STATUSES:
            pending_checks.append(name or "check")
        elif conclusion in FAILING_CHECK_CONCLUSIONS:
            failing_checks.append(name or "check")

    if failing_checks:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="failure",
            description=f"CI checks failed: {', '.join(sorted(failing_checks)[:3])}",
            reasons=("ci_failed",),
        )
    if pending_checks:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=f"Waiting for CI checks: {', '.join(sorted(pending_checks)[:3])}",
            reasons=("ci_pending",),
        )

    label_set = set(snapshot.labels)
    blocked = sorted(label for label in label_set if label.endswith("-audit-blocked"))
    if blocked:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="failure",
            description=f"Audit blocked: {', '.join(blocked)}",
            reasons=("audit_blocked",),
        )

    # Identify builder lanes for strict author exclusion.
    builder_lanes = {
        label.split(":", 1)[1].strip().lower()
        for label in label_set
        if label.startswith("builder:") and label.split(":", 1)[1].strip()
    }
    needed_lanes = sorted(
        label[len("needs-") : -len("-audit")]
        for label in label_set
        if label.startswith("needs-") and label.endswith("-audit")
    )
    done_lanes = {
        label[: -len("-audit-done")]
        for label in label_set
        if label.endswith("-audit-done")
    }
    independent_done = sorted(lane for lane in done_lanes if lane not in builder_lanes)

    if needed_lanes:
        missing = [
            lane
            for lane in needed_lanes
            if lane not in builder_lanes and lane not in done_lanes
        ]
        if missing:
            return GateVerdict(
                repo=snapshot.repo,
                pr_number=snapshot.pr_number,
                head_sha=snapshot.head_sha,
                state="pending",
                description=f"Waiting for independent audit: {', '.join(missing)}",
                reasons=("audit_pending",),
            )

    if not independent_done:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description="Waiting for independent exact-HEAD review verdict.",
            reasons=("independent_review_required",),
        )

    return GateVerdict(
        repo=snapshot.repo,
        pr_number=snapshot.pr_number,
        head_sha=snapshot.head_sha,
        state="success",
        description=f"Independent exact-HEAD gate passed ({', '.join(independent_done)}).",
        reasons=("gate_passed",),
    )


@dataclass(frozen=True)
class PrReconcileResult:
    """Structured outcome of reconciling a single PR."""

    repo: str
    pr_number: int
    head_sha: str
    source: str
    profile: str
    status: str  # "published" | "skipped_unchanged" | "shadow_observed" | "pr_closed" | "halted"
    verdict: GateVerdict | None = None
    publish_result: StatusPublishResult | None = None
    stale_expected_head: bool = False
    evaluation_passes: int = 1
    coalesced: bool = False
    owner_action: OwnerActionDiagnostic | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "source": self.source,
            "profile": self.profile,
            "status": self.status,
            "verdict": self.verdict.to_dict() if self.verdict else None,
            "publish_result": self.publish_result.to_dict() if self.publish_result else None,
            "stale_expected_head": self.stale_expected_head,
            "evaluation_passes": self.evaluation_passes,
            "coalesced": self.coalesced,
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
        }


@dataclass(frozen=True)
class WebhookHandleResult:
    """Outcome of handling one inbound GitHub webhook HTTP request."""

    status: str
    delivery_id: str
    event_type: str
    repo: str | None = None
    pr_number: int | None = None
    dispatch_receipt: DispatchReceipt | None = None
    owner_action: OwnerActionDiagnostic | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "delivery_id": self.delivery_id,
            "event_type": self.event_type,
            "repo": self.repo,
            "pr_number": self.pr_number,
            "dispatch_receipt": (
                self.dispatch_receipt.to_dict() if self.dispatch_receipt else None
            ),
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
        }


@dataclass(frozen=True)
class RepoPollResult:
    """Per-repository outcome from a single polling reconciliation sweep."""

    repo: str
    status: str  # "reconciled" | "not_modified" | "halted"
    not_modified: bool
    etag: str | None
    open_pr_count: int
    pr_results: tuple[PrReconcileResult, ...] = ()
    owner_action: OwnerActionDiagnostic | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "status": self.status,
            "not_modified": self.not_modified,
            "etag": self.etag,
            "open_pr_count": self.open_pr_count,
            "pr_results": [item.to_dict() for item in self.pr_results],
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
        }


@dataclass(frozen=True)
class PollSweepReport:
    """Aggregate report from ``Reconciler.poll_once()`` (``--once``)."""

    schema: str
    profile: str
    observed_at: str
    halted: bool
    repositories: tuple[RepoPollResult, ...]
    owner_action: OwnerActionDiagnostic | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "profile": self.profile,
            "observed_at": self.observed_at,
            "halted": self.halted,
            "repositories": [repo.to_dict() for repo in self.repositories],
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
        }


class Reconciler:
    """DB-free polling-first GitHub App reconciler with optional webhook acceleration."""

    def __init__(
        self,
        client: GitHubAppClient,
        *,
        webhook_secret: str | None = None,
        evaluator: GateEvaluator | None = None,
        dispatcher: TaskDispatcher | None = None,
        deduplicator: DeliveryDeduplicator | None = None,
        coordinator: EvaluationCoordinator | None = None,
        checkpoint: ReconciliationCheckpoint | None = None,
        clock: Callable[[], float] | None = None,
        fetch_files_metadata: bool = False,
        fetch_comments_metadata: bool = False,
    ) -> None:
        self._client = client
        self._webhook_secret = webhook_secret
        self._evaluator = evaluator or default_metadata_gate_evaluator
        self._deduplicator = deduplicator or DeliveryDeduplicator(clock=clock)
        self._coordinator = coordinator or EvaluationCoordinator()
        self._checkpoint = checkpoint or ReconciliationCheckpoint()
        self._clock = clock or time.time
        self._fetch_files_metadata = fetch_files_metadata
        self._fetch_comments_metadata = fetch_comments_metadata
        self._dispatcher: TaskDispatcher = dispatcher or InlineTaskDispatcher(self.execute_task)
        if self._checkpoint.etags:
            self._client.load_etags(self._checkpoint.etags)

    @property
    def client(self) -> GitHubAppClient:
        return self._client

    @property
    def checkpoint(self) -> ReconciliationCheckpoint:
        return self._checkpoint

    @property
    def deduplicator(self) -> DeliveryDeduplicator:
        return self._deduplicator

    @property
    def coordinator(self) -> EvaluationCoordinator:
        return self._coordinator

    def handle_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> WebhookHandleResult:
        """Verify, deduplicate, allowlist-check, and dispatch one webhook event."""

        if not self._webhook_secret:
            raise ValueError("webhook_secret is required to handle inbound webhooks")

        event: WebhookEvent = parse_webhook_event(
            headers,
            raw_body,
            secret=self._webhook_secret,
            now=self._clock(),
        )

        # 1. Delivery-level deduplication keyed strictly on X-GitHub-Delivery.
        if self._deduplicator.check_and_record(event.delivery_id):
            return WebhookHandleResult(
                status="duplicate_delivery",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
            )

        if event.event_type == "ping":
            return WebhookHandleResult(
                status="ping_ok",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
            )

        # 2. Installation revocation / suspension / repo-removal signal.
        if event.event_type in INSTALLATION_LIFECYCLE_EVENTS:
            if (
                event.installation_id is None
                or event.installation_id == self._client.token_provider.config.installation_id
            ):
                diagnostic = self._client.token_provider.record_installation_event(
                    event.action,
                    removed_repositories=event.removed_repositories,
                )
                if diagnostic is not None:
                    return WebhookHandleResult(
                        status="halted",
                        delivery_id=event.delivery_id,
                        event_type=event.event_type,
                        owner_action=diagnostic,
                    )
            return WebhookHandleResult(
                status="ignored_event",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
            )

        if event.event_type not in SUPPORTED_RECONCILE_EVENTS:
            return WebhookHandleResult(
                status="ignored_event",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
            )

        # 3. Strict repository allowlist enforcement (fail closed).
        if not event.repo_full_name or not self._client.allowlist.contains(event.repo_full_name):
            return WebhookHandleResult(
                status="repository_not_allowed",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
            )

        # 4. If already halted on revocation/auth failure, stop without dispatching.
        if self._client.token_provider.is_halted:
            return WebhookHandleResult(
                status="halted",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
                owner_action=self._client.token_provider.owner_action,
            )

        if event.pr_number is None and event.head_sha is None:
            return WebhookHandleResult(
                status="ignored_non_pr_event",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
            )

        task = ReconciliationTask.create(
            repo=event.repo_full_name,
            repo_id=event.repo_id,
            pr_number=event.pr_number,
            head_sha=event.head_sha,
            source="webhook",
            delivery_id=event.delivery_id,
            now=self._clock(),
        )
        receipt = self._dispatcher.dispatch(task)
        return WebhookHandleResult(
            status="dispatched",
            delivery_id=event.delivery_id,
            event_type=event.event_type,
            repo=event.repo_full_name,
            pr_number=event.pr_number,
            dispatch_receipt=receipt,
            owner_action=self._client.token_provider.owner_action,
        )

    def execute_task(self, task: ReconciliationTask) -> list[PrReconcileResult]:
        """Execute a reconciliation task (invoked inline or by a worker callback)."""

        slug = self._client.allowlist.assert_allowed(task.repo)
        if task.pr_number is not None:
            result = self.reconcile_pr(
                slug,
                task.pr_number,
                repo_id=task.repo_id,
                expected_head_sha=task.head_sha,
                source=task.source,
                delivery_id=task.delivery_id,
            )
            return [result]

        # Commit-level webhook without PR number (e.g., status/workflow_run): find matching open PRs.
        try:
            pulls, _, _ = self._client.list_open_pulls(slug, use_etag=False)
        except (InstallationRevokedError, InstallationPermissionError, MutationsHaltedError) as exc:
            return [
                PrReconcileResult(
                    repo=slug,
                    pr_number=0,
                    head_sha=task.head_sha or "",
                    source=task.source,
                    profile=self._client.profile.name,
                    status="halted",
                    owner_action=exc.diagnostic,
                )
            ]

        results: list[PrReconcileResult] = []
        for pr in pulls:
            pr_num = pr.get("number")
            pr_sha = str((pr.get("head") or {}).get("sha") or "").lower()
            if type(pr_num) is not int or pr_num <= 0:
                continue
            if task.head_sha and pr_sha != task.head_sha.lower():
                continue
            results.append(
                self.reconcile_pr(
                    slug,
                    pr_num,
                    repo_id=task.repo_id,
                    expected_head_sha=task.head_sha,
                    source=task.source,
                    delivery_id=task.delivery_id,
                )
            )
        return results

    def _build_snapshot(
        self,
        slug: str,
        pr_payload: Mapping[str, Any],
    ) -> PullRequestSnapshot:
        pr_number = int(pr_payload["number"])
        head_obj = pr_payload.get("head") or {}
        base_obj = pr_payload.get("base") or {}
        repo_obj = base_obj.get("repo") or {}
        raw_repo_id = repo_obj.get("id")
        repo_id = raw_repo_id if type(raw_repo_id) is int and raw_repo_id > 0 else None
        head_sha = str(head_obj.get("sha") or "").lower()
        labels = tuple(
            str(item.get("name") or "")
            for item in (pr_payload.get("labels") or [])
            if isinstance(item, Mapping) and item.get("name")
        )
        check_runs = tuple(self._client.list_check_runs(slug, head_sha))
        commit_statuses = tuple(self._client.list_commit_statuses(slug, head_sha))

        changed_files: tuple[str, ...] = ()
        if self._fetch_files_metadata:
            raw_files = self._client.list_pull_files_metadata(slug, pr_number)
            changed_files = tuple(
                str(item.get("filename") or "")
                for item in raw_files
                if isinstance(item, Mapping) and item.get("filename")
            )

        comments: tuple[Mapping[str, Any], ...] = ()
        if self._fetch_comments_metadata:
            comments = tuple(self._client.list_issue_comments(slug, pr_number))

        return PullRequestSnapshot(
            repo=slug,
            repo_id=repo_id,
            pr_number=pr_number,
            head_sha=head_sha,
            state=str(pr_payload.get("state") or "open").lower(),
            draft=bool(pr_payload.get("draft", False)),
            author=str((pr_payload.get("user") or {}).get("login") or ""),
            labels=labels,
            head_ref=str(head_obj.get("ref") or ""),
            base_ref=str(base_obj.get("ref") or ""),
            updated_at=str(pr_payload.get("updated_at") or ""),
            changed_files=changed_files,
            check_runs=check_runs,
            commit_statuses=commit_statuses,
            comments=comments,
        )

    def reconcile_pr(
        self,
        repo: str,
        pr_number: int,
        *,
        repo_id: int | None = None,
        expected_head_sha: str | None = None,
        source: str = "poll",
        delivery_id: str | None = None,
    ) -> PrReconcileResult:
        """Deterministically evaluate live PR state under per-head fresh-state latch."""

        del delivery_id  # Used for tracing/dedupe only; never gates live evaluation.
        slug = self._client.allowlist.assert_allowed(repo)

        try:
            self._client.token_provider.assert_not_halted()
            initial_pr = self._client.get_pull_request(slug, pr_number)
        except (InstallationRevokedError, InstallationPermissionError, MutationsHaltedError) as exc:
            return PrReconcileResult(
                repo=slug,
                pr_number=pr_number,
                head_sha=expected_head_sha or "",
                source=source,
                profile=self._client.profile.name,
                status="halted",
                owner_action=exc.diagnostic,
            )

        if initial_pr is None:
            return PrReconcileResult(
                repo=slug,
                pr_number=pr_number,
                head_sha=expected_head_sha or "",
                source=source,
                profile=self._client.profile.name,
                status="pr_closed",
            )

        live_state = str(initial_pr.get("state") or "").lower()
        live_head = str((initial_pr.get("head") or {}).get("sha") or "").lower()
        base_repo = (initial_pr.get("base") or {}).get("repo") or {}
        resolved_repo_id = (
            base_repo.get("id")
            if type(base_repo.get("id")) is int and base_repo.get("id") > 0
            else repo_id
        )
        stale_expected = bool(
            expected_head_sha and live_head and expected_head_sha.lower() != live_head
        )
        if live_state != "open":
            return PrReconcileResult(
                repo=slug,
                pr_number=pr_number,
                head_sha=live_head,
                source=source,
                profile=self._client.profile.name,
                status="pr_closed",
                stale_expected_head=stale_expected,
            )

        coord_key: EvaluationKey = (
            str(resolved_repo_id) if resolved_repo_id is not None else slug,
            pr_number,
            live_head,
        )

        def _evaluate_fresh_once() -> PrReconcileResult:
            # Always re-fetch live PR metadata so latched re-runs observe fresh labels/checks.
            fresh_pr = self._client.get_pull_request(slug, pr_number)
            if fresh_pr is None or str(fresh_pr.get("state") or "").lower() != "open":
                return PrReconcileResult(
                    repo=slug,
                    pr_number=pr_number,
                    head_sha=live_head,
                    source=source,
                    profile=self._client.profile.name,
                    status="pr_closed",
                    stale_expected_head=stale_expected,
                )
            snapshot = self._build_snapshot(slug, fresh_pr)
            verdict = self._evaluator(snapshot)
            pr_key = f"{slug}#{pr_number}"
            self._checkpoint.pr_heads[pr_key] = snapshot.head_sha
            self._checkpoint.last_verdicts[pr_key] = {
                "head_sha": verdict.head_sha,
                "state": verdict.state,
                "description": verdict.description,
                "updated_at": _utc_iso(self._clock()),
            }

            if not self._client.profile.mutations_enabled:
                return PrReconcileResult(
                    repo=slug,
                    pr_number=pr_number,
                    head_sha=snapshot.head_sha,
                    source=source,
                    profile=self._client.profile.name,
                    status="shadow_observed",
                    verdict=verdict,
                    stale_expected_head=stale_expected,
                )

            pub = self._client.publish_commit_status_idempotent(
                slug,
                snapshot.head_sha,
                state=verdict.state,
                description=verdict.description,
                context=verdict.context,
                target_url=verdict.target_url,
            )
            return PrReconcileResult(
                repo=slug,
                pr_number=pr_number,
                head_sha=snapshot.head_sha,
                source=source,
                profile=self._client.profile.name,
                status=pub.action,
                verdict=verdict,
                publish_result=pub,
                stale_expected_head=stale_expected,
            )

        try:
            raw_result, passes, coalesced = self._coordinator.run(coord_key, _evaluate_fresh_once)
        except (InstallationRevokedError, InstallationPermissionError, MutationsHaltedError) as exc:
            return PrReconcileResult(
                repo=slug,
                pr_number=pr_number,
                head_sha=live_head,
                source=source,
                profile=self._client.profile.name,
                status="halted",
                stale_expected_head=stale_expected,
                owner_action=exc.diagnostic,
            )

        return PrReconcileResult(
            repo=raw_result.repo,
            pr_number=raw_result.pr_number,
            head_sha=raw_result.head_sha,
            source=raw_result.source,
            profile=raw_result.profile,
            status=raw_result.status,
            verdict=raw_result.verdict,
            publish_result=raw_result.publish_result,
            stale_expected_head=raw_result.stale_expected_head,
            evaluation_passes=passes,
            coalesced=coalesced,
            owner_action=raw_result.owner_action,
        )

    def poll_once(
        self,
        repos: Sequence[str] | None = None,
        *,
        force: bool = False,
    ) -> PollSweepReport:
        """Run one deterministic polling reconciliation sweep over allowlisted repositories."""

        if repos is None:
            target_repos = self._client.allowlist.repositories
        else:
            validated: list[str] = []
            for raw_repo in repos:
                slug = normalize_repo_slug(raw_repo)
                if not self._client.allowlist.contains(slug):
                    raise RepositoryNotAllowedError(
                        f"requested poll repository {slug!r} is outside the allowlist"
                    )
                if slug not in validated:
                    validated.append(slug)
            target_repos = tuple(validated)

        repo_results: list[RepoPollResult] = []
        observed_at = _utc_iso(self._clock())

        for slug in target_repos:
            if self._client.token_provider.is_halted:
                repo_results.append(
                    RepoPollResult(
                        repo=slug,
                        status="halted",
                        not_modified=False,
                        etag=None,
                        open_pr_count=0,
                        owner_action=self._client.token_provider.owner_action,
                    )
                )
                break

            try:
                pulls, not_modified, etag = self._client.list_open_pulls(
                    slug,
                    use_etag=(not force),
                )
            except (
                InstallationRevokedError,
                InstallationPermissionError,
                MutationsHaltedError,
            ) as exc:
                repo_results.append(
                    RepoPollResult(
                        repo=slug,
                        status="halted",
                        not_modified=False,
                        etag=None,
                        open_pr_count=0,
                        owner_action=exc.diagnostic,
                    )
                )
                break

            self._checkpoint.last_poll_at[slug] = _utc_iso(self._clock())
            if not_modified:
                repo_results.append(
                    RepoPollResult(
                        repo=slug,
                        status="not_modified",
                        not_modified=True,
                        etag=etag,
                        open_pr_count=0,
                    )
                )
                continue

            pr_results: list[PrReconcileResult] = []
            latest_updated = self._checkpoint.last_seen_updated_at.get(slug, "")
            halted_diag: OwnerActionDiagnostic | None = None

            for pr in pulls:
                pr_num = pr.get("number")
                if type(pr_num) is not int or pr_num <= 0:
                    continue
                updated_at = str(pr.get("updated_at") or "")
                if updated_at > latest_updated:
                    latest_updated = updated_at
                pr_res = self.reconcile_pr(slug, pr_num, source="poll")
                pr_results.append(pr_res)
                if pr_res.status == "halted":
                    halted_diag = pr_res.owner_action
                    break

            if latest_updated:
                self._checkpoint.last_seen_updated_at[slug] = latest_updated
            repo_results.append(
                RepoPollResult(
                    repo=slug,
                    status="halted" if halted_diag else "reconciled",
                    not_modified=False,
                    etag=etag,
                    open_pr_count=len(pulls),
                    pr_results=tuple(pr_results),
                    owner_action=halted_diag,
                )
            )
            if halted_diag is not None:
                break

        self._checkpoint.etags = self._client.export_etags()
        self._checkpoint.save()

        halted = self._client.token_provider.is_halted
        return PollSweepReport(
            schema="code_mower.githubAppPollSweep.v1",
            profile=self._client.profile.name,
            observed_at=observed_at,
            halted=halted,
            repositories=tuple(repo_results),
            owner_action=self._client.token_provider.owner_action,
        )
