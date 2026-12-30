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

import hashlib
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from typing import Any

from .. import audit_publication, pr_budget, pr_ops, vendor_families
from . import audit_dispatch, owner_and_fix_ops, policy_parity, pr_ops_parity, snapshot_builder, steward
from .auth import (
    GitHubAppAuthError,
    InstallationPermissionError,
    InstallationRevokedError,
    MutationsHaltedError,
    OwnerActionDiagnostic,
    RepositoryNotAllowedError,
    normalize_repo_slug,
)
from .client import GitHubAPIError, GitHubAppClient, GitHubAppPrOpsClient, StatusPublishResult
from .gate_events import GateEventEmitter, _WORKER_ID_RE as _GATE_EVENT_WORKER_ID_RE, build_lane_summaries_from_verdicts, map_verdict_to_gate_state
from .coordination import (
    DEFAULT_DELIVERY_TTL_SECONDS as DEFAULT_DELIVERY_TTL_SECONDS,
    DEFAULT_MAX_DELIVERIES as DEFAULT_MAX_DELIVERIES,
    DeliveryDeduplicator as DeliveryDeduplicator,
    EvaluationCoordinator as EvaluationCoordinator,
    EvaluationKey as EvaluationKey,
    ReconciliationCheckpoint as ReconciliationCheckpoint,
    _LatchSlot as _LatchSlot,
)
from .debounce import CommitShaWebhookDebouncer, validate_webhook_debounce_seconds
from .dispatcher import (
    DispatchReceipt,
    HttpCallbackTaskDispatcher,
    IdempotentAuditDispatcher,
    InlineTaskDispatcher,
    QueuedTaskDispatcher,
    ReconciliationTask,
    TaskDispatcher,
    TaskDispatchError,
)
from .gate_decisions import (
    DEFAULT_PROTECTED_PATH_PREFIXES as DEFAULT_PROTECTED_PATH_PREFIXES,
    PR_BUDGET_AGGREGATE_SCHEMA as PR_BUDGET_AGGREGATE_SCHEMA,
    _VERDICT_SEVERITY as _VERDICT_SEVERITY,
    _as_non_negative_int as _as_non_negative_int,
    _extract_p2_followup_findings as _extract_p2_followup_findings,
    _format_p2_followup_issue_body as _format_p2_followup_issue_body,
    _has_explicit_file_line_counts as _has_explicit_file_line_counts,
    _is_test_file_path as _is_test_file_path,
    _matches_protected_path as _matches_protected_path,
    _maybe_log_p2_cap_followup as _run_p2_cap_followup,
    _triggers_test_integrity_guard as _triggers_test_integrity_guard,
    aggregate_shared_head_verdict as aggregate_shared_head_verdict,
    evaluate_snapshot_pr_budget as evaluate_snapshot_pr_budget,
)
from .gate_evaluator import (
    AUDIT_STATUS_PREFIX as AUDIT_STATUS_PREFIX,
    DEFAULT_TRUSTED_AUDIT_APP_SLUGS as DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    DEFAULT_TRUSTED_AUDIT_CREATORS as DEFAULT_TRUSTED_AUDIT_CREATORS,
    FAILING_CHECK_CONCLUSIONS as FAILING_CHECK_CONCLUSIONS,
    FORBIDDEN_TRUSTED_AUDIT_APP_SLUGS as FORBIDDEN_TRUSTED_AUDIT_APP_SLUGS,
    FORBIDDEN_TRUSTED_AUDIT_CREATORS as FORBIDDEN_TRUSTED_AUDIT_CREATORS,
    NON_TERMINAL_CHECK_STATUSES as NON_TERMINAL_CHECK_STATUSES,
    PASSING_CHECK_CONCLUSIONS as PASSING_CHECK_CONCLUSIONS,
    RECOGNIZED_BUILDER_LANES as RECOGNIZED_BUILDER_LANES,
    _ACTIONS_RUN_URL_RE as _ACTIONS_RUN_URL_RE,
    _AUDIT_LANE_ALIASES as _AUDIT_LANE_ALIASES,
    _CANONICAL_LANE_SUFFIXES as _CANONICAL_LANE_SUFFIXES,
    _DECISIVE_REVIEW_STATES as _DECISIVE_REVIEW_STATES,
    _GATE_STATUS_CHECK_RE as _GATE_STATUS_CHECK_RE,
    _INTERNAL_HOUSEKEEPING_CHECK_RE as _INTERNAL_HOUSEKEEPING_CHECK_RE,
    _INTERNAL_HOUSEKEEPING_WORKFLOW_RE as _INTERNAL_HOUSEKEEPING_WORKFLOW_RE,
    _LOCAL_AUDIT_REQUEST_CHECK_RE as _LOCAL_AUDIT_REQUEST_CHECK_RE,
    _LOCAL_AUDIT_REQUEST_WORKFLOW_RE as _LOCAL_AUDIT_REQUEST_WORKFLOW_RE,
    _NON_AGENT_BUILDER_LANES as _NON_AGENT_BUILDER_LANES,
    _OWNER_HOLD_LABELS as _OWNER_HOLD_LABELS,
    _PR_OPS_CHECK_RE as _PR_OPS_CHECK_RE,
    _PR_OPS_WORKFLOW_RE as _PR_OPS_WORKFLOW_RE,
    _PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE as _PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE,
    _THIN_GATE_WORKFLOW_RE as _THIN_GATE_WORKFLOW_RE,
    _allow_solo_org as _allow_solo_org,
    _build_canonical_lane_aliases as _build_canonical_lane_aliases,
    _builder_vendors as _builder_vendors,
    _compute_p2_cap_context as _compute_p2_cap_context,
    _count_p2_rounds_for_telemetry as _count_p2_rounds_for_telemetry,
    _evaluate_metadata_gate_core as _evaluate_metadata_gate_core,
    _evaluate_optional_auto_approve as _evaluate_optional_auto_approve,
    _evaluate_p2_cap_override as _evaluate_p2_cap_override,
    _extract_actions_run_id as _extract_actions_run_id,
    _has_external_bot_label as _has_external_bot_label,
    _has_owner_changes_requested as _has_owner_changes_requested,
    _has_recognized_agent_builder_provenance as _has_recognized_agent_builder_provenance,
    _is_internal_code_mower_check as _is_internal_code_mower_check,
    _is_trusted_audit_check_run as _is_trusted_audit_check_run,
    _merge_lane_state as _merge_lane_state,
    _normalize_audit_lane as _normalize_audit_lane,
    _normalize_audit_product_lane as _normalize_audit_product_lane,
    _pr_size_guardrail as _pr_size_guardrail,
    _resolve_builder_vendor as _resolve_builder_vendor,
    _snapshot_changed_paths as _snapshot_changed_paths,
    _verified_external_bot_commit_author as _verified_external_bot_commit_author,
    _verified_external_bot_pr_author as _verified_external_bot_pr_author,
    default_metadata_gate_evaluator as default_metadata_gate_evaluator,
    extract_exact_head_audit_verdicts as extract_exact_head_audit_verdicts,
    has_exact_head_owner_approval as has_exact_head_owner_approval,
    has_exact_head_owner_gate_override as has_exact_head_owner_gate_override,
    validate_trusted_audit_identities as validate_trusted_audit_identities,
)
from .models import (
    DEFAULT_GATE_OVERRIDE_LABEL as DEFAULT_GATE_OVERRIDE_LABEL,
    ChangedFileMetadata as ChangedFileMetadata,
    GateEvaluator as GateEvaluator,
    GateVerdict as GateVerdict,
    PollSweepReport as PollSweepReport,
    PrReconcileResult as PrReconcileResult,
    PullRequestSnapshot as PullRequestSnapshot,
    RepoPollResult as RepoPollResult,
    WebhookHandleResult as WebhookHandleResult,
    _HeadMoved as _HeadMoved,
    _UNSET_LINE_COUNT as _UNSET_LINE_COUNT,
    _normalize_changed_file_entry as _normalize_changed_file_entry,
)
from .profiles import (
    ALLOWED_GATE_STATUS_CONTEXTS,
    GATE_STATUS_CONTEXT,
    REPO_PUBLISH_MODES,
    PermissionProfileError,
    validate_shadow_status_context,
)
from .runtime import (
    MAX_HEAD_RACE_RETRIES as MAX_HEAD_RACE_RETRIES,
    ReconcilerRuntime as ReconcilerRuntime,
    _FATAL_AUTH_ERRORS as _FATAL_AUTH_ERRORS,
    _RefCountedLock as _RefCountedLock,
    _transient_error_label as _transient_error_label,
)
from .snapshot_builder import (
    GITHUB_PULL_FILES_API_CAP as GITHUB_PULL_FILES_API_CAP,
    _MAX_PUBLICATION_RUNS_PER_PR as _MAX_PUBLICATION_RUNS_PER_PR,
    _MAX_WORKFLOW_META_CACHE_ENTRIES as _MAX_WORKFLOW_META_CACHE_ENTRIES,
    _WORKFLOW_META_404_TTL_SECONDS as _WORKFLOW_META_404_TTL_SECONDS,
    _pr_metadata_fingerprint as _pr_metadata_fingerprint,
)
from .steward import (
    _AUTO_MERGE_GATE_PROTECTED_PATHS as _AUTO_MERGE_GATE_PROTECTED_PATHS,
    _SAFE_BUILDER_TOKEN_RE as _SAFE_BUILDER_TOKEN_RE,
)
from .state_store import GateStateStore
from .webhook import (
    INSTALLATION_LIFECYCLE_EVENTS,
    POLICY_INVALIDATION_EVENTS,
    SUPPORTED_RECONCILE_EVENTS,
    WebhookEvent,
    parse_webhook_event,
)

DEFAULT_MAX_CHECKPOINT_PR_ENTRIES = 10_000
ESTIMATED_REQUESTS_PER_PR = 8
DEFAULT_INSTALLATION_HOURLY_LIMIT = 5000
POLL_QUOTA_BUDGET_RATIO = 0.70
POLL_WEBHOOK_RESERVE_RATIO = 0.15
DEFAULT_SETTLED_PR_REFRESH_TTL_SECONDS = 300.0
DEFAULT_POLICY_AUTO_READ_TTL_SECONDS = 300.0
DEFAULT_WORKER_HEARTBEAT_INTERVAL_SECONDS = 60.0
MAX_WORKER_HEARTBEAT_THROTTLE_ENTRIES = 2048
MAX_ADAPTIVE_POLL_INTERVAL_SECONDS = 1800


def _is_self_echo_webhook(
    event: WebhookEvent,
    *,
    expected_creator: str | None,
    expected_app_slug: str | None,
) -> bool:
    if (
        event.event_type == "status"
        and event.status_context.strip().lower() in ALLOWED_GATE_STATUS_CONTEXTS
        and expected_creator
        and event.sender_login.strip().lower() == expected_creator
    ):
        return True
    return (
        event.event_type == "check_run"
        and event.action == "created"
        and event.check_run_status == "completed"
        and bool(expected_app_slug)
        and event.check_run_app_slug == expected_app_slug
        and event.check_run_name.strip().lower().startswith(AUDIT_STATUS_PREFIX)
    )


def _is_non_terminal_ci_webhook(event: WebhookEvent) -> bool:
    # GitHub UI action-button clicks never change CI or audit check state.
    if event.event_type == "check_run" and event.action == "requested_action":
        return True
    if event.event_type != "check_run" or event.action != "created":
        return False
    if event.check_run_status not in NON_TERMINAL_CHECK_STATUSES:
        return False
    cleaned = event.check_run_name.strip()
    lowered = cleaned.lower()
    return (
        lowered in ALLOWED_GATE_STATUS_CONTEXTS
        or audit_publication.RECEIPT.fullmatch(cleaned) is not None
    )


def _utc_iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


LOGGER = logging.getLogger(__name__)


def _public_worker_id(worker_id: str, host: str) -> str:
    """Pseudonymize hostname-derived, hostless, or non-wire-safe worker IDs."""
    wid, raw_host = worker_id.strip(), host.strip()
    if not raw_host or _GATE_EVENT_WORKER_ID_RE.fullmatch(wid) is None:
        return f"worker-{hashlib.sha256(wid.encode('utf-8')).hexdigest()[:16]}"
    norm_host = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_host).strip(".-").lower()
    short_host = norm_host.split(".", 1)[0]
    wid_l = wid.lower()
    if (
        wid_l == raw_host.lower()
        or (norm_host and norm_host[:96] in wid_l)
        or (len(short_host) >= 3 and (wid_l == short_host or wid_l.startswith((f"{short_host}-", f"{short_host}."))))
    ):
        return f"worker-{hashlib.sha256(wid.encode('utf-8')).hexdigest()[:16]}"
    return wid


_P2_FOLLOWUP_PR_LOCKS_GUARD, _P2_FOLLOWUP_PR_LOCKS = threading.Lock(), {}
@contextmanager
def _p2_followup_pr_lock(slug: str, pr_number: int) -> Iterator[None]:
    key = (slug, pr_number)
    with _P2_FOLLOWUP_PR_LOCKS_GUARD:
        entry = _P2_FOLLOWUP_PR_LOCKS.setdefault(key, _RefCountedLock()); entry.waiters += 1  # noqa: E702
    entry.lock.acquire()
    try: yield  # noqa: E701
    finally:
        entry.lock.release()
        with _P2_FOLLOWUP_PR_LOCKS_GUARD:
            entry.waiters -= 1
            if entry.waiters == 0 and _P2_FOLLOWUP_PR_LOCKS.get(key) is entry: del _P2_FOLLOWUP_PR_LOCKS[key]  # noqa: E701


class Reconciler:
    """DB-free polling-first GitHub App reconciler with optional webhook acceleration."""

    def __init__(
        self,
        client: GitHubAppClient,
        *,
        webhook_secret: str | None = None,
        evaluator: GateEvaluator | None = None,
        dispatcher: TaskDispatcher | None = None,
        audit_dispatcher: IdempotentAuditDispatcher | None = None,
        deduplicator: DeliveryDeduplicator | None = None,
        coordinator: EvaluationCoordinator | None = None,
        checkpoint: ReconciliationCheckpoint | None = None,
        clock: Callable[[], float] | None = None,
        fetch_files_metadata: bool = True,
        fetch_comments_metadata: bool = True,
        max_checkpoint_pr_entries: int = DEFAULT_MAX_CHECKPOINT_PR_ENTRIES,
        settled_pr_refresh_ttl_seconds: float = DEFAULT_SETTLED_PR_REFRESH_TTL_SECONDS,
        trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
        trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
        owner_logins: Sequence[str] | frozenset[str] = (),
        decision_authorities: Sequence[str] | frozenset[str] | None = None,
        repo_policies: Mapping[str, policy_parity.RepoPolicy] | None = None,
        p2_diff_provider: Callable[[str, str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]] | None] | None = None,
        budget_thresholds: pr_budget.PrBudgetThresholds | None = None,
        repo_modes: Mapping[str, str] | None = None,
        shadow_status_context: str | None = None,
        gate_override_label: str = DEFAULT_GATE_OVERRIDE_LABEL,
        state_store: GateStateStore | None = None,
        policy_auto_read_ttl_seconds: float = DEFAULT_POLICY_AUTO_READ_TTL_SECONDS,
        dry_run: bool = False,
        webhook_debounce_seconds: float = 0.0,
        webhook_debounce_clock: Callable[[], float] | None = None,
        webhook_debounce_timer_factory: Callable[[float, Callable[[], None]], Any] | None = None,
        gate_event_emitter: GateEventEmitter | None = None,
    ) -> None:
        if audit_dispatcher is not None and not isinstance(audit_dispatcher, IdempotentAuditDispatcher):
            raise TypeError("audit_dispatcher must be an IdempotentAuditDispatcher")
        if state_store is not None and not isinstance(state_store, GateStateStore):
            raise TypeError("state_store must be a GateStateStore")
        if isinstance(policy_auto_read_ttl_seconds, bool) or not isinstance(policy_auto_read_ttl_seconds, (int, float)) or not math.isfinite(float(policy_auto_read_ttl_seconds)) or float(policy_auto_read_ttl_seconds) <= 0.0:
            raise ValueError("policy_auto_read_ttl_seconds must be a finite positive number")
        self._dry_run = bool(dry_run)
        self._audit_dispatcher = None if self._dry_run else audit_dispatcher
        self._gate_event_emitter: GateEventEmitter | None = None if self._dry_run else gate_event_emitter
        self._worker_heartbeat_interval_seconds: float = DEFAULT_WORKER_HEARTBEAT_INTERVAL_SECONDS
        self._policy_auto_read_ttl_seconds = float(policy_auto_read_ttl_seconds)
        if budget_thresholds is not None and not isinstance(budget_thresholds, pr_budget.PrBudgetThresholds):
            raise TypeError("budget_thresholds must be a PrBudgetThresholds instance")
        validated_slugs, validated_creators = validate_trusted_audit_identities(
            trusted_audit_app_slugs=trusted_audit_app_slugs,
            trusted_audit_creators=trusted_audit_creators,
        )
        self._trusted_audit_app_slugs = tuple(sorted(validated_slugs))
        self._trusted_audit_creators = tuple(sorted(validated_creators))
        self._owner_logins = tuple(
            sorted({str(login).strip().lower() for login in owner_logins if str(login).strip()})
        )
        self._decision_authorities_override = decision_authorities is None and bool(os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip())
        self._decision_authorities = policy_parity.merge_decision_authorities(() if self._decision_authorities_override else self._owner_logins, include_env=True) if decision_authorities is None else policy_parity.merge_decision_authorities(self._owner_logins, decision_authorities)
        if repo_policies is None:
            policy_parity.assert_no_removed_repo_policy_env()
        initial_repo_policies = {
            normalize_repo_slug(k): v
            for k, v in ({} if repo_policies is None else repo_policies).items()
        }
        self._p2_diff_provider = (
            policy_parity.load_p2_diff_provider_from_env()
            if p2_diff_provider is None
            else p2_diff_provider
        )
        self._runtime = ReconcilerRuntime(
            state_store=state_store,
            repo_policies=initial_repo_policies,
            pinned_policy_repos=set(initial_repo_policies),
        )
        # Direct attribute aliases for shared runtime locks & mutable caches.
        self._policy_lock = self._runtime.policy_lock
        self._checkpoint_lock = self._runtime.checkpoint_lock
        self._head_locks_guard = self._runtime.head_locks_guard
        self._head_locks = self._runtime.head_locks
        self._repo_inventory_locks_guard = self._runtime.repo_inventory_locks_guard
        self._repo_inventory_locks = self._runtime.repo_inventory_locks
        self._workflow_meta_lock = self._runtime.workflow_meta_lock
        self._workflow_meta_cache = self._runtime.workflow_meta_cache
        self._steward_comment_lock = self._runtime.steward_comment_lock
        self._steward_comment_inflight = self._runtime.steward_comment_inflight
        self._worker_heartbeat_lock = self._runtime.worker_heartbeat_lock
        self._worker_heartbeat_last_emitted = self._runtime.worker_heartbeat_last_emitted
        self._repo_policies = self._runtime.repo_policies
        self._pinned_policy_repos = self._runtime.pinned_policy_repos
        self._policy_generations = self._runtime.policy_generations
        self._policy_branches = self._runtime.policy_branches
        self._policy_cached_at = self._runtime.policy_cached_at
        self._dirty_store_policy_repos = self._runtime.dirty_store_policy_repos
        self._p2_followup_identity_mismatch_repos = self._runtime.p2_followup_identity_mismatch_repos
        self._p2_graduated_claims = self._runtime.p2_graduated_claims
        self._pr_poll_freshness = self._runtime.pr_poll_freshness
        self._open_pulls_cache = self._runtime.open_pulls_cache
        self._gate_override_label = (
            DEFAULT_GATE_OVERRIDE_LABEL if gate_override_label is None else str(gate_override_label).strip().lower()
        )
        self._budget_thresholds = budget_thresholds
        self._client = client
        self._shadow_status_context = validate_shadow_status_context(shadow_status_context)
        client_profile = getattr(client, "profile", None)
        client_allowlist = getattr(client, "allowlist", None)
        mutations_enabled = bool(getattr(client_profile, "mutations_enabled", False))
        if self._shadow_status_context is not None and not mutations_enabled:
            raise PermissionProfileError("shadow_status_context requires profile 'active'")
        resolved_repo_modes: dict[str, str] = {}
        for raw_repo, raw_mode in (repo_modes or {}).items():
            slug_key, mode_val = client.allowlist.assert_allowed(raw_repo), str(raw_mode or "").strip().lower()
            if mode_val not in REPO_PUBLISH_MODES or (mode_val == "active" and not mutations_enabled):
                raise PermissionProfileError(f"invalid publish mode {raw_mode!r} for {slug_key!r}")
            resolved_repo_modes[slug_key] = mode_val
        default_mode = "shadow" if repo_modes is not None else ("active" if mutations_enabled else "shadow")
        allowed_repos = getattr(client_allowlist, "repositories", ())
        self._repo_modes = {slug: resolved_repo_modes.get(slug, default_mode) for slug in allowed_repos}
        if self._shadow_status_context is not None and not any(m == "shadow" for m in self._repo_modes.values()):
            raise PermissionProfileError("shadow_status_context requires at least one repo in shadow mode")
        self._webhook_secret = webhook_secret
        if evaluator is not None:
            self._evaluator: GateEvaluator = evaluator
        else:
            self._evaluator = partial(
                default_metadata_gate_evaluator,
                trusted_audit_app_slugs=self._trusted_audit_app_slugs,
                trusted_audit_creators=self._trusted_audit_creators,
                budget_thresholds=self._budget_thresholds,
            )
        self._deduplicator = (
            deduplicator if deduplicator is not None else DeliveryDeduplicator(clock=clock)
        )
        self._coordinator = (
            coordinator if coordinator is not None else EvaluationCoordinator()
        )
        self._checkpoint = (
            checkpoint if checkpoint is not None else ReconciliationCheckpoint()
        )
        self._max_checkpoint_pr_entries = max(1, int(max_checkpoint_pr_entries))
        self._settled_pr_refresh_ttl_seconds = max(0.0, float(settled_pr_refresh_ttl_seconds))
        self._clock = clock if clock is not None else time.time
        self._policy_manager = policy_parity.RepoPolicyManager(
            runtime=self._runtime,
            client=self._client,
            checkpoint=self._checkpoint,
            clock=lambda: self._clock(),
            policy_auto_read_ttl_seconds=self._policy_auto_read_ttl_seconds,
            invalidate_poll_freshness=lambda slug: self.invalidate_poll_freshness(slug),
        )
        self._fetch_files_metadata = fetch_files_metadata
        self._fetch_comments_metadata = fetch_comments_metadata
        self._dispatcher: TaskDispatcher = (
            InlineTaskDispatcher(self.execute_task) if (self._dry_run or dispatcher is None) else dispatcher
        )
        validated_debounce = validate_webhook_debounce_seconds(webhook_debounce_seconds)
        if validated_debounce > 0.0 and isinstance(self._dispatcher, HttpCallbackTaskDispatcher):
            raise ValueError("webhook_debounce_seconds cannot be used with blocking HttpCallbackTaskDispatcher")
        self._webhook_debouncer: CommitShaWebhookDebouncer | None = CommitShaWebhookDebouncer(
            self._dispatch_debounced_task, debounce_seconds=validated_debounce, forget_delivery=self._deduplicator.forget,
            on_dispatch_error=self._on_debounced_dispatch_error,
            can_buffer=lambda n: (not isinstance(self._dispatcher, QueuedTaskDispatcher)) or (self._dispatcher.pending_count + n < self._dispatcher._max_queue_size),
            clock=webhook_debounce_clock, timer_factory=webhook_debounce_timer_factory,
        ) if validated_debounce > 0.0 else None
        with self._checkpoint_lock:
            self._prune_checkpoint_bounds_locked()
            if self._checkpoint.etags:
                self._client.load_etags(dict(self._checkpoint.etags))

    @property
    def _state_store(self) -> GateStateStore | None:
        return self._runtime.state_store

    @_state_store.setter
    def _state_store(self, value: GateStateStore | None) -> None:
        self._runtime.state_store = value

    @property
    def _repo_poll_cursor(self) -> int:
        return self._runtime.repo_poll_cursor

    @_repo_poll_cursor.setter
    def _repo_poll_cursor(self, value: int) -> None:
        self._runtime.repo_poll_cursor = value

    def _prune_checkpoint_bounds_locked(self) -> None:
        """Enforce bounded FIFO retention on checkpoint PR head/verdict maps."""

        max_entries = self._max_checkpoint_pr_entries
        while len(self._checkpoint.pr_heads) > max_entries:
            oldest_key = next(iter(self._checkpoint.pr_heads))
            self._checkpoint.pr_heads.pop(oldest_key, None)
        while len(self._checkpoint.last_verdicts) > max_entries:
            oldest_key = next(iter(self._checkpoint.last_verdicts))
            self._checkpoint.last_verdicts.pop(oldest_key, None)
        while len(self._pr_poll_freshness) > max_entries:
            self._pr_poll_freshness.popitem(last=False)

    def _record_pr_freshness_locked(
        self,
        slug: str,
        pr_number: int,
        head_sha: str,
        updated_at: str,
        state: str,
    ) -> None:
        if not head_sha:
            return
        pr_key = f"{slug}#{pr_number}"
        self._pr_poll_freshness.pop(pr_key, None)
        self._pr_poll_freshness[pr_key] = (
            head_sha.lower(),
            str(updated_at or ""),
            str(state or "").lower(),
            self._clock(),
        )
        self._prune_checkpoint_bounds_locked()

    def _set_pr_head_locked(self, slug: str, pr_number: int, head_sha: str) -> None:
        if not head_sha:
            return
        pr_key = f"{slug}#{pr_number}"
        self._checkpoint.pr_heads.pop(pr_key, None)
        self._checkpoint.pr_heads[pr_key] = head_sha
        self._prune_checkpoint_bounds_locked()

    def _set_pr_verdict_locked(self, slug: str, pr_number: int, verdict: GateVerdict) -> None:
        pr_key = f"{slug}#{pr_number}"
        self._checkpoint.last_verdicts.pop(pr_key, None)
        self._checkpoint.last_verdicts[pr_key] = {
            "head_sha": verdict.head_sha,
            "state": verdict.state,
            "description": verdict.description,
            "updated_at": _utc_iso(self._clock()),
        }
        self._prune_checkpoint_bounds_locked()

    def _replace_repo_open_prs_locked(self, slug: str, open_pr_numbers: Sequence[int]) -> None:
        open_set = {num for num in open_pr_numbers if type(num) is int and num > 0}
        self._checkpoint.open_prs_by_repo[slug] = sorted(open_set)
        prefix = f"{slug}#"
        active_keys = {f"{prefix}{num}" for num in open_set}
        for stale_key in [
            key
            for key in self._checkpoint.pr_heads
            if key.startswith(prefix) and key not in active_keys
        ]:
            self._checkpoint.pr_heads.pop(stale_key, None)
        for stale_key in [
            key
            for key in self._pr_poll_freshness
            if key.startswith(prefix) and key not in active_keys
        ]:
            self._pr_poll_freshness.pop(stale_key, None)
        for stale_key in [
            key
            for key in self._checkpoint.last_verdicts
            if key.startswith(prefix) and key not in active_keys
        ]:
            self._checkpoint.last_verdicts.pop(stale_key, None)

    def _head_coordination_lock(self, slug: str, head_sha: str) -> Iterator[None]:
        """Acquire a ref-counted per-(repo, head_sha) lock spanning evaluation and publication."""
        return self._runtime.head_coordination_lock(slug, head_sha)

    def _get_repo_inventory_lock(self, slug: str) -> threading.Lock:
        return self._runtime.get_repo_inventory_lock(slug)

    def _fetch_authoritative_open_pulls(
        self,
        slug: str,
        *,
        force: bool = False,
        include_pr_number: int | None = None,
    ) -> tuple[tuple[Mapping[str, Any], ...], bool, str | None]:
        """Fetch or conditionally revalidate the single authoritative open-PR inventory."""
        return snapshot_builder.fetch_authoritative_open_pulls(
            self,
            slug,
            force=force,
            include_pr_number=include_pr_number,
        )

    def _collect_live_shared_head_peer_verdicts(
        self,
        slug: str,
        primary_pr_number: int,
        head_sha: str,
        *,
        peer_snapshots: dict[int, PullRequestSnapshot] | None = None,
    ) -> tuple[list[GateVerdict], list[str]]:
        """Resolve ALL live open peer PRs sharing ``head_sha`` and evaluate each freshly."""
        return snapshot_builder.collect_live_shared_head_peer_verdicts(
            self,
            slug,
            primary_pr_number,
            head_sha,
            peer_snapshots=peer_snapshots,
        )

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

    @property
    def dispatcher(self) -> TaskDispatcher:
        return self._dispatcher

    @property
    def webhook_debounce_seconds(self) -> float:
        return 0.0 if self._webhook_debouncer is None else self._webhook_debouncer.debounce_seconds

    @property
    def gate_event_emitter(self) -> GateEventEmitter | None:
        return self._gate_event_emitter

    def close(self, *, flush_debounce: bool = True, timeout: float = 5.0, close_gate_events: bool = True) -> int:
        flushed = 0 if self._webhook_debouncer is None else self._webhook_debouncer.close(flush=flush_debounce, timeout=timeout)
        if close_gate_events and self._gate_event_emitter is not None:
            try:
                self._gate_event_emitter.close(timeout=timeout)
            except Exception:
                pass
        return flushed

    def _resolve_installation_id(self, slug: str, explicit_id: int | None = None) -> int | None:
        if type(explicit_id) is int and explicit_id > 0:
            return explicit_id
        tp = getattr(self._client, "token_provider", None)
        mapped = tp.mapped_installation_id(slug) if callable(getattr(tp, "mapped_installation_id", None)) else None
        iid = mapped if type(mapped) is int and mapped > 0 else getattr(getattr(tp, "config", None), "installation_id", None)
        return iid if type(iid) is int and iid > 0 else None

    def _emit_gate_evaluation(self, snapshot: PullRequestSnapshot | None, *, verdict: GateVerdict, repo_mode: str, publish_context: str | None, source: str, delivery_id: str | None, repository_id: int | None = None, repo: str | None = None, pr_number: int | None = None, head_sha: str | None = None, policy: policy_parity.RepoPolicy | None = None, primary_verdict: GateVerdict | None = None, peer_verdicts: Sequence[GateVerdict] = (), peer_snapshots: Mapping[int, PullRequestSnapshot] | None = None) -> None:
        if self._gate_event_emitter is None or self._dry_run:
            return
        slug = snapshot.repo if snapshot is not None else str(repo or verdict.repo or "")
        rid = snapshot.repo_id if snapshot is not None and type(snapshot.repo_id) is int and snapshot.repo_id > 0 else repository_id
        iid = self._resolve_installation_id(slug)
        eff_pr, eff_sha = (snapshot.pr_number if snapshot is not None else pr_number), (snapshot.head_sha if snapshot is not None else head_sha)
        if type(iid) is not int or iid <= 0 or type(rid) is not int or rid <= 0 or type(eff_pr) is not int or eff_pr <= 0 or not eff_sha:
            return
        try:
            enforced = repo_mode == "active" and publish_context == GATE_STATUS_CONTEXT
            def _lanes_for(snap: PullRequestSnapshot | None) -> list[dict[str, Any]]:
                if snap is None: return []  # noqa: E701
                builders = {n for lbl in snap.labels if lbl.lower().startswith("builder:") and (n := _normalize_audit_lane(lbl.split(":", 1)[1].strip())) in RECOGNIZED_BUILDER_LANES} - _NON_AGENT_BUILDER_LANES
                is_excl = lambda lane: lane in builders or any(vendor_families.same_vendor_family(lane, b) for b in builders)  # noqa: E731
                exact = extract_exact_head_audit_verdicts(snap, trusted_audit_app_slugs=self._trusted_audit_app_slugs, trusted_audit_creators=self._trusted_audit_creators)
                return build_lane_summaries_from_verdicts(exact, snap.labels, snap.head_sha, _normalize_audit_product_lane, is_excluded=is_excl)
            def _pr_context(snap: PullRequestSnapshot | None, pol: policy_parity.RepoPolicy | None, v: GateVerdict | None) -> dict[str, Any]:
                p2_lim = pol.p2_round_limit if (pol is not None and pol.policy_error is None and type(pol.p2_round_limit) is int and 1 <= pol.p2_round_limit <= 99) else None
                p2_r = v.p2_round if (p2_lim is not None and v is not None and type(v.p2_round) is int and 0 <= v.p2_round <= 99) else None
                return {
                    "pr_title": snap.pr_title if snap is not None else None,
                    "builder_vendor": _resolve_builder_vendor(snap.labels, external_bot_verified=snap.external_bot_verified) if snap is not None else None,
                    "p2_round": p2_r,
                    "p2_round_limit": p2_lim,
                }
            base = dict(installation_id=iid, repository_id=rid, head_sha=eff_sha, gate_state=map_verdict_to_gate_state(verdict.state, verdict.reasons), enforcement_mode="enforce" if enforced else "shadow", evaluation_kind="live_enforced" if enforced else "live_shadow", delivery_id=delivery_id, event_at=_utc_iso(self._clock()), check_run_url=verdict.target_url, delivery_status="completed", source=source)
            eff_policy = snapshot.repo_policy if snapshot is not None else policy
            peer_verdict_map = {p.pr_number: p for p in peer_verdicts if type(p.pr_number) is int and p.pr_number > 0}
            eff_primary_verdict = primary_verdict if primary_verdict is not None else peer_verdict_map.get(eff_pr, verdict)
            self._gate_event_emitter.emit_gate_evaluation(pr_number=eff_pr, lane_summaries=_lanes_for(snapshot), policy_preset=eff_policy.policy_profile if eff_policy is not None else None, **_pr_context(snapshot, eff_policy, eff_primary_verdict), **base)
            eff_sha_lower = eff_sha.lower()
            verified_peers = sorted({p.pr_number for p in peer_verdicts if type(p.pr_number) is int and p.pr_number > 0 and p.pr_number != eff_pr and str(p.head_sha or "").lower() == eff_sha_lower})
            for peer_num in verified_peers:
                p_snap = (peer_snapshots or {}).get(peer_num)
                p_pol = p_snap.repo_policy if p_snap is not None else eff_policy
                self._gate_event_emitter.emit_gate_evaluation(pr_number=peer_num, lane_summaries=_lanes_for(p_snap), policy_preset=p_pol.policy_profile if p_pol is not None else None, **_pr_context(p_snap, p_pol, peer_verdict_map.get(peer_num)), **base)
        except Exception as exc:
            logging.getLogger(__name__).warning("Gate evaluation event emission failed (%s)", type(exc).__name__)

    def _emit_pr_lifecycle(self, *, slug: str, pr_number: int, pr_state: str, installation_id: int | None = None, repository_id: int | None = None, event_at: str | None = None, pr_title: str | None = None, builder_vendor: str | None = None, p2_round: int | None = None, p2_round_limit: int | None = None) -> None:
        if self._gate_event_emitter is None or self._dry_run:
            return
        iid = self._resolve_installation_id(slug, installation_id)
        if type(iid) is not int or iid <= 0 or type(repository_id) is not int or repository_id <= 0:
            return
        try:
            eff_limit = p2_round_limit
            if eff_limit is None and slug:
                pol = self.get_repo_policy(slug)
                if pol is not None and pol.policy_error is None:
                    eff_limit = pol.p2_round_limit
            self._gate_event_emitter.emit_pr_lifecycle(installation_id=iid, repository_id=repository_id, pr_number=pr_number, pr_state=pr_state, event_at=event_at or _utc_iso(self._clock()), pr_title=pr_title, builder_vendor=builder_vendor, p2_round=p2_round, p2_round_limit=eff_limit)
        except Exception as exc:
            logging.getLogger(__name__).warning("PR lifecycle event emission failed (%s)", type(exc).__name__)

    def _active_installation_ids(self) -> tuple[int, ...]:
        tp = getattr(self._client, "token_provider", None)
        if tp is None:
            return ()
        raw_ids: list[int] = []
        if callable(fn := getattr(tp, "installation_ids", None)):
            raw_ids.extend(i for i in fn() if type(i) is int and i > 0)
        if type(cfg_iid := getattr(getattr(tp, "config", None), "installation_id", None)) is int and cfg_iid > 0:
            raw_ids.append(cfg_iid)
        is_halted = getattr(tp, "is_halted_for", None)
        return tuple(sorted({i for i in raw_ids if not (callable(is_halted) and is_halted(installation_id=i))}))

    def emit_worker_heartbeats(self, *, worker_id: str | None = None, state_store: GateStateStore | None = None) -> int:
        """Emit throttled signed ``worker_heartbeat`` gate events for active workers."""
        store = state_store if state_store is not None else self._state_store
        if self._gate_event_emitter is None or self._dry_run or store is None:
            return 0
        try:
            if not (active_iids := self._active_installation_ids()):
                return 0
            now_ts = self._clock()
            if not (workers := store.list_workers(now=now_ts)):
                return 0
            queued_count = min(10_000, max(0, int((store.queue_summary(now=now_ts).get("counts") or {}).get("queued", 0))))
            event_at, emitted = _utc_iso(now_ts), 0
            for worker in workers:
                wid = str(worker.get("worker_id") or "").strip()
                if worker.get("stale") is True or not wid or (worker_id is not None and wid != worker_id):
                    continue
                pub_wid = _public_worker_id(wid, str(worker.get("host") or ""))
                raw_lh = worker.get("lane_health")
                lane_health = dict(raw_lh) if isinstance(raw_lh, Mapping) and raw_lh else {str(ln): "healthy" for ln in (worker.get("lanes") or ()) if isinstance(ln, str) and ln}
                active_count = min(1000, max(0, int(worker.get("in_flight_jobs", 0) or 0), int(worker.get("active_jobs", 0) or 0)))
                cli_version = str(worker.get("version") or "").strip()
                for iid in active_iids:
                    key = (iid, pub_wid)
                    with self._worker_heartbeat_lock:
                        prev = self._worker_heartbeat_last_emitted.get(key)
                        if prev is not None and (now_ts - prev) < self._worker_heartbeat_interval_seconds:
                            continue
                        self._worker_heartbeat_last_emitted[key] = now_ts
                        self._worker_heartbeat_last_emitted.move_to_end(key)
                        while len(self._worker_heartbeat_last_emitted) > MAX_WORKER_HEARTBEAT_THROTTLE_ENTRIES:
                            self._worker_heartbeat_last_emitted.popitem(last=False)
                    if self._gate_event_emitter.emit_worker_heartbeat(installation_id=iid, worker_id=pub_wid, cli_version=cli_version, lane_health=lane_health, active_count=active_count, queued_count=queued_count, event_at=event_at):
                        emitted += 1
                    else:
                        with self._worker_heartbeat_lock:
                            if self._worker_heartbeat_last_emitted.get(key) == now_ts:
                                if prev is None: self._worker_heartbeat_last_emitted.pop(key, None)  # noqa: E701
                                else: self._worker_heartbeat_last_emitted[key] = prev  # noqa: E701
            return emitted
        except Exception as exc:
            logging.getLogger(__name__).warning("Worker heartbeat event emission failed (%s)", type(exc).__name__)
            return 0

    def forget_delivery(self, delivery_id: str) -> None:
        if self._webhook_debouncer is not None:
            self._webhook_debouncer.forget_delivery(delivery_id)
        else:
            self._deduplicator.forget(delivery_id)

    def clear_coalesced_deliveries(self, delivery_id: str | None) -> None:
        if self._webhook_debouncer is not None:
            self._webhook_debouncer.ack_delivery(delivery_id)

    def _on_debounced_dispatch_error(self, task: ReconciliationTask, _dids: tuple[str, ...], exc: BaseException) -> None:
        self.invalidate_poll_freshness(task.repo, task.pr_number)
        logging.getLogger(__name__).warning("debounced webhook dispatch failed for %s: %s", task.repo, type(exc).__name__)

    def _dispatch_debounced_task(self, task: ReconciliationTask) -> DispatchReceipt:
        tp = self._client.token_provider
        mapped_iid = tp.mapped_installation_id(task.repo)
        effective_iid = task.installation_id if task.installation_id is not None else tp.config.installation_id
        if not self._client.allowlist.contains(task.repo) or tp.is_halted_for(repo=task.repo, installation_id=effective_iid) or (mapped_iid is not None and effective_iid is not None and mapped_iid != effective_iid):
            raise TaskDispatchError(f"reconciler halted or stale installation binding for {task.repo}")
        receipt = self._dispatcher.dispatch(task)
        if not receipt.accepted:
            return receipt
        if receipt.mode == "inline" and isinstance(receipt.result, list):
            items = [item for item in receipt.result if isinstance(item, PrReconcileResult)]
            if any(item.status == "halted" for item in items) and task.delivery_id:
                self.forget_delivery(task.delivery_id)
            elif (inc := next((item for item in items if item.status in {"error", "head_moving"}), None)) is not None:
                detail = f" ({inc.error})" if inc.error else ""
                raise TaskDispatchError(f"inline webhook reconciliation incomplete: status={inc.status}{detail}")
        return receipt

    def _flush_debounced_for_lifecycle_event(self, task: ReconciliationTask) -> None:
        if self._webhook_debouncer is None:
            return
        shas = [s for s in (task.head_sha, task.previous_head_sha) if s]
        if not shas and task.pr_number is not None:
            with self._checkpoint_lock:
                if known := self._checkpoint.pr_heads.get(f"{task.repo}#{task.pr_number}"):
                    shas.append(known)
        for sha in dict.fromkeys(shas):
            self._webhook_debouncer.flush_key(task.repo, sha)

    @property
    def audit_dispatcher(self) -> IdempotentAuditDispatcher | None:
        return self._audit_dispatcher

    def set_audit_dispatcher(self, audit_dispatcher: IdempotentAuditDispatcher | None) -> None:
        if audit_dispatcher is not None and not isinstance(audit_dispatcher, IdempotentAuditDispatcher):
            raise TypeError("audit_dispatcher must be an IdempotentAuditDispatcher")
        if not self._dry_run: self._audit_dispatcher = audit_dispatcher  # noqa: E701
    @property
    def state_store(self) -> GateStateStore | None: return self._runtime.state_store  # noqa: E701
    def attach_state_store(self, state_store: GateStateStore | None) -> None:
        self._policy_manager.attach_state_store(state_store)
    def _clear_repo_etags(self, slug: str) -> None:
        self._policy_manager.clear_repo_etags(slug)
    def _is_policy_auto_read_enabled(self) -> bool:
        return self._policy_manager.is_policy_auto_read_enabled()
    def _auto_read_privacy_ok(self, repo_private: bool | None) -> bool:
        return self._policy_manager.auto_read_privacy_ok(repo_private)
    _branch_tag = staticmethod(policy_parity.RepoPolicyManager.branch_tag)
    _auto_read_actor_tag = staticmethod(policy_parity.RepoPolicyManager.auto_read_actor_tag)
    def _is_auto_read_expired(self, cached_at: float | None) -> bool:
        return self._policy_manager.is_auto_read_expired(cached_at)
    def _drop_mem_policy_locked(self, slug: str) -> None:
        self._policy_manager.drop_mem_policy_locked(slug)
    def _evict_store_policy_locked(self, slug: str, *, auto_read_only: bool) -> Exception | None:
        return self._policy_manager.evict_store_policy_locked(slug, auto_read_only=auto_read_only)
    def _load_policy_from_store_locked(self, slug: str, *, fail_closed: bool, default_branch: str = "", repo_private: bool | None = None) -> policy_parity.RepoPolicy | None:
        return self._policy_manager.load_policy_from_store_locked(slug, fail_closed=fail_closed, default_branch=default_branch, repo_private=repo_private)
    def _persist_policy_to_store_locked(self, slug: str, policy: policy_parity.RepoPolicy, projection: Mapping[str, Any], *, branch_tag: str, actor: str, now_ts: float) -> policy_parity.RepoPolicy:
        return self._policy_manager.persist_policy_to_store_locked(slug, policy, projection, branch_tag=branch_tag, actor=actor, now_ts=now_ts)
    def get_repo_policy(self, repo: str) -> policy_parity.RepoPolicy | None:
        return self._policy_manager.get_repo_policy(repo)
    def set_repo_policy(self, repo: str, policy: policy_parity.RepoPolicy) -> None:
        self._policy_manager.set_repo_policy(repo, policy)
    def invalidate_repo_policy(self, repo: str, *, auto_read_only: bool = False) -> bool:
        return self._policy_manager.invalidate_repo_policy(repo, auto_read_only=auto_read_only)
    def _record_pr_freshness_for_policy(self, slug: str, pr_number: int, head_sha: str, updated_at: str, state: str, policy_gen: int) -> bool:
        with self._policy_lock:
            if self._policy_generations.get(slug, 0) != policy_gen: return False  # noqa: E701
            with self._checkpoint_lock: self._record_pr_freshness_locked(slug, pr_number, head_sha, updated_at, state); return True  # noqa: E701,E702

    def invalidate_poll_freshness(self, repo: str, pr_number: int | None = None) -> None:
        slug = normalize_repo_slug(repo)
        with self._checkpoint_lock:
            keys = (f"{slug}#{pr_number}",) if pr_number is not None else tuple(k for k in self._pr_poll_freshness if k.startswith(f"{slug}#"))
            for key in keys:
                if (prev := self._pr_poll_freshness.get(key)) is not None:
                    self._pr_poll_freshness[key] = (prev[0], prev[1], "error", prev[3])

    @property
    def trusted_audit_app_slugs(self) -> tuple[str, ...]:
        return self._trusted_audit_app_slugs

    @property
    def trusted_audit_creators(self) -> tuple[str, ...]:
        return self._trusted_audit_creators

    @property
    def owner_logins(self) -> tuple[str, ...]:
        return self._owner_logins

    @property
    def repo_modes(self) -> dict[str, str]:
        return dict(self._repo_modes)

    @property
    def shadow_status_context(self) -> str | None:
        return self._shadow_status_context

    def repo_publish_mode(self, repo: str) -> str:
        return self._repo_modes.get(normalize_repo_slug(repo), "shadow")

    def publish_context_for_repo(self, repo: str) -> str | None:
        if not self._client.profile.mutations_enabled:
            return None
        return GATE_STATUS_CONTEXT if self.repo_publish_mode(repo) == "active" else self._shadow_status_context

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
            tp = self._client.token_provider
            relevant = any(self._client.allowlist.contains(r) for r in (*event.removed_repositories, *event.added_repositories))
            if event.installation_id is None or event.installation_id in tp.installation_ids() or relevant or (tp.config.installation_id is None and not tp.config.installation_ids and event.event_type == "installation" and str(event.action or "").strip().lower() in {"deleted", "suspend"}):
                diagnostic = tp.record_installation_event(
                    event.action,
                    removed_repositories=event.removed_repositories,
                    added_repositories=event.added_repositories,
                    installation_id=event.installation_id,
                )
                if diagnostic is not None:
                    if self._webhook_debouncer is not None:
                        self._webhook_debouncer.discard_where(lambda r, _s: tp.is_halted_for(repo=r) or not self._client.allowlist.contains(r))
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

        if event.event_type not in SUPPORTED_RECONCILE_EVENTS and event.event_type not in POLICY_INVALIDATION_EVENTS:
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
        if self._client.token_provider.is_halted_for(repo=event.repo_full_name):
            return WebhookHandleResult(
                status="halted",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
                owner_action=self._client.token_provider.owner_action_for(repo=event.repo_full_name),
            )
        if event.installation_id is not None:
            mapped_iid = self._client.token_provider.mapped_installation_id(event.repo_full_name)
            try:
                if mapped_iid is None: self._client.token_provider.register_repo_installation(event.repo_full_name, event.installation_id)  # noqa: E701
                elif mapped_iid != event.installation_id: raise GitHubAppAuthError("mismatched installation_id")  # noqa: E701
            except GitHubAppAuthError: return WebhookHandleResult(status="ignored_event", delivery_id=event.delivery_id, event_type=event.event_type, repo=event.repo_full_name, pr_number=event.pr_number)  # noqa: E701
            if self._client.token_provider.is_halted_for(repo=event.repo_full_name, installation_id=event.installation_id): return WebhookHandleResult(status="halted", delivery_id=event.delivery_id, event_type=event.event_type, repo=event.repo_full_name, pr_number=event.pr_number, owner_action=self._client.token_provider.owner_action_for(repo=event.repo_full_name, installation_id=event.installation_id))  # noqa: E701

        if event.event_type in POLICY_INVALIDATION_EVENTS:
            known_meta = getattr(self._client, "_known_repo_meta", None)
            target_branch = event.default_branch or (known_meta(event.repo_full_name)[0] if callable(known_meta) else "") or ""
            if not (target_branch and event.push_ref == f"refs/heads/{target_branch}" and event.push_touches_policy):
                return WebhookHandleResult(status="ignored_non_policy_push", delivery_id=event.delivery_id, event_type=event.event_type, repo=event.repo_full_name)
            try:
                invalidated = self.invalidate_repo_policy(event.repo_full_name, auto_read_only=True)
            except BaseException:
                self._deduplicator.forget(event.delivery_id)
                raise
            if invalidated and self._webhook_debouncer is not None:
                self._webhook_debouncer.flush_repo(event.repo_full_name)
            return WebhookHandleResult(status="policy_invalidated" if invalidated else "ignored_non_policy_push", delivery_id=event.delivery_id, event_type=event.event_type, repo=event.repo_full_name)

        # 5. Suppress verified self-echo webhooks and non-terminal CI lifecycle events.
        expected_creator = self._client.status_creator_login
        raw_app_slug = str(self._client.token_provider.config.app_slug or "").strip().lower()
        if raw_app_slug:
            expected_app_slug: str | None = raw_app_slug.removesuffix("[bot]")
        elif expected_creator and expected_creator.endswith("[bot]"):
            expected_app_slug = expected_creator[: -len("[bot]")]
        else:
            expected_app_slug = None
        if _is_self_echo_webhook(
            event,
            expected_creator=expected_creator,
            expected_app_slug=expected_app_slug,
        ):
            return WebhookHandleResult(
                status="ignored_self_echo",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
            )

        if _is_non_terminal_ci_webhook(event):
            return WebhookHandleResult(
                status="ignored_non_terminal_event",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                repo=event.repo_full_name,
                pr_number=event.pr_number,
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
            installation_id=(event.installation_id if event.installation_id != self._client.token_provider.config.installation_id else None),
            pr_number=event.pr_number,
            head_sha=event.head_sha,
            source="webhook",
            delivery_id=event.delivery_id,
            action=event.action, previous_head_sha=event.previous_head_sha, base_ref_changed=bool(event.previous_base_ref), label_name=event.label_name,
            now=self._clock(),
        )
        if self._webhook_debouncer is not None and self._webhook_debouncer.is_debounceable(task, event.event_type):
            sub = self._webhook_debouncer.submit(task, event_name=event.event_type)
            owner_act = self._client.token_provider.owner_action_for(repo=event.repo_full_name, installation_id=event.installation_id)
            if sub.debounced:
                return WebhookHandleResult(status="debounced", delivery_id=event.delivery_id, event_type=event.event_type, repo=event.repo_full_name, pr_number=event.pr_number, dispatch_receipt=DispatchReceipt(True, "debounced", task.task_id), owner_action=owner_act)
            receipt = sub.receipt
            halted_item = next((i for i in (receipt.result if receipt and receipt.mode == "inline" and isinstance(receipt.result, list) else ()) if isinstance(i, PrReconcileResult) and i.status == "halted"), None)
            return WebhookHandleResult(status="halted" if halted_item else "dispatched", delivery_id=event.delivery_id, event_type=event.event_type, repo=event.repo_full_name, pr_number=event.pr_number, dispatch_receipt=receipt, owner_action=(halted_item.owner_action or owner_act) if halted_item else owner_act)
        try:
            receipt = self._dispatcher.dispatch(task)
            if not receipt.accepted:
                raise TaskDispatchError(
                    f"webhook task dispatch rejected (mode={receipt.mode}, task_id={receipt.task_id})"
                )
        except BaseException:
            # Do not permanently suppress a failed or rejected webhook delivery so retries succeed.
            self._deduplicator.forget(event.delivery_id)
            self.invalidate_poll_freshness(event.repo_full_name, event.pr_number)
            raise
        if self._webhook_debouncer is not None:
            self._flush_debounced_for_lifecycle_event(task)

        # Surface incomplete or halted inline reconciliations instead of swallowing them
        # as HTTP 200 "dispatched" with the delivery permanently deduplicated.
        if receipt.mode == "inline" and isinstance(receipt.result, list):
            inline_results = [
                item for item in receipt.result if isinstance(item, PrReconcileResult)
            ]
            halted_item = next(
                (item for item in inline_results if item.status == "halted"),
                None,
            )
            if halted_item is not None:
                self._deduplicator.forget(event.delivery_id)
                return WebhookHandleResult(
                    status="halted",
                    delivery_id=event.delivery_id,
                    event_type=event.event_type,
                    repo=event.repo_full_name,
                    pr_number=event.pr_number,
                    dispatch_receipt=receipt,
                    owner_action=halted_item.owner_action or self._client.token_provider.owner_action_for(repo=event.repo_full_name, installation_id=event.installation_id),
                )
            incomplete_item = next(
                (item for item in inline_results if item.status in {"error", "head_moving"}),
                None,
            )
            if incomplete_item is not None:
                self._deduplicator.forget(event.delivery_id)
                detail = f" ({incomplete_item.error})" if incomplete_item.error else ""
                raise TaskDispatchError(
                    f"inline webhook reconciliation incomplete: "
                    f"status={incomplete_item.status}{detail}"
                )

        if event.event_type == "pull_request" and event.action in {"opened", "reopened", "closed"} and event.pr_number is not None and event.pr_event_at and (event.action != "closed" or type(event.pr_merged) is bool):
            pr_state = "merged" if event.action == "closed" and event.pr_merged is True else ("closed" if event.action == "closed" else "open")
            self._emit_pr_lifecycle(
                slug=event.repo_full_name, pr_number=event.pr_number, pr_state=pr_state,
                installation_id=event.installation_id, repository_id=event.repo_id, event_at=event.pr_event_at,
                pr_title=event.pr_title, builder_vendor=_resolve_builder_vendor(event.pr_builder_labels),
            )

        return WebhookHandleResult(
            status="dispatched",
            delivery_id=event.delivery_id,
            event_type=event.event_type,
            repo=event.repo_full_name,
            pr_number=event.pr_number,
            dispatch_receipt=receipt,
            owner_action=self._client.token_provider.owner_action_for(repo=event.repo_full_name, installation_id=event.installation_id),
        )

    def execute_task(self, task: ReconciliationTask) -> list[PrReconcileResult]:
        """Execute a reconciliation task (invoked inline or by a worker callback)."""

        slug = self._client.allowlist.assert_allowed(task.repo)
        if task.installation_id is not None and self._client.token_provider.mapped_installation_id(slug) is None and not self._client.token_provider.is_halted_for(repo=slug):
            self._client.token_provider.register_repo_installation(slug, task.installation_id)
        if task.pr_number is not None:
            result = self.reconcile_pr(
                slug,
                task.pr_number,
                repo_id=task.repo_id,
                expected_head_sha=task.head_sha,
                source=task.source,
                delivery_id=task.delivery_id,
                event_action=task.action, previous_head_sha=task.previous_head_sha, base_ref_changed=task.base_ref_changed, label_name=task.label_name,
            )
            return [result]

        # Commit-level webhook without PR number (e.g., status/workflow_run): find matching open PRs.
        try:
            pulls, _, _ = self._fetch_authoritative_open_pulls(slug)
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
                    event_action=task.action, previous_head_sha=task.previous_head_sha, base_ref_changed=task.base_ref_changed, label_name=task.label_name,
                )
            )
        return results

    def _build_snapshot(
        self,
        slug: str,
        pr_payload: Mapping[str, Any],
    ) -> PullRequestSnapshot:
        return snapshot_builder.build_snapshot(self, slug, pr_payload)

    def _fetch_cached_workflow_run(self, slug: str, rid: int) -> Mapping[str, Any] | None:
        return snapshot_builder.fetch_cached_workflow_run(self, slug, rid)
    def _effective_publish_context(self, slug: str, publish_context: str | None, repo_policy: policy_parity.RepoPolicy | None) -> str | None:
        return (self._shadow_status_context if (self._shadow_status_context and ((rc := getattr(self._client, "_repo_status_contexts", None)) is None or rc.get(slug) == self._shadow_status_context)) else None) if (publish_context == GATE_STATUS_CONTEXT and repo_policy is not None and repo_policy.policy_error is None and repo_policy.gate_publisher_explicit and repo_policy.gate_publisher != "cloud_app") else publish_context

    def _resolve_repo_policy(self, slug: str, default_branch: str | None = None, *, repo_private: bool | None = None, halt_on_unauthorized: bool = True, allow_retry: bool = True) -> policy_parity.RepoPolicy | None:
        return self._policy_manager.resolve_repo_policy(
            slug,
            default_branch,
            repo_private=repo_private,
            halt_on_unauthorized=halt_on_unauthorized,
            allow_retry=allow_retry,
        )

    def _reconcile_active_pr_ops(
        self, snapshot: PullRequestSnapshot, pr: Mapping[str, Any], *, source: str, delivery_id: str | None,
        event_action: str, previous_head_sha: str, base_ref_changed: bool, label_name: str,
        skip_audit_dispatch: bool = False, skip_fix_round_dispatch: bool = False,
    ) -> tuple[tuple[str, ...], str | None] | None:
        if self._dry_run: return  # noqa: E701
        client, policy = self._client, snapshot.repo_policy
        slug, number, sha = snapshot.repo, snapshot.pr_number, snapshot.head_sha
        head_repo = pr.get("head", {}).get("repo") if isinstance(pr.get("head"), Mapping) else None
        if (not isinstance(head_repo, Mapping) or str(head_repo.get("full_name") or "").strip().lower() != slug
                or (policy and policy.policy_error is not None) or not self._fetch_comments_metadata):
            return
        cfg, labels = (policy.pr_ops_config if policy else None) or {}, set(snapshot.labels)
        trusted = tuple(dict.fromkeys(("github-actions[bot]", snapshot.app_bot_login, pr_ops_parity._norm_bot_login(client.status_creator_login))))
        existing = extract_exact_head_audit_verdicts(snapshot, trusted_audit_app_slugs=self._trusted_audit_app_slugs,
            trusted_audit_creators=self._trusted_audit_creators)
        lanes, plan, fresh = pr_ops.extract_lane_specs(cfg), None, {}
        if "lanes" in cfg:
            if (reviews := snapshot.reviews) is None:
                read_reviews = getattr(client, "list_pull_reviews", None)
                reviews = read_reviews(slug, number) if read_reviews else ()
            signals = owner_and_fix_ops.extract_trailer_and_saas_verdicts(
                cfg=cfg, pr_number=number, head_sha=sha, comments=snapshot.comments, reviews=reviews,
                check_runs=snapshot.check_runs)
            # Resolve dispatch aliases before comparing exact-HEAD and trailer evidence.
            terminal = {k: v.upper() for k, v in existing.items() if v != "pending"}
            for lane_id, verdict in pr_ops_parity._resolve_lane_verdicts(lanes, terminal).items():
                if signals.get(lane_id) != "blocked":
                    signals[lane_id] = "blocked" if verdict == "BLOCKED" else "done"
            fresh = owner_and_fix_ops.to_pr_ops_fresh_verdicts(signals)
            existing.update({k: v.lower() for k, v in fresh.items()})
            messages, commit_authors = (), None
            if "builder_identity" in cfg:
                exp_c = pr.get("commits")
                if type(exp_c) is not int or exp_c < 1:
                    return tuple(labels), None
                commits = client.list_pull_commits(slug, number)
                shas = [s for row in commits if isinstance(row, Mapping) and policy_parity._FULL_SHA_RE.fullmatch(s := str(row.get("sha") or "").strip().lower())]
                if (len(commits) != exp_c or len(shas) != exp_c or len(set(shas)) != exp_c or shas[-1] != sha.lower()
                        or any(not isinstance(row, Mapping) or not isinstance(row.get("commit"), Mapping) or not isinstance(row["commit"].get("message"), str) for row in commits)):
                    return tuple(labels), None
                messages = tuple(row["commit"]["message"] for row in commits)
                pr_bot_ok = _verified_external_bot_pr_author(pr) is not None
                commit_authors = tuple(_verified_external_bot_commit_author(row) if pr_bot_ok else None for row in commits)
            owners = policy_parity.merge_decision_authorities(policy.owner_logins if policy else (), snapshot.owner_logins)
            plan_kw = dict(
                repo=slug, pr_number=number, cfg=cfg, head_sha=sha, head_ref=snapshot.head_ref, base_ref=snapshot.base_ref,
                pr_author=snapshot.author, current_labels=snapshot.labels, comments=snapshot.comments, commit_messages=messages,
                commit_authors=commit_authors,
                decision_authorities=policy_parity.effective_decision_authorities(snapshot, owners=owners),
                trusted_checkin_authors=trusted, fresh_verdicts=fresh,
            )
            plan = pr_ops_parity.reconcile_cloud_gate_pr_ops(
                profile=client.profile, client=GitHubAppPrOpsClient(client), allowlist=client.allowlist, repo_modes=self._repo_modes,
                event_action=event_action if event_action in pr_ops_parity.SUPPORTED_PR_OPS_ACTIONS else "poll",
                previous_head_sha=previous_head_sha, base_ref_changed=base_ref_changed, changed_label=label_name, **plan_kw,
            )
            if plan.status == "skipped" and plan.has_mutations:  # Live PR drifted before application.
                return tuple(labels), None
            if plan.applied:
                labels.difference_update(plan.labels_to_remove)
                labels.update(plan.labels_to_add, plan.p2_checkin_labels_to_add)

        common = dict(repo=slug, head_sha=sha, cfg=cfg, existing_comments=snapshot.comments, trusted_comment_authors=trusted)
        assigned = {user["login"] for user in pr.get("assignees") or ()}
        surface = cfg.get("owner_surface", {})
        owner = snapshot.owner_logins[0] if len(snapshot.owner_logins) == 1 and not surface.get("owner_login") else ""
        attention = {name.lower() for name in (*pr_ops_parity._owner_surface_labels(cfg), surface.get("owner_sitting_label") or "owner-sitting")}
        for label in sorted((s for s in labels if s.lower() in attention), key=lambda s: (s.lower() != label_name.lower(), s)):
            notify = owner_and_fix_ops.plan_owner_notification(number=number, label=label, owner_login=owner, current_assignees=assigned, **common)
            if notify.status == "ok":
                for assignee in notify.assignees_to_add:
                    client.assign_issue(slug, number, assignee)
                    assigned.add(assignee)
                if notify.comment_body:
                    client.post_managed_issue_comment(slug, number, notify.comment_body)
        if plan is not None and plan.status != "ok":
            if (plan.status == "skipped" and not plan.has_mutations and not plan.lineage_status
                    and bool(getattr(policy, "steward_surface_ci_failures", False))):
                try:
                    chk = pr_ops_parity.plan_pr_ops(event_action="poll", app_bot_login=snapshot.app_bot_login, **plan_kw)
                except (ValueError, KeyError, TypeError, pr_ops_parity.lineage_core.ContractError):
                    return tuple(labels), None
                return (tuple(labels), chk.current_writer or "") if chk.status == "ok" else (tuple(labels), None)
            return tuple(labels), None
        if not skip_fix_round_dispatch:
            for lane in lanes:
                if fresh.get(lane.id, fresh.get(lane.dispatch_lane)) == "BLOCKED":
                    fix = owner_and_fix_ops.plan_fix_round_dispatch(pr_number=number, event_label=lane.blocked,
                        current_labels=labels, builder_lane=plan.current_writer, **common)
                    if fix.status == "ok" and fix.comment_body:
                        client.post_managed_issue_comment(slug, number, fix.comment_body)

        if self._audit_dispatcher is None or skip_audit_dispatch:
            return tuple(labels), (plan.current_writer if plan is not None else "")
        excluded = set(_builder_vendors(tuple(labels)))
        if plan is not None:
            excluded.update(plan.contributors, (plan.current_writer,))
            required = [lane.id for lane in lanes if not lane.manual
                        and not any(vendor_families.same_vendor_family(lane.author_lane, v) for v in excluded)]
        else:
            required = []
        requests = audit_dispatch.plan_lane_audit_dispatches(slug, number, sha, required, existing_verdicts=existing,
            ledger=self._audit_dispatcher.ledger, excluded_vendors=excluded - {"", *_NON_AGENT_BUILDER_LANES}, claim=False, now=self._clock())
        for req in requests:
            client.token_provider.assert_not_halted(repo=slug)
            task = ReconciliationTask.create(repo=req.repo, repo_id=snapshot.repo_id, pr_number=req.pr_number,
                head_sha=req.head_sha, source=source, delivery_id=delivery_id, now=self._clock(), lane=req.lane)
            try:
                receipt = self._audit_dispatcher.dispatch(task)
            except (*_FATAL_AUTH_ERRORS, TaskDispatchError):
                raise
            except Exception as exc:
                raise TaskDispatchError(f"audit dispatch failed for {req.lane}: {type(exc).__name__}") from exc
            if not receipt.accepted and receipt.mode != "deduped":
                raise TaskDispatchError(f"audit dispatch rejected for {req.lane}")
        return tuple(labels), (plan.current_writer if plan is not None else "")

    def _reconcile_pr_steward_branch_update(
        self, snapshot: PullRequestSnapshot, confirmed_pr: Mapping[str, Any], *,
        repo_mode: str, publish_context: str | None, snapshot_policy_gen: int,
    ) -> tuple[str, str | None]:
        """Best-effort fail-closed behind-base PR branch update (('updated'|'ambiguous'|'drifted'|'skipped', observed_head_sha))."""
        return steward.reconcile_pr_steward_branch_update(
            self,
            snapshot,
            confirmed_pr,
            repo_mode=repo_mode,
            publish_context=publish_context,
            snapshot_policy_gen=snapshot_policy_gen,
        )

    def _summarize_snapshot_ci_for_steward(self, snapshot: PullRequestSnapshot) -> tuple[list[dict[str, str]], bool, bool]:
        """Summarize snapshot check runs and commit statuses with exact gate semantics."""
        return steward.summarize_snapshot_ci_for_steward(snapshot)

    def _reconcile_pr_steward_ci_comments(
        self, snapshot: PullRequestSnapshot, confirmed_pr: Mapping[str, Any], *,
        repo_mode: str, publish_context: str | None, snapshot_policy_gen: int,
        resolved_labels: Sequence[str] | None = None, resolved_builder: str | None = "",
        snapshot_started_at: float | None = None,
    ) -> str:
        """Best-effort fail-closed rolling PR steward comment driven purely by snapshot CI."""
        return steward.reconcile_pr_steward_ci_comments(
            self,
            snapshot,
            confirmed_pr,
            repo_mode=repo_mode,
            publish_context=publish_context,
            snapshot_policy_gen=snapshot_policy_gen,
            resolved_labels=resolved_labels,
            resolved_builder=resolved_builder,
            snapshot_started_at=snapshot_started_at,
        )

    def _maybe_auto_merge_pr(self, snapshot: PullRequestSnapshot, confirmed_pr: Mapping[str, Any], *, effective_verdict: GateVerdict, publish_result: StatusPublishResult, repo_mode: str, publish_context: str | None, snapshot_policy_gen: int) -> bool:
        """Strictly fail-closed opt-in squash auto-merge for clean, non-protected PRs."""
        return steward.maybe_auto_merge_pr(self, snapshot, confirmed_pr, effective_verdict=effective_verdict, publish_result=publish_result, repo_mode=repo_mode, publish_context=publish_context, snapshot_policy_gen=snapshot_policy_gen)

    def _maybe_log_p2_cap_followup(self, snapshot: PullRequestSnapshot, confirmed_pr: Mapping[str, Any], *, verdict: GateVerdict, repo_mode: str, publish_context: str | None, snapshot_policy_gen: int, dry_run: bool = False, posted_graduation: list[bool] | None = None) -> tuple[PullRequestSnapshot, GateVerdict] | _HeadMoved:
        """Auto-file sanitized P2 follow-up issue + PR graduation comment in ``active_pr_ops``."""
        return _run_p2_cap_followup(self, snapshot, confirmed_pr, verdict=verdict, repo_mode=repo_mode, publish_context=publish_context, snapshot_policy_gen=snapshot_policy_gen, dry_run=dry_run, posted_graduation=posted_graduation)

    def reconcile_pr(
        self,
        repo: str,
        pr_number: int,
        *,
        repo_id: int | None = None,
        expected_head_sha: str | None = None,
        source: str = "poll",
        delivery_id: str | None = None,
        event_action: str = "", previous_head_sha: str = "", base_ref_changed: bool = False, label_name: str = "",
        dry_run: bool = False,
    ) -> PrReconcileResult:
        """Deterministically evaluate live PR state under per-head coordination lock."""

        slug = self._client.allowlist.assert_allowed(repo)
        effective_dry_run = bool(dry_run or self._dry_run)
        repo_mode = self.repo_publish_mode(slug)
        cached_policy = self.get_repo_policy(slug)
        publish_context = None if effective_dry_run else self._effective_publish_context(slug, self.publish_context_for_repo(slug), cached_policy)
        last_policy: list[policy_parity.RepoPolicy | None] = [cached_policy]

        try:
            self._client.token_provider.assert_not_halted(repo=slug)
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
            self._forget_open_pr(slug, pr_number)
            return PrReconcileResult(
                repo=slug,
                pr_number=pr_number,
                head_sha=live_head,
                source=source,
                profile=self._client.profile.name,
                status="pr_closed",
                stale_expected_head=stale_expected,
            )

        self._remember_open_pr(slug, pr_number)
        locked_head = live_head
        locked_repo_id = resolved_repo_id
        last_drift_reason = "head_moving"
        ops_event_consumed = False
        trigger_state: list[Any] = [source, delivery_id]

        for _attempt in range(MAX_HEAD_RACE_RETRIES):
            coord_key: EvaluationKey = (
                str(locked_repo_id) if locked_repo_id is not None else slug,
                pr_number,
                locked_head,
            )
            current_locked_head = locked_head
            pass_count = 0

            def _evaluate_fresh_once(
                expected_lock_head: str = current_locked_head,
                expected_repo_id: int | None = locked_repo_id,
                is_stale_expected: bool = stale_expected,
                publish_context: str | None = publish_context,
            ) -> PrReconcileResult | _HeadMoved:
                nonlocal pass_count, ops_event_consumed
                pass_count += 1
                default_trigger = trigger_state if pass_count == 1 else [source, None]
                active_trigger = self._coordinator.current_trigger(default_trigger)
                pass_source, pass_delivery_id = active_trigger[0], active_trigger[1]

                def _emit_pass(snap: PullRequestSnapshot | None, **kwargs: Any) -> None:
                    if active_trigger[1] is not None:
                        active_trigger[1] = None
                    self._emit_gate_evaluation(snap, source=pass_source, delivery_id=pass_delivery_id, **kwargs)
                # Hold a SINGLE per-(repo, head_sha) coordination lock continuously across
                # live PR + peer evaluation AND bounded commit-status publication.
                with self._head_coordination_lock(slug, expected_lock_head):
                    fresh_pr = self._client.get_pull_request(slug, pr_number)
                    if fresh_pr is None or str(fresh_pr.get("state") or "").lower() != "open":
                        self._forget_open_pr(slug, pr_number)
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=expected_lock_head,
                            source=source,
                            profile=self._client.profile.name,
                            status="pr_closed",
                            stale_expected_head=is_stale_expected,
                        )
                    fresh_head = str((fresh_pr.get("head") or {}).get("sha") or "").lower()
                    fresh_repo = (fresh_pr.get("base") or {}).get("repo") or {}
                    fresh_repo_id = (
                        fresh_repo.get("id")
                        if type(fresh_repo.get("id")) is int and fresh_repo.get("id") > 0
                        else expected_repo_id
                    )
                    if fresh_head and fresh_head != expected_lock_head:
                        # Head advanced between initial fetch and lock acquisition; release
                        # this stale lock and re-coordinate under the actual snapshot HEAD.
                        return _HeadMoved(head_sha=fresh_head, repo_id=fresh_repo_id)

                    override_recheck_failed = False
                    with self._policy_lock:
                        snapshot_policy_gen = self._policy_generations.get(slug, 0)
                    snapshot_started_at = self._clock()
                    try:
                        snapshot = self._build_snapshot(slug, fresh_pr)
                        last_policy[0] = snapshot.repo_policy
                        publish_context = None if effective_dry_run else self._effective_publish_context(slug, self.publish_context_for_repo(slug), snapshot.repo_policy)
                        # Revalidate PR state and head.sha AFTER collecting checks, statuses,
                        # comments, and changed-file metadata so a push racing with
                        # /pulls/{n}/files cannot publish a verdict from mixed-HEAD metadata.
                        confirmed_pr = self._client.get_pull_request(slug, pr_number)
                        if (
                            snapshot.invalid_gate_override_reason is None
                            and self._gate_override_label
                            and snapshot.owner_logins
                            and any(lbl.strip().lower() == self._gate_override_label for lbl in snapshot.labels)
                        ):
                            override_recheck_failed = not has_exact_head_owner_gate_override(
                                self._client.list_issue_timeline(slug, pr_number),
                                labels=snapshot.labels,
                                head_sha=snapshot.head_sha,
                                owner_logins=snapshot.owner_logins,
                                override_label=self._gate_override_label,
                                pr_author=snapshot.author,
                                repo=snapshot.repo,
                                allow_solo_org=_allow_solo_org(snapshot.repo_policy, repo_owner_type=snapshot.repo_owner_type),
                            )
                    except _FATAL_AUTH_ERRORS:
                        raise
                    except (GitHubAPIError, GitHubAppAuthError) as exc:
                        # Fail closed: invalidate any stale code-mower/gate 'success' standing
                        # on expected_lock_head before returning status="error".
                        err_label = _transient_error_label(exc)
                        withheld = GateVerdict(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=expected_lock_head,
                            state="pending",
                            context=publish_context or GATE_STATUS_CONTEXT,
                            description=(
                                f"Withheld gate status for {expected_lock_head[:7]}: "
                                f"primary evaluation incomplete ({err_label})"
                            )[:140],
                            reasons=("primary_evaluation_incomplete",),
                        )
                        pub_err: StatusPublishResult | None = None
                        if (
                            publish_context is not None
                            and not self._client.token_provider.is_halted_for(repo=slug)
                            and expected_lock_head
                        ):
                            try:
                                pub_err = self._client.publish_commit_status_idempotent(
                                    slug,
                                    expected_lock_head,
                                    state=withheld.state,
                                    description=withheld.description,
                                    context=withheld.context,
                                    target_url=withheld.target_url,
                                )
                            except _FATAL_AUTH_ERRORS:
                                raise
                            except (GitHubAPIError, GitHubAppAuthError):
                                pub_err = None
                        if not effective_dry_run:
                            _emit_pass(None, verdict=withheld, repo_mode=repo_mode, publish_context=publish_context, repository_id=fresh_repo_id, repo=slug, pr_number=pr_number, head_sha=expected_lock_head, policy=last_policy[0])
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=expected_lock_head,
                            source=source,
                            profile=self._client.profile.name,
                            status="error",
                            verdict=withheld,
                            publish_result=pub_err,
                            stale_expected_head=is_stale_expected,
                            error=err_label,
                        )
                    if (
                        confirmed_pr is None
                        or str(confirmed_pr.get("state") or "").lower() != "open"
                    ):
                        self._forget_open_pr(slug, pr_number)
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=expected_lock_head,
                            source=source,
                            profile=self._client.profile.name,
                            status="pr_closed",
                            stale_expected_head=is_stale_expected,
                        )
                    confirmed_head = str(
                        (confirmed_pr.get("head") or {}).get("sha") or ""
                    ).lower()
                    confirmed_repo = (confirmed_pr.get("base") or {}).get("repo") or {}
                    confirmed_repo_id = (
                        confirmed_repo.get("id")
                        if type(confirmed_repo.get("id")) is int and confirmed_repo.get("id") > 0
                        else fresh_repo_id
                    )
                    if confirmed_head and confirmed_head != snapshot.head_sha:
                        return _HeadMoved(
                            head_sha=confirmed_head,
                            repo_id=confirmed_repo_id,
                            reason="head_moving",
                        )
                    if override_recheck_failed or _pr_metadata_fingerprint(confirmed_pr) != _pr_metadata_fingerprint(fresh_pr):
                        return _HeadMoved(
                            head_sha=confirmed_head or snapshot.head_sha,
                            repo_id=confirmed_repo_id,
                            reason="pr_metadata_drifted",
                        )

                    verdict, grad_written = self._evaluator(snapshot), []
                    followup_res = self._maybe_log_p2_cap_followup(snapshot, confirmed_pr, verdict=verdict, repo_mode=repo_mode, publish_context=publish_context, snapshot_policy_gen=snapshot_policy_gen, dry_run=effective_dry_run, posted_graduation=grad_written)
                    if isinstance(followup_res, _HeadMoved):
                        return followup_res
                    snapshot, verdict = followup_res
                    with self._checkpoint_lock:
                        self._set_pr_head_locked(slug, pr_number, snapshot.head_sha)
                        self._set_pr_verdict_locked(slug, pr_number, verdict)

                    peer_snapshots: dict[int, PullRequestSnapshot] = {}
                    peer_verdicts, incomplete_peers = (
                        self._collect_live_shared_head_peer_verdicts(
                            slug,
                            pr_number,
                            snapshot.head_sha,
                            peer_snapshots=peer_snapshots,
                        )
                    )
                    if incomplete_peers:
                        # Fail closed in BOTH shadow and active profiles: NEVER report or
                        # publish success from a partial subset of peers; in active mode,
                        # publish a bounded fail-closed 'error' status to invalidate any
                        # prior 'success' status standing on this shared head_sha.
                        details = ", ".join(incomplete_peers[:3])
                        withheld = GateVerdict(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=snapshot.head_sha,
                            state="error",
                            context=publish_context or GATE_STATUS_CONTEXT,
                            description=(
                                f"Withheld gate status for {snapshot.head_sha[:7]}: "
                                f"incomplete peer evaluation ({details})"
                            )[:140],
                            reasons=("shared_head_peer_incomplete",),
                        )
                        pub_err: StatusPublishResult | None = None
                        if (
                            publish_context is not None
                            and not self._client.token_provider.is_halted_for(repo=slug)
                        ):
                            try:
                                pub_err = self._client.publish_commit_status_idempotent(
                                    slug,
                                    snapshot.head_sha,
                                    state=withheld.state,
                                    description=withheld.description,
                                    context=withheld.context,
                                    target_url=withheld.target_url,
                                )
                            except _FATAL_AUTH_ERRORS:
                                raise
                            except (GitHubAPIError, GitHubAppAuthError):
                                # If GitHub itself is unreachable, still return status="error".
                                pub_err = None
                        if not effective_dry_run:
                            _emit_pass(snapshot, verdict=withheld, repo_mode=repo_mode, publish_context=publish_context, repository_id=confirmed_repo_id, peer_verdicts=peer_verdicts, peer_snapshots=peer_snapshots)
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=snapshot.head_sha,
                            source=source,
                            profile=self._client.profile.name,
                            status="error",
                            verdict=withheld,
                            publish_result=pub_err,
                            stale_expected_head=is_stale_expected,
                            error=f"incomplete shared-HEAD peer evaluation: {details}",
                        )

                    effective_verdict = aggregate_shared_head_verdict(
                        [verdict, *peer_verdicts]
                    )
                    if publish_context is None:
                        if not self._record_pr_freshness_for_policy(slug, pr_number, snapshot.head_sha, snapshot.updated_at, f"shadow:{effective_verdict.state}", snapshot_policy_gen):
                            return _HeadMoved(head_sha=expected_lock_head, repo_id=fresh_repo_id, reason="pr_metadata_drifted")
                        if not effective_dry_run:
                            _emit_pass(snapshot, verdict=effective_verdict, repo_mode=repo_mode, publish_context=publish_context, repository_id=confirmed_repo_id, primary_verdict=verdict, peer_verdicts=peer_verdicts, peer_snapshots=peer_snapshots)
                        return PrReconcileResult(
                            repo=slug,
                            pr_number=pr_number,
                            head_sha=snapshot.head_sha,
                            source=source,
                            profile=repo_mode,
                            status="shadow_observed",
                            verdict=effective_verdict,
                            stale_expected_head=is_stale_expected,
                        )

                    with self._policy_lock:
                        if self._policy_generations.get(slug, 0) != snapshot_policy_gen:
                            return _HeadMoved(head_sha=expected_lock_head, repo_id=fresh_repo_id, reason="pr_metadata_drifted")
                    effective_verdict = replace(effective_verdict, context=publish_context)
                    pub = self._client.publish_commit_status_idempotent(
                        slug,
                        snapshot.head_sha,
                        state=effective_verdict.state,
                        description=effective_verdict.description,
                        context=effective_verdict.context,
                        target_url=effective_verdict.target_url,
                    )
                    with self._policy_lock:
                        if self._policy_generations.get(slug, 0) != snapshot_policy_gen:
                            return _HeadMoved(head_sha=expected_lock_head, repo_id=fresh_repo_id, reason="pr_metadata_drifted")
                    if not effective_dry_run:
                        _emit_pass(snapshot, verdict=effective_verdict, repo_mode=repo_mode, publish_context=publish_context, repository_id=confirmed_repo_id, primary_verdict=verdict, peer_verdicts=peer_verdicts, peer_snapshots=peer_snapshots)
                    profile, branch_updated, steward_upd, steward_ci = self._client.profile, False, "skipped", "skipped"
                    if (profile.name == "active_pr_ops" and profile.allows_pr_ops and repo_mode == "active"
                            and self._client.token_provider.config.profile.name == profile.name
                            and publish_context == GATE_STATUS_CONTEXT and not self._client.token_provider.is_halted_for(repo=slug)):
                        size_exceeded = "pr_size_exceeded" in verdict.reasons or (
                            (sv := _pr_size_guardrail(snapshot, slug.split("/", 1)[0] if "/" in slug else "")) is not None
                            and "pr_size_exceeded" in sv.reasons
                        )
                        graduated = "p2_round_limit_graduated" in verdict.reasons or (bool(grad_written) and verdict.state == "pending" and verdict.reasons == ("p2_cap_followup_logging_required",))
                        use_poll = pass_count > 1 or ops_event_consumed
                        ops_event_consumed = True
                        ops_res = self._reconcile_active_pr_ops(snapshot, confirmed_pr, source=pass_source, delivery_id=pass_delivery_id,
                            skip_audit_dispatch=size_exceeded or graduated, skip_fix_round_dispatch=graduated,
                            event_action="poll" if use_poll else event_action, previous_head_sha="" if use_poll else previous_head_sha,
                            base_ref_changed=False if use_poll else base_ref_changed, label_name="" if use_poll else label_name)
                        res_labels, res_builder = ops_res if isinstance(ops_res, tuple) and len(ops_res) == 2 else (snapshot.labels, "")
                        steward_ci = self._reconcile_pr_steward_ci_comments(
                            snapshot, confirmed_pr, repo_mode=repo_mode, publish_context=publish_context,
                            snapshot_policy_gen=snapshot_policy_gen, resolved_labels=res_labels, resolved_builder=res_builder,
                            snapshot_started_at=snapshot_started_at,
                        )
                        steward_upd, steward_head = self._reconcile_pr_steward_branch_update(snapshot, confirmed_pr, repo_mode=repo_mode, publish_context=publish_context, snapshot_policy_gen=snapshot_policy_gen)
                        if steward_upd == "drifted" and (effective_verdict.state == "success" or (steward_head and steward_head != snapshot.head_sha)):
                            return _HeadMoved(head_sha=steward_head or expected_lock_head, repo_id=fresh_repo_id, reason="pr_metadata_drifted")
                        branch_updated = steward_upd in {"updated", "ambiguous", "drifted"}
                    auto_merged = False if branch_updated else self._maybe_auto_merge_pr(
                        snapshot, confirmed_pr, effective_verdict=effective_verdict, publish_result=pub,
                        repo_mode=repo_mode, publish_context=publish_context, snapshot_policy_gen=snapshot_policy_gen,
                    )
                    if auto_merged:
                        self._forget_open_pr(slug, pr_number)
                    else:
                        freshness_state = (
                            f"{publish_context}:steward_metadata_drifted" if steward_upd == "drifted"
                            else f"{publish_context}:branch_update_pending" if branch_updated
                            else f"{publish_context}:steward_branch_update_retry" if steward_upd == "retry"
                            else f"{publish_context}:steward_ci_comment_retry" if steward_ci == "retry"
                            else f"{publish_context}:{effective_verdict.state}"
                        )
                        if not self._record_pr_freshness_for_policy(slug, pr_number, snapshot.head_sha, snapshot.updated_at, freshness_state, snapshot_policy_gen):
                            return _HeadMoved(head_sha=expected_lock_head, repo_id=fresh_repo_id, reason="pr_metadata_drifted")
                    return PrReconcileResult(
                        repo=slug,
                        pr_number=pr_number,
                        head_sha=snapshot.head_sha,
                        source=source,
                        profile=repo_mode,
                        status=pub.action,
                        verdict=effective_verdict,
                        publish_result=pub,
                        stale_expected_head=is_stale_expected,
                    )

            try:
                raw_result, passes, coalesced = (_evaluate_fresh_once(), 1, False) if effective_dry_run else self._coordinator.run_with_trigger(
                    coord_key, _evaluate_fresh_once, trigger=trigger_state
                )
            except (
                InstallationRevokedError,
                InstallationPermissionError,
                MutationsHaltedError,
            ) as exc:
                return PrReconcileResult(
                    repo=slug,
                    pr_number=pr_number,
                    head_sha=locked_head,
                    source=source,
                    profile=self._client.profile.name,
                    status="halted",
                    stale_expected_head=stale_expected,
                    owner_action=exc.diagnostic,
                )

            if isinstance(raw_result, _HeadMoved):
                locked_head = raw_result.head_sha
                locked_repo_id = raw_result.repo_id
                last_drift_reason = raw_result.reason
                stale_expected = bool(
                    expected_head_sha and locked_head and expected_head_sha.lower() != locked_head
                )
                continue

            caller_stale_expected = bool(
                expected_head_sha
                and raw_result.head_sha
                and expected_head_sha.lower() != raw_result.head_sha.lower()
            )
            return PrReconcileResult(
                repo=raw_result.repo,
                pr_number=raw_result.pr_number,
                head_sha=raw_result.head_sha,
                source=source,
                profile=raw_result.profile,
                status=raw_result.status,
                verdict=raw_result.verdict,
                publish_result=raw_result.publish_result,
                stale_expected_head=caller_stale_expected,
                evaluation_passes=passes,
                coalesced=coalesced,
                owner_action=raw_result.owner_action,
                error=raw_result.error,
            )

        publish_context = None if effective_dry_run else self._effective_publish_context(slug, self.publish_context_for_repo(slug), last_policy[0])
        drift_desc = (
            f"Withheld gate status for {locked_head[:7]}: PR metadata drifted during evaluation"
            if last_drift_reason == "pr_metadata_drifted"
            else f"Withheld gate status for {locked_head[:7]}: PR head moved during evaluation"
        )[:140]
        withheld_drift = GateVerdict(
            repo=slug,
            pr_number=pr_number,
            head_sha=locked_head,
            state="pending",
            context=publish_context or GATE_STATUS_CONTEXT,
            description=drift_desc,
            reasons=(last_drift_reason,),
        )
        pub_drift: StatusPublishResult | None = None
        if (
            publish_context is not None
            and not self._client.token_provider.is_halted_for(repo=slug)
            and locked_head
        ):
            try:
                with self._head_coordination_lock(slug, locked_head):
                    pub_drift = self._client.publish_commit_status_idempotent(
                        slug,
                        locked_head,
                        state=withheld_drift.state,
                        description=withheld_drift.description,
                        context=withheld_drift.context,
                        target_url=withheld_drift.target_url,
                    )
            except _FATAL_AUTH_ERRORS as exc:
                return PrReconcileResult(
                    repo=slug,
                    pr_number=pr_number,
                    head_sha=locked_head,
                    source=source,
                    profile=self._client.profile.name,
                    status="halted",
                    stale_expected_head=stale_expected,
                    owner_action=exc.diagnostic,
                )
            except (GitHubAPIError, GitHubAppAuthError):
                pub_drift = None

        if not effective_dry_run:
            self._emit_gate_evaluation(None, verdict=withheld_drift, repo_mode=repo_mode, publish_context=publish_context, source=source, delivery_id=trigger_state[1], repository_id=locked_repo_id, repo=slug, pr_number=pr_number, head_sha=locked_head, policy=last_policy[0])

        return PrReconcileResult(
            repo=slug,
            pr_number=pr_number,
            head_sha=locked_head,
            source=source,
            profile=self._client.profile.name,
            status="head_moving",
            verdict=withheld_drift,
            publish_result=pub_drift,
            stale_expected_head=stale_expected,
            error=last_drift_reason,
        )

    def _remember_open_pr(self, slug: str, pr_number: int) -> None:
        with self._checkpoint_lock:
            updated = sorted(
                set(self._checkpoint.open_prs_by_repo.get(slug, ())) | {pr_number}
            )
            self._checkpoint.open_prs_by_repo[slug] = updated

    def _forget_open_pr(self, slug: str, pr_number: int) -> None:
        pr_key = f"{slug}#{pr_number}"
        with self._checkpoint_lock:
            updated = sorted(
                set(self._checkpoint.open_prs_by_repo.get(slug, ())) - {pr_number}
            )
            self._checkpoint.open_prs_by_repo[slug] = updated
            self._checkpoint.pr_heads.pop(pr_key, None)
            self._checkpoint.last_verdicts.pop(pr_key, None)
            self._pr_poll_freshness.pop(pr_key, None)

    def recommended_poll_interval_seconds(self, base_interval_seconds: int = 120) -> int:
        """Compute an adaptive poll interval bounded to stay inside installation rate limits."""

        base = max(10, int(base_interval_seconds))
        with self._checkpoint_lock:
            open_pr_count = sum(
                len(prs) for prs in self._checkpoint.open_prs_by_repo.values()
            )
        repo_count = max(1, len(self._client.allowlist.repositories))
        sweep_cost = max(1, repo_count + open_pr_count * ESTIMATED_REQUESTS_PER_PR)

        rls = [rl for r in self._client.allowlist.repositories if not self._client.token_provider.is_halted_for(repo=r) and (rl := self._client.last_rate_limit_for(r)) is not None]
        rate_limit = max(rls, key=lambda rl: rl.remaining if rl.remaining is not None else -1) if rls else self._client.last_rate_limit
        hourly_limit = (
            rate_limit.limit
            if rate_limit is not None and rate_limit.limit is not None and rate_limit.limit > 0
            else DEFAULT_INSTALLATION_HOURLY_LIMIT
        )
        hourly_budget = max(1.0, hourly_limit * POLL_QUOTA_BUDGET_RATIO)
        steady_interval = int(math.ceil((3600.0 * sweep_cost) / hourly_budget))

        headroom_interval = base
        if rate_limit is not None and rate_limit.remaining is not None:
            now_ts = self._clock()
            seconds_to_reset = (
                max(60.0, rate_limit.reset_at - now_ts)
                if rate_limit.reset_at is not None
                else 3600.0
            )
            reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
            usable_remaining = rate_limit.remaining - reserve
            if usable_remaining <= 0:
                headroom_interval = int(math.ceil(seconds_to_reset))
            else:
                headroom_interval = int(
                    math.ceil((seconds_to_reset * sweep_cost) / usable_remaining)
                )

        adaptive = max(steady_interval, headroom_interval)
        return max(base, min(MAX_ADAPTIVE_POLL_INTERVAL_SECONDS, adaptive))

    def _compute_sweep_pr_budget(self, repo: str | None = None) -> int | None:
        """Return max PRs allowed to reconcile in this sweep based on live rate-limit headroom."""

        rate_limit = self._client.last_rate_limit_for(repo)
        if rate_limit is None or rate_limit.remaining is None:
            return None
        hourly_limit = (
            rate_limit.limit
            if rate_limit.limit is not None and rate_limit.limit > 0
            else DEFAULT_INSTALLATION_HOURLY_LIMIT
        )
        reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
        usable = max(0, rate_limit.remaining - reserve)
        return usable // ESTIMATED_REQUESTS_PER_PR

    def _has_housekeeping_lookup_headroom(
        self, uncached_lookups: int, *, initial_remaining: int | None
    ) -> bool:
        """Reserve webhook + current-PR reconciliation quota before optional housekeeping lookups."""

        rate_limit = self._client.last_rate_limit
        if rate_limit is None or rate_limit.remaining is None:
            return True
        hourly_limit = (
            rate_limit.limit
            if rate_limit.limit is not None and rate_limit.limit > 0
            else DEFAULT_INSTALLATION_HOURLY_LIMIT
        )
        reserve = min(500, max(1, int(hourly_limit * POLL_WEBHOOK_RESERVE_RATIO)))
        effective_remaining = rate_limit.remaining
        if initial_remaining is not None:
            effective_remaining = min(effective_remaining, initial_remaining - uncached_lookups)
        with self._checkpoint_lock:
            allowlisted = self._client.allowlist.repositories
            inventoried_repos = sum(
                1 for r in allowlisted if r in self._checkpoint.open_prs_by_repo
            )
            inventoried_pr_count = sum(
                len(self._checkpoint.open_prs_by_repo[r])
                for r in allowlisted
                if r in self._checkpoint.open_prs_by_repo
            )
            uninventoried_repos = len(allowlisted) - inventoried_repos
        repo_count = max(1, len(allowlisted))
        est_prs_per_uninventoried = (
            max(1, math.ceil(inventoried_pr_count / inventoried_repos))
            if inventoried_repos > 0
            else 1
        )
        estimated_pr_count = max(
            1,
            inventoried_pr_count + uninventoried_repos * est_prs_per_uninventoried,
        )
        reconciliation_reserve = max(
            ESTIMATED_REQUESTS_PER_PR,
            repo_count + estimated_pr_count * ESTIMATED_REQUESTS_PER_PR,
        )
        return (effective_remaining - reserve) > reconciliation_reserve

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

        if not force and len(target_repos) > 1:
            with self._checkpoint_lock:
                offset = self._repo_poll_cursor % len(target_repos)
                self._repo_poll_cursor = (offset + 1) % len(target_repos)
            target_repos = target_repos[offset:] + target_repos[:offset]

        repo_results: list[RepoPollResult] = []
        observed_at = _utc_iso(self._clock())
        sweep_pr_budget_by_scope: dict[int | str, int | None] = {}
        reconciled_by_scope: dict[int | str, int] = {}

        for slug in target_repos:
            if self._client.token_provider.is_halted_for(repo=slug):
                repo_results.append(
                    RepoPollResult(
                        repo=slug,
                        status="halted",
                        not_modified=False,
                        etag=None,
                        open_pr_count=0,
                        owner_action=self._client.token_provider.owner_action_for(repo=slug),
                    )
                )
                if self._client.token_provider.is_halted: break  # noqa: E701
                continue

            try:
                pulls, not_modified, etag = self._fetch_authoritative_open_pulls(
                    slug,
                    force=force,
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
                if self._client.token_provider.is_halted: break  # noqa: E701
                continue
            except RepositoryNotAllowedError:
                raise
            except (GitHubAPIError, GitHubAppAuthError) as exc:
                # Isolate transient repo-level API, rate-limit, or 5xx/network token-exchange
                # failures so remaining repositories still converge.
                repo_results.append(
                    RepoPollResult(
                        repo=slug,
                        status="error",
                        not_modified=False,
                        etag=None,
                        open_pr_count=0,
                        error=_transient_error_label(exc),
                    )
                )
                continue

            with self._checkpoint_lock:
                self._checkpoint.last_poll_at[slug] = _utc_iso(self._clock())
            target_prs: list[tuple[int, str, str, int | None]] = []
            for pr in pulls:
                pr_num = pr.get("number")
                if type(pr_num) is not int or pr_num <= 0:
                    continue
                pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
                pr_updated_at = str(pr.get("updated_at") or "")
                base_repo = (pr.get("base") or {}).get("repo") or {}
                raw_repo_id = base_repo.get("id")
                pr_repo_id = raw_repo_id if type(raw_repo_id) is int and raw_repo_id > 0 else None
                target_prs.append((pr_num, pr_head, pr_updated_at, pr_repo_id))

            now_sweep_ts = self._clock()
            if not force and len(target_prs) > 1:
                with self._checkpoint_lock:
                    freshness_snapshot = {
                        pr_num: self._pr_poll_freshness.get(f"{slug}#{pr_num}")
                        for pr_num, _h, _u, _r in target_prs
                    }

                def _poll_priority(
                    entry: tuple[int, str, str, int | None],
                    freshness_map: Mapping[int, tuple[str, str, str, float] | None] = freshness_snapshot,
                ) -> tuple[int, float, int]:
                    p_num, _p_head, _p_upd, _p_rid = entry
                    fresh = freshness_map.get(p_num)
                    if fresh is None:
                        return (0, 0.0, p_num)
                    _prev_head, _prev_upd, _prev_state, last_ts = fresh
                    # Every previously attempted due PR (changed, pending, error, or overdue
                    # success) competes strictly oldest-first so frequently updated PRs can
                    # never starve overdue reconciliations under tight budgets.
                    return (1, last_ts, p_num)

                target_prs.sort(key=_poll_priority)

            scope = self._client.token_provider.mapped_installation_id(slug) or slug
            if not force and scope not in sweep_pr_budget_by_scope: sweep_pr_budget_by_scope[scope] = self._compute_sweep_pr_budget(slug)  # noqa: E701
            pr_results: list[PrReconcileResult] = []
            halted_diag: OwnerActionDiagnostic | None = None

            for pr_num, pr_head, pr_updated_at, pr_repo_id in target_prs:
                if not force:
                    with self._checkpoint_lock:
                        fresh = self._pr_poll_freshness.get(f"{slug}#{pr_num}")
                    if fresh is not None and self._settled_pr_refresh_ttl_seconds > 0:
                        prev_head, prev_upd, prev_state, last_ts = fresh
                        unchanged = bool(
                            pr_head and prev_head == pr_head and prev_upd == pr_updated_at
                        )
                        age = now_sweep_ts - last_ts
                        expected_fresh_state = f"{self.publish_context_for_repo(slug) or 'shadow'}:success"
                        if (
                            unchanged
                            and prev_state == expected_fresh_state
                            and 0.0 <= age < self._settled_pr_refresh_ttl_seconds
                        ):
                            pr_results.append(
                                PrReconcileResult(
                                    repo=slug,
                                    pr_number=pr_num,
                                    head_sha=pr_head,
                                    source="poll",
                                    profile=self._client.profile.name,
                                    status="skipped_fresh",
                                )
                            )
                            continue

                    live_budget = self._compute_sweep_pr_budget(slug)
                    budget_exhausted = (
                        (sb := sweep_pr_budget_by_scope.get(scope)) is not None and reconciled_by_scope.get(scope, 0) >= sb
                    ) or (live_budget is not None and live_budget <= 0)
                    if budget_exhausted:
                        pr_results.append(
                            PrReconcileResult(
                                repo=slug,
                                pr_number=pr_num,
                                head_sha=pr_head,
                                source="poll",
                                profile=self._client.profile.name,
                                status="deferred_rate_limit",
                            )
                        )
                        continue

                reconciled_by_scope[scope] = reconciled_by_scope.get(scope, 0) + 1
                task = ReconciliationTask.create(
                    repo=slug,
                    repo_id=pr_repo_id,
                    installation_id=(m if (m := self._client.token_provider.mapped_installation_id(slug)) != self._client.token_provider.config.installation_id else None),
                    pr_number=pr_num,
                    head_sha=pr_head or None,
                    source="poll",
                    now=self._clock(),
                )
                try:
                    receipt = self._dispatcher.dispatch(task)
                    if receipt.mode == "inline" and isinstance(receipt.result, list):
                        inline_items = [
                            item
                            for item in receipt.result
                            if isinstance(item, PrReconcileResult)
                        ]
                        if inline_items:
                            pr_res = inline_items[0]
                        else:
                            pr_res = PrReconcileResult(
                                repo=slug,
                                pr_number=pr_num,
                                head_sha=pr_head,
                                source="poll",
                                profile=self._client.profile.name,
                                status="error",
                                error="empty_inline_result",
                            )
                    elif receipt.mode == "inline" and isinstance(receipt.result, PrReconcileResult):
                        pr_res = receipt.result
                    elif not receipt.accepted:
                        pr_res = PrReconcileResult(
                            repo=slug,
                            pr_number=pr_num,
                            head_sha=pr_head,
                            source="poll",
                            profile=self._client.profile.name,
                            status="error",
                            error="dispatch_rejected",
                        )
                    else:
                        with self._checkpoint_lock:
                            self._record_pr_freshness_locked(
                                slug, pr_num, pr_head, pr_updated_at, "dispatched"
                            )
                        pr_res = PrReconcileResult(
                            repo=slug,
                            pr_number=pr_num,
                            head_sha=pr_head,
                            source="poll",
                            profile=self._client.profile.name,
                            status="dispatched",
                        )
                except (
                    InstallationRevokedError,
                    InstallationPermissionError,
                    MutationsHaltedError,
                ) as exc:
                    with self._checkpoint_lock:
                        cached_head = self._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                    pr_res = PrReconcileResult(
                        repo=slug,
                        pr_number=pr_num,
                        head_sha=cached_head,
                        source="poll",
                        profile=self._client.profile.name,
                        status="halted",
                        owner_action=exc.diagnostic,
                    )
                except RepositoryNotAllowedError:
                    raise
                except TaskDispatchError:
                    with self._checkpoint_lock:
                        cached_head = self._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                    pr_res = PrReconcileResult(
                        repo=slug,
                        pr_number=pr_num,
                        head_sha=cached_head,
                        source="poll",
                        profile=self._client.profile.name,
                        status="error",
                        error="dispatch_failed",
                    )
                except (GitHubAPIError, GitHubAppAuthError) as exc:
                    # Isolate single-PR transient API, rate-limit, or 5xx/network token-exchange
                    # errors so remaining PRs and repositories still converge.
                    with self._checkpoint_lock:
                        cached_head = self._checkpoint.pr_heads.get(f"{slug}#{pr_num}", pr_head)
                    pr_res = PrReconcileResult(
                        repo=slug,
                        pr_number=pr_num,
                        head_sha=cached_head,
                        source="poll",
                        profile=self._client.profile.name,
                        status="error",
                        error=_transient_error_label(exc),
                    )
                pr_results.append(pr_res)
                if pr_res.status in {"error", "head_moving"}:
                    with self._checkpoint_lock:
                        self._record_pr_freshness_locked(
                            slug,
                            pr_num,
                            pr_res.head_sha or pr_head,
                            pr_updated_at,
                            "error",
                        )
                if pr_res.status == "halted":
                    halted_diag = pr_res.owner_action
                    break

            with self._checkpoint_lock:
                active_open_count = len(self._checkpoint.open_prs_by_repo.get(slug, ()))
            if halted_diag is not None:
                repo_status = "halted"
            elif not_modified and not any(
                item.status in {"published", "dispatched", "error", "head_moving"}
                for item in pr_results
            ):
                repo_status = "not_modified"
            else:
                repo_status = "reconciled"
            repo_results.append(
                RepoPollResult(
                    repo=slug,
                    status=repo_status,
                    not_modified=not_modified,
                    etag=etag,
                    open_pr_count=active_open_count,
                    pr_results=tuple(pr_results),
                    owner_action=halted_diag,
                )
            )
            if halted_diag is not None and self._client.token_provider.is_halted:
                break

        with self._checkpoint_lock:
            self._checkpoint.etags = self._client.export_etags()
            self._checkpoint.save()

        self.emit_worker_heartbeats()

        halted = self._client.token_provider.is_halted
        return PollSweepReport(
            schema="code_mower.githubAppPollSweep.v1",
            profile=self._client.profile.name,
            observed_at=observed_at,
            halted=halted,
            repositories=tuple(repo_results),
            owner_action=self._client.token_provider.owner_action,
        )
