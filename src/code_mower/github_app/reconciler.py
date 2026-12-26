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
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from typing import Any

from .. import audit_publication, p2_cap, p2_graduation, pr_budget, vendor_families
from .. import auto_approve as cm_auto_approve, pr_ops
from ..participants import ALIASES as PARTICIPANT_ALIASES
from ..provider_registry import REFERENCE_PROVIDERS
from . import policy_parity
from . import audit_dispatch, owner_and_fix_ops, pr_ops_parity, steward
from .auth import (
    GitHubAppAuthError,
    GitHubAppRateLimitError,
    InstallationPermissionError,
    InstallationRevokedError,
    MutationsHaltedError,
    OwnerActionDiagnostic,
    RepositoryNotAllowedError,
    normalize_repo_slug,
)
from .client import GitHubAPIError, GitHubAppClient, RateLimitExceededError, StatusPublishResult
from .client import GitHubAppPrOpsClient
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
from .profiles import (
    ALLOWED_GATE_STATUS_CONTEXTS,
    GATE_STATUS_CONTEXT,
    REPO_PUBLISH_MODES,
    PermissionProfileError,
    validate_shadow_status_context,
)
from .state_store import GateStateStore, GateStateStoreCorruptError, GateStateStoreError
from .webhook import (
    INSTALLATION_LIFECYCLE_EVENTS,
    POLICY_INVALIDATION_EVENTS,
    SUPPORTED_RECONCILE_EVENTS,
    WebhookEvent,
    parse_webhook_event,
)

DEFAULT_MAX_CHECKPOINT_PR_ENTRIES = 10_000
MAX_HEAD_RACE_RETRIES = 3
ESTIMATED_REQUESTS_PER_PR = 8
DEFAULT_INSTALLATION_HOURLY_LIMIT = 5000
POLL_QUOTA_BUDGET_RATIO = 0.70
POLL_WEBHOOK_RESERVE_RATIO = 0.15
DEFAULT_SETTLED_PR_REFRESH_TTL_SECONDS = 300.0
DEFAULT_POLICY_AUTO_READ_TTL_SECONDS = 300.0
MAX_ADAPTIVE_POLL_INTERVAL_SECONDS = 1800
AUDIT_STATUS_PREFIX = "code-mower/audit/"
DEFAULT_TRUSTED_AUDIT_AUTHORS: frozenset[str] = frozenset(
    {
        "github-actions[bot]",
        "codex-audit-bot",
        "codex-audit-bot[bot]",
        "claude-audit-bot",
        "claude-audit-bot[bot]",
    }
)
# Empty by default so PR-branch workflows (running as github-actions / github-actions[bot])
# can NEVER forge code-mower/audit/<lane> commit statuses or check-runs. By default ONLY
# attested CODE_MOWER_AUDIT_PUBLICATION comments (when actions: read is opted in) or
# dedicated non-github-actions reviewer Apps configured explicitly are accepted.
DEFAULT_TRUSTED_AUDIT_APP_SLUGS: tuple[str, ...] = ()
DEFAULT_TRUSTED_AUDIT_CREATORS: tuple[str, ...] = ()
FORBIDDEN_TRUSTED_AUDIT_APP_SLUGS: frozenset[str] = frozenset(
    {"github-actions", "github-actions[bot]"}
)
FORBIDDEN_TRUSTED_AUDIT_CREATORS: frozenset[str] = frozenset(
    {"github-actions", "github-actions[bot]"}
)
DEFAULT_PROTECTED_PATH_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    ".github/CODEOWNERS",
    "CODEOWNERS",
    ".code-mower/",
)
_AUTO_MERGE_GATE_PROTECTED_PATHS: tuple[str, ...] = ("gate/", "src/code_mower/", "tools/")
_SAFE_BUILDER_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
DEFAULT_GATE_OVERRIDE_LABEL = "gate:override"
_OWNER_HOLD_LABELS: frozenset[str] = frozenset({"needs-owner", "owner-sitting"})
_GATE_STATUS_CHECK_RE = re.compile(r"^(?:[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s*/\s*)?publish code mower gate status$")
_PR_OPS_CHECK_RE = re.compile(r"^(?:[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s*/\s*)?reconcile code mower pr ops$")
_LOCAL_AUDIT_REQUEST_CHECK_RE = re.compile(
    r"^(?:(?:code-mower-)?local-audit-request(?:\s*/\s*request)?|code mower local audit request(?:\s*/\s*request)?|request)$"
)
_THIN_GATE_WORKFLOW_RE = re.compile(r"^\.github/workflows/code-mower\.ya?ml$")
_PR_OPS_WORKFLOW_RE = re.compile(r"^\.github/workflows/code-mower-pr-ops\.ya?ml$")
_LOCAL_AUDIT_REQUEST_WORKFLOW_RE = re.compile(r"^\.github/workflows/local-audit-request\.ya?ml$")
_INTERNAL_HOUSEKEEPING_CHECK_RE = re.compile(
    r"^(?:(?:codex|claude|devin|cursor|gitar|gemini|antigravity(?:-cli)?|grok|hermes|muse|aider|coderabbit)-(?:clear-stale|audit-labeler)"
    r"|clear-stale(?:-on-push)?|audit-label(?:-cleanup|er)?|gate-health|code-mower-gate-health(?:\s*/\s*health)?"
    r"|antigravity-shadow(?:-audit)?|prepare shadow audit|shadow audit \(antigravity\)"
    # code-mower-agent-pr-labeler.yml names its job "label", local-audit-request.yml names its job "request", and thin gate callers name their resolver "resolve"; unverified passing checks fail closed while verified non-housekeeping workflows pass.
    r"|(?:code-mower-)?agent-pr-labeler(?:\s*/\s*label)?|code mower agent pr labeler(?:\s*/\s*label)?|label|resolve"
    r"|(?:code-mower-)?local-audit-request(?:\s*/\s*request)?|code mower local audit request(?:\s*/\s*request)?|request"
    r"|(?:[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s*/\s*)?publish code mower gate status"
    r"|(?:[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s*/\s*)?reconcile code mower pr ops)$"
)
_INTERNAL_HOUSEKEEPING_WORKFLOW_RE = re.compile(
    r"^\.github/workflows/(?:(?:[a-z0-9-]+-)?(?:clear-stale|audit-labeler|audit-label-cleanup)|code-mower(?:-(?:gate(?:-health)?|agent-pr-labeler|pr-ops))?|agent-pr-labeler|antigravity-shadow-audit|local-audit-request)\.ya?ml$"
)
_PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE = re.compile(r"^\.github/workflows/(?:code-mower-)?agent-pr-labeler\.ya?ml$")
_ACTIONS_RUN_URL_RE = re.compile(
    r"^https://github\.com/([^/\s]+/[^/\s]+)/actions/runs/([1-9][0-9]*)(?:/|$)",
    re.IGNORECASE,
)


def _extract_actions_run_id(run: Mapping[str, Any], slug: str) -> int | None:
    raw_url = str(run.get("details_url") or run.get("html_url") or "").strip()
    match = _ACTIONS_RUN_URL_RE.match(raw_url)
    if not match or match.group(1).lower() != slug.lower():
        return None
    return int(match.group(2))


def _is_internal_code_mower_check(
    name: str, *, app_slug: str | None = None, is_check_run: bool = True,
    verified_workflow_path: str | None = None,
) -> bool:
    cleaned = str(name or "").strip()
    lowered = cleaned.lower()
    if lowered in ALLOWED_GATE_STATUS_CONTEXTS or lowered.startswith(AUDIT_STATUS_PREFIX):
        return True
    if not is_check_run:
        return False
    if audit_publication.RECEIPT.fullmatch(cleaned) is not None:
        return True
    if str(app_slug or "").strip().lower() != "github-actions":
        return False
    if _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(lowered) is None or verified_workflow_path is None:
        return False
    wf_lower = verified_workflow_path.strip().lower()
    if lowered == "resolve" or _GATE_STATUS_CHECK_RE.fullmatch(lowered) is not None:
        return wf_lower in {".github/workflows/code-mower.yml", ".github/workflows/code-mower.yaml", ".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower-gate.yaml"}
    if _LOCAL_AUDIT_REQUEST_WORKFLOW_RE.fullmatch(wf_lower) is not None or _LOCAL_AUDIT_REQUEST_CHECK_RE.fullmatch(lowered) is not None:
        return (
            _LOCAL_AUDIT_REQUEST_WORKFLOW_RE.fullmatch(wf_lower) is not None
            and _LOCAL_AUDIT_REQUEST_CHECK_RE.fullmatch(lowered) is not None
        )
    if _PR_OPS_WORKFLOW_RE.fullmatch(wf_lower) is not None:
        return _PR_OPS_CHECK_RE.fullmatch(lowered) is not None
    if _THIN_GATE_WORKFLOW_RE.fullmatch(wf_lower) is not None or _PR_OPS_CHECK_RE.fullmatch(lowered) is not None:
        return False
    return _INTERNAL_HOUSEKEEPING_WORKFLOW_RE.fullmatch(wf_lower) is not None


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


RECOGNIZED_BUILDER_LANES: frozenset[str] = frozenset(
    {
        "human",
        "claude",
        "codex",
        "devin",
        "cursor",
        "antigravity",
        "gemini",
        "grok",
        "hermes",
        "muse",
        "aider",
    }
)


def _build_canonical_lane_aliases() -> dict[str, str]:
    """Derive canonical provider/lane aliases from vendor_families + provider_registry + participants."""

    aliases = vendor_families.reconciler_lane_aliases(REFERENCE_PROVIDERS)
    for alias_key, target in PARTICIPANT_ALIASES.items():
        norm_key = vendor_families.normalize_vendor_token(alias_key)
        norm_target = vendor_families.normalize_vendor_token(target)
        canonical = aliases.get(norm_target, norm_target)
        if norm_key and norm_key != canonical:
            aliases.setdefault(norm_key, canonical)
    return aliases


_AUDIT_LANE_ALIASES: Mapping[str, str] = _build_canonical_lane_aliases()
_CANONICAL_LANE_SUFFIXES: tuple[str, ...] = ("-cli", "-audit", "-review", "-build", "-code")
_AUDIT_RUN_MARKER_RE = re.compile(
    r"<!--\s*CODE_MOWER_AUDIT_RUN:\s*run_id=([1-9][0-9]*)\s+"
    r"comment_id=([1-9][0-9]*)\s+body_sha256=([0-9a-f]{64})\s*-->"
)
_PUBLICATION_WORKFLOW_LINE_RE = re.compile(
    r"Publication workflow:\s*`"
    + re.escape(audit_publication.WORKFLOW)
    + r"`\s*at\s*`([0-9a-f]{40})`"
)
_MAX_PUBLICATION_RUNS_PER_PR = 5
_MAX_WORKFLOW_META_CACHE_ENTRIES = 4096
_WORKFLOW_META_404_TTL_SECONDS = 60.0
GITHUB_PULL_FILES_API_CAP = 3000
NON_TERMINAL_CHECK_STATUSES = frozenset({"queued", "requested", "waiting", "pending", "in_progress"})
PASSING_CHECK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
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


_UNSET_LINE_COUNT: Any = object()


@dataclass(frozen=True)
class ChangedFileMetadata:
    """Strictly metadata-only PR changed-file entry (zero patch or file contents)."""

    filename: str
    status: str = "modified"
    additions: int = _UNSET_LINE_COUNT
    deletions: int = _UNSET_LINE_COUNT
    previous_filename: str | None = None
    has_line_counts: bool | None = None

    def __post_init__(self) -> None:
        add_omitted = self.additions is _UNSET_LINE_COUNT
        del_omitted = self.deletions is _UNSET_LINE_COUNT
        if add_omitted:
            object.__setattr__(self, "additions", 0)
        if del_omitted:
            object.__setattr__(self, "deletions", 0)
        if self.has_line_counts is None:
            object.__setattr__(self, "has_line_counts", not (add_omitted or del_omitted))


def _normalize_changed_file_entry(
    entry: ChangedFileMetadata | Mapping[str, Any] | tuple[Any, ...] | str,
) -> ChangedFileMetadata | None:
    if isinstance(entry, ChangedFileMetadata):
        cleaned = entry.filename.strip()
        return entry if cleaned else None
    if isinstance(entry, str):
        cleaned = entry.strip()
        return ChangedFileMetadata(filename=cleaned, has_line_counts=False) if cleaned else None
    if isinstance(entry, Mapping):
        filename = str(entry.get("filename") or "").strip()
        if not filename:
            return None
        additions = entry.get("additions")
        deletions = entry.get("deletions")
        has_counts = type(additions) is int and additions >= 0 and type(deletions) is int and deletions >= 0
        raw_prev = entry.get("previous_filename")
        previous_filename = (
            raw_prev.strip() if isinstance(raw_prev, str) and raw_prev.strip() else None
        )
        return ChangedFileMetadata(
            filename=filename,
            status=str(entry.get("status") or "modified").strip().lower(),
            additions=additions if type(additions) is int and additions >= 0 else 0,
            deletions=deletions if type(deletions) is int and deletions >= 0 else 0,
            previous_filename=previous_filename,
            has_line_counts=has_counts,
        )
    if isinstance(entry, tuple) and len(entry) >= 1:
        filename = str(entry[0] or "").strip()
        if not filename:
            return None
        status = str(entry[1] or "modified").strip().lower() if len(entry) > 1 else "modified"
        raw_add = entry[2] if len(entry) > 2 else None
        raw_del = entry[3] if len(entry) > 3 else None
        has_counts = len(entry) >= 4 and type(raw_add) is int and raw_add >= 0 and type(raw_del) is int and raw_del >= 0
        raw_prev = entry[4] if len(entry) > 4 else None
        previous_filename = (
            raw_prev.strip() if isinstance(raw_prev, str) and raw_prev.strip() else None
        )
        return ChangedFileMetadata(
            filename=filename,
            status=status,
            additions=raw_add if type(raw_add) is int and raw_add >= 0 else 0,
            deletions=raw_del if type(raw_del) is int and raw_del >= 0 else 0,
            previous_filename=previous_filename,
            has_line_counts=has_counts,
        )
    return None


def _matches_protected_path(filename: str, prefixes: Sequence[str]) -> bool:
    normalized = filename.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/").lower()
    if not normalized:
        return False
    for raw_prefix in prefixes:
        prefix = str(raw_prefix or "").replace("\\", "/")
        while prefix.startswith("./"):
            prefix = prefix[2:]
        prefix = prefix.lstrip("/").lower()
        if not prefix:
            continue
        if prefix.endswith("/"):
            if normalized == prefix[:-1] or normalized.startswith(prefix):
                return True
        elif normalized == prefix or normalized.startswith(prefix + "/"):
            return True
    return False


def _is_test_file_path(filename: str) -> bool:
    normalized = filename.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/").lower()
    if not normalized:
        return False
    if (
        normalized.startswith("tests/")
        or "/tests/" in normalized
        or normalized.startswith("test/")
        or "/test/" in normalized
    ):
        return True
    base = normalized.rsplit("/", 1)[-1]
    return (
        base.startswith("test_")
        or "_test." in base
        or ".test." in base
        or ".spec." in base
        or "_spec." in base
    )


def _triggers_test_integrity_guard(entry: ChangedFileMetadata) -> bool:
    current_is_test = _is_test_file_path(entry.filename)
    prev_is_test = bool(
        entry.previous_filename and _is_test_file_path(entry.previous_filename)
    )
    if prev_is_test and not current_is_test:
        # Renaming a test file out of test paths disables test coverage without owner approval.
        return True
    if not current_is_test and not prev_is_test:
        return False
    return entry.status == "removed" or (entry.deletions > 0 and entry.additions == 0)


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
    default_branch: str = ""
    changed_files: tuple[ChangedFileMetadata | Mapping[str, Any] | tuple[Any, ...] | str, ...] | None = None
    changed_files_incomplete: bool = False
    check_runs: tuple[Mapping[str, Any], ...] = ()
    commit_statuses: tuple[Mapping[str, Any], ...] = ()
    comments: tuple[Mapping[str, Any], ...] = ()
    publication_runs: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)
    actions_read_enabled: bool = False
    owner_approved: bool = False
    invalid_gate_override_reason: str | None = None
    gate_override_label: str = DEFAULT_GATE_OVERRIDE_LABEL
    verified_check_workflows: Mapping[tuple[int, int], str] = field(default_factory=dict)
    verified_housekeeping_passing_workflows: Mapping[int, int | None] = field(default_factory=dict)
    verified_non_housekeeping_workflows: Mapping[int, int | None] = field(default_factory=dict)
    repo_private: bool | None = None
    repo_owner_type: str = ""
    additions: int | None = None
    deletions: int | None = None
    changed_files_count: int | None = None
    diff_bytes: int | None = None
    repo_policy: policy_parity.RepoPolicy | None = None
    decision_authorities: tuple[str, ...] = ()
    decision_authorities_override: bool = False
    owner_logins: tuple[str, ...] = ()
    owner_changes_requested: bool = False
    base_sha: str = ""
    latest_base_change_at: str = ""
    app_bot_login: str = ""
    p2_round_diffs: Mapping[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = field(default_factory=dict)
    p2_round_ci_passed: Mapping[str, bool] = field(default_factory=dict)
    p2_historical_check_runs: tuple[Mapping[str, Any], ...] = ()
    reviews: tuple[Mapping[str, Any], ...] | None = None
    pr_changed_lines: int | None = None
    pr_changed_files: int | None = None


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
    pr_budget: Mapping[str, Any] | None = None
    pr_budget_summary: str | None = None
    auto_approve_eligible: bool = False
    auto_approve_demoted: bool = False
    auto_approve: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "repo": self.repo,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "context": self.context,
            "state": self.state,
            "description": self.description,
            "target_url": self.target_url,
            "reasons": list(self.reasons),
            "auto_approve_eligible": self.auto_approve_eligible,
            "auto_approve_demoted": self.auto_approve_demoted,
        }
        if self.auto_approve is not None:
            payload["auto_approve"] = dict(self.auto_approve)
        if self.pr_budget is not None:
            payload["pr_budget"] = dict(self.pr_budget)
        if self.pr_budget_summary is not None:
            payload["pr_budget_summary"] = self.pr_budget_summary
        return payload


PR_BUDGET_AGGREGATE_SCHEMA = "code_mower.prBudgetAggregate.v1"


def _as_non_negative_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _has_explicit_file_line_counts(entry: Any) -> bool:
    if isinstance(entry, ChangedFileMetadata):
        return (
            entry.has_line_counts is True
            and _as_non_negative_int(entry.additions) is not None
            and _as_non_negative_int(entry.deletions) is not None
        )
    if isinstance(entry, Mapping):
        return _as_non_negative_int(entry.get("additions")) is not None and _as_non_negative_int(entry.get("deletions")) is not None
    if isinstance(entry, tuple) and len(entry) >= 4:
        return _as_non_negative_int(entry[2]) is not None and _as_non_negative_int(entry[3]) is not None
    return False


def evaluate_snapshot_pr_budget(
    snapshot: PullRequestSnapshot,
    *,
    thresholds: pr_budget.PrBudgetThresholds | None = None,
) -> pr_budget.PrBudgetReport | None:
    """Compute an advisory PR budget report from snapshot metadata (never blocks merge)."""
    diff_bytes = _as_non_negative_int(snapshot.diff_bytes)
    additions = _as_non_negative_int(snapshot.additions)
    deletions = _as_non_negative_int(snapshot.deletions)
    files_count = _as_non_negative_int(snapshot.changed_files_count)
    if additions is not None and deletions is not None and files_count is not None:
        return pr_budget.evaluate_pr_budget(
            added_lines=additions,
            deleted_lines=deletions,
            changed_files=files_count,
            diff_bytes=diff_bytes,
            thresholds=thresholds,
        )
    if snapshot.changed_files is not None and not snapshot.changed_files_incomplete:
        if not all(_has_explicit_file_line_counts(item) for item in snapshot.changed_files):
            return None
        normalized = [
            parsed for item in snapshot.changed_files if (parsed := _normalize_changed_file_entry(item)) is not None
        ]
        if len(normalized) != len(snapshot.changed_files):
            return None
        return pr_budget.evaluate_pr_budget(
            added_lines=sum(entry.additions for entry in normalized),
            deleted_lines=sum(entry.deletions for entry in normalized),
            changed_files=len(normalized),
            diff_bytes=diff_bytes,
            thresholds=thresholds,
        )
    return None


GateEvaluator = Callable[[PullRequestSnapshot], GateVerdict]

_VERDICT_SEVERITY: Mapping[str, int] = {
    "error": 3,
    "failure": 2,
    "pending": 1,
    "success": 0,
}


def aggregate_shared_head_verdict(verdicts: Sequence[GateVerdict]) -> GateVerdict:
    """Deterministically combine verdicts for open PRs sharing one ``head_sha``.

    GitHub commit statuses are keyed by ``(repo, head_sha, context)`` rather
    than PR number. Sorting by ``pr_number`` and selecting the strictest state
    (``error`` > ``failure`` > ``pending`` > ``success``) ensures the published
    status is completely order-independent and never oscillates when multiple
    open PRs point at the same commit.
    """

    if not verdicts:
        raise ValueError("aggregate_shared_head_verdict requires at least one verdict")
    by_pr: dict[int, GateVerdict] = {}
    for verdict in verdicts:
        by_pr[verdict.pr_number] = verdict
    ordered = [by_pr[pr_num] for pr_num in sorted(by_pr)]
    if len(ordered) == 1:
        return ordered[0]

    strictest_rank = max(_VERDICT_SEVERITY.get(v.state, 3) for v in ordered)
    strictest = [v for v in ordered if _VERDICT_SEVERITY.get(v.state, 3) == strictest_rank]
    primary = strictest[0]
    pr_list = ", ".join(f"#{v.pr_number}" for v in ordered)
    description = f"Shared HEAD ({pr_list}): #{primary.pr_number} {primary.description}"[:140]
    reasons = tuple(sorted({r for v in ordered for r in v.reasons} | {"shared_head_aggregated"}))
    budget_entries = [(v.pr_number, v.pr_budget, v.pr_budget_summary) for v in ordered if v.pr_budget is not None]
    unevaluated_prs = [v.pr_number for v in ordered if v.pr_budget is None]
    agg_budget: dict[str, Any] | None = None
    agg_summary: str | None = None
    if budget_entries:
        exceeded = [entry for entry in budget_entries if entry[1].get("within_budget") is False]
        has_unknown = any(entry[1].get("within_budget") is None for entry in budget_entries)
        complete = not unevaluated_prs and not has_unknown
        agg_within: bool | None = False if exceeded else (True if complete else None)
        agg_budget = {
            "schema": PR_BUDGET_AGGREGATE_SCHEMA,
            "advisory": True,
            "within_budget": agg_within,
            "complete": complete,
            "unevaluated_prs": unevaluated_prs,
            "breaches": [f"PR #{pr_num}: {msg}" for pr_num, b, _ in exceeded for msg in (b.get("breaches") or ())],
            "recommendations": list(dict.fromkeys(rec for _, b, _ in exceeded for rec in (b.get("recommendations") or ()))),
            "by_pr": {str(pr_num): dict(b) for pr_num, b, _ in budget_entries},
        }
        summary_lines = [f"PR #{pr_num}: {summary}" for pr_num, _, summary in (exceeded or budget_entries) if summary]
        if unevaluated_prs:
            missing_list = ", ".join(f"PR #{num}" for num in unevaluated_prs)
            summary_lines.append(f"PR budget (advisory): incomplete ({missing_list} unevaluated)")
        agg_summary = "\n".join(summary_lines) if summary_lines else None
    return GateVerdict(
        repo=primary.repo,
        pr_number=ordered[0].pr_number,
        head_sha=primary.head_sha,
        state=primary.state,
        description=description,
        context=primary.context,
        target_url=primary.target_url,
        reasons=reasons,
        pr_budget=agg_budget,
        pr_budget_summary=agg_summary,
        auto_approve_eligible=all(v.auto_approve_eligible for v in ordered),
        auto_approve_demoted=any(v.auto_approve_demoted for v in ordered),
    )


def _normalize_audit_product_lane(raw: str) -> str:
    token = vendor_families.normalize_vendor_token(raw)
    base = token.removesuffix("-audit").removesuffix("-review")
    if base in {"cursor-bugbot", "cursor-cloud-agent"}:
        return base
    for cand in (token, base):
        if cand in vendor_families.PREFLIGHT_PROVIDERS:
            return vendor_families.PREFLIGHT_PROVIDERS[cand][0]
    return _normalize_audit_lane(raw)


def _normalize_audit_lane(raw: str) -> str:
    cleaned = str(raw or "").strip().lower().replace("_", "-")
    if not cleaned:
        return ""
    if cleaned in _AUDIT_LANE_ALIASES:
        return _AUDIT_LANE_ALIASES[cleaned]
    for suffix in _CANONICAL_LANE_SUFFIXES:
        if cleaned.endswith(suffix):
            stem = cleaned[: -len(suffix)]
            resolved = _AUDIT_LANE_ALIASES.get(stem, stem)
            if resolved in RECOGNIZED_BUILDER_LANES or stem in _AUDIT_LANE_ALIASES:
                return resolved
    return cleaned


def _merge_lane_state(existing: str | None, incoming: str) -> str:
    if existing is None:
        return incoming
    # Fail closed on conflicting evidence for the same lane and head SHA.
    if "blocked" in {existing, incoming}:
        return "blocked"
    if "pending" in {existing, incoming}:
        return "pending"
    return "pass"


def _parse_publication_comment_binding(
    comment: Mapping[str, Any],
    *,
    repo_id: int | None,
    pr_number: int,
    head_sha: str | None,
) -> tuple[dict[str, Any], int, int, str] | None:
    """Parse and strictly validate canonical ``CODE_MOWER_AUDIT_PUBLICATION`` comment bindings."""

    body = str(comment.get("body") or "")
    if audit_publication.MARKER not in body:
        return None
    comment_id = comment.get("id")
    if type(comment_id) is not int or comment_id <= 0:
        return None
    if type(repo_id) is not int or repo_id <= 0:
        return None
    try:
        value = audit_publication.metadata(body)
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None
    if (
        value["repository_id"] != repo_id
        or value["pr_number"] != pr_number
        or str(value["head_sha_start"]).lower() != str(value["head_sha_end"]).lower()
        or (head_sha is not None and str(value["head_sha_start"]).lower() != head_sha.lower())
    ):
        return None

    run_matches = list(_AUDIT_RUN_MARKER_RE.finditer(body))
    if len(run_matches) != 1:
        return None
    run_id = int(run_matches[0].group(1))
    marker_comment_id = int(run_matches[0].group(2))
    if marker_comment_id != comment_id:
        return None

    wf_matches = list(_PUBLICATION_WORKFLOW_LINE_RE.finditer(body))
    if len(wf_matches) != 1:
        return None
    workflow_head_sha = wf_matches[0].group(1).lower()

    try:
        body_matches = audit_publication.matches_rendered_body(
            body,
            value,
            {"id": run_id, "head_sha": workflow_head_sha},
            comment_id,
        )
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None
    if not body_matches:
        return None
    return value, run_id, comment_id, workflow_head_sha


def _is_publication_comment_attested(
    snapshot: PullRequestSnapshot,
    *,
    body: str,
    run_id: int,
    comment_id: int,
    target_head_sha: str | None = None,
) -> bool:
    """Verify completed-success publication workflow attestation via real Actions run data.

    Mirrors ``audit_publication.attested()`` (fail-closed): requires real workflow
    run + jobs provenance fetched from ``GET /actions/runs/{run_id}`` and
    ``/actions/runs/{run_id}/jobs`` (enabled via optional ``actions: read``).
    A raw comment whose publication workflow failed, is still running, lacks a
    matching completed-success receipt job, or was collected with
    ``actions_read_enabled=False`` is NEVER accepted as authoritative.
    """

    run = snapshot.publication_runs.get(run_id)
    if not isinstance(run, Mapping) or run.get("id") != run_id:
        return False
    run_repo = run.get("repository") if isinstance(run.get("repository"), Mapping) else {}
    run_repo_name = str(run_repo.get("full_name") or snapshot.repo)
    if run_repo_name.lower() != snapshot.repo.lower():
        return False
    repository: dict[str, Any] = {
        "id": snapshot.repo_id,
        "full_name": run_repo_name,
        "default_branch": snapshot.default_branch,
    }
    raw_run_private = run_repo.get("private")
    run_private = raw_run_private if type(raw_run_private) is bool else None
    if snapshot.repo_private is True or run_private is True:
        repository["private"] = True
    elif (snapshot.repo_private is False and run_private in {None, False}) or (
        snapshot.repo_private is None and run_private is False
    ):
        repository["private"] = False
    return bool(
        audit_publication.attested(
            body=body,
            comment_id=comment_id,
            repo=run_repo_name,
            issue_number=snapshot.pr_number,
            head_sha=(target_head_sha or snapshot.head_sha).lower(),
            run=dict(run),
            repository=repository,
            base_ref=snapshot.base_ref or None,
        )
    )


def _has_unattested_publication_comment_without_actions_read(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
) -> bool:
    """Return True if a canonical publication comment exists for HEAD while actions:read is off."""

    if snapshot.actions_read_enabled or snapshot.publication_runs:
        return False
    trusted_lower = {author.lower() for author in trusted_audit_authors}
    if "github-actions[bot]" not in trusted_lower:
        return False
    target_sha = snapshot.head_sha.lower()
    for comment in snapshot.comments:
        author = str(((comment.get("user") or {}).get("login")) or "").strip().lower()
        if author != "github-actions[bot]":
            continue
        if (
            _parse_publication_comment_binding(
                comment,
                repo_id=snapshot.repo_id,
                pr_number=snapshot.pr_number,
                head_sha=target_sha,
            )
            is not None
        ):
            return True
    return False


def _is_trusted_audit_status(
    status_obj: Mapping[str, Any],
    *,
    pr_author: str,
    trusted_creators_lower: frozenset[str],
    trusted_app_slugs_lower: frozenset[str],
) -> bool:
    """Authenticate a ``code-mower/audit/<lane>`` commit status against trusted creators/apps.

    Fail closed: rejects statuses with missing creator/app metadata, untrusted
    creators or apps, and any status created by the PR author themselves.
    """

    creator_obj = status_obj.get("creator")
    creator_login = (
        str(creator_obj.get("login") or "").strip().lower()
        if isinstance(creator_obj, Mapping)
        else ""
    )
    app_obj = status_obj.get("app")
    app_slug = (
        str(app_obj.get("slug") or "").strip().lower()
        if isinstance(app_obj, Mapping)
        else ""
    )
    if not creator_login and not app_slug:
        return False
    if pr_author and creator_login and creator_login == pr_author:
        return False
    if creator_login and creator_login not in trusted_creators_lower:
        return False
    if app_slug and app_slug not in trusted_app_slugs_lower:
        return False
    return True


def _is_trusted_audit_check_run(
    check_run: Mapping[str, Any],
    *,
    pr_author: str,
    trusted_creators_lower: frozenset[str],
    trusted_app_slugs_lower: frozenset[str],
) -> bool:
    """Authenticate a ``code-mower/audit/<lane>`` check run against trusted app slugs/creators.

    Fail closed: requires a non-empty trusted ``app.slug`` and rejects any
    self-authored or untrusted creator metadata.
    """

    app_obj = check_run.get("app")
    app_slug = (
        str(app_obj.get("slug") or "").strip().lower()
        if isinstance(app_obj, Mapping)
        else ""
    )
    if not app_slug or app_slug not in trusted_app_slugs_lower:
        return False
    creator_obj = check_run.get("creator")
    creator_login = (
        str(creator_obj.get("login") or "").strip().lower()
        if isinstance(creator_obj, Mapping)
        else ""
    )
    if pr_author and creator_login and creator_login == pr_author:
        return False
    if creator_login and creator_login not in trusted_creators_lower:
        return False
    return True


def validate_trusted_audit_identities(
    *,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
) -> tuple[frozenset[str], frozenset[str]]:
    """Normalize and validate trusted reviewer app slugs and creators.

    Explicitly rejects ``github-actions`` and ``github-actions[bot]`` so
    PR-branch workflows can never be configured to forge audit verdicts.
    """

    trusted_app_slugs_lower = frozenset(
        str(slug).strip().lower() for slug in trusted_audit_app_slugs if str(slug).strip()
    )
    trusted_creators_lower = frozenset(
        str(creator).strip().lower()
        for creator in trusted_audit_creators
        if str(creator).strip()
    )
    forbidden_slugs = sorted(trusted_app_slugs_lower & FORBIDDEN_TRUSTED_AUDIT_APP_SLUGS)
    if forbidden_slugs:
        raise ValueError(
            "trusted_audit_app_slugs cannot include forbidden workflow app slug(s): "
            f"{', '.join(forbidden_slugs)}"
        )
    forbidden_creators = sorted(trusted_creators_lower & FORBIDDEN_TRUSTED_AUDIT_CREATORS)
    if forbidden_creators:
        raise ValueError(
            "trusted_audit_creators cannot include forbidden workflow creator(s): "
            f"{', '.join(forbidden_creators)}"
        )
    return trusted_app_slugs_lower, trusted_creators_lower


_DECISIVE_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


def has_exact_head_owner_approval(
    reviews: Sequence[Mapping[str, Any]],
    *,
    head_sha: str,
    owner_logins: Sequence[str] | frozenset[str],
) -> bool:
    """Return True iff a configured owner's latest decisive review approves exact ``head_sha``.

    Fail-closed rules:
    - Empty ``owner_logins`` or empty ``head_sha`` always returns ``False``.
    - Reviews from non-owners are ignored.
    - Non-decisive reviews (``COMMENTED``, ``PENDING``) neither grant nor revoke
      an owner's decisive review state.
    - For each configured owner, only their chronologically latest decisive
      review (``APPROVED``, ``CHANGES_REQUESTED``, or ``DISMISSED``) applies: a
      subsequent ``CHANGES_REQUESTED`` or ``DISMISSED`` revokes earlier approval,
      and any configured owner whose latest decisive review is
      ``CHANGES_REQUESTED`` blocks approval.
    - Approval counts ONLY when ``commit_id`` matches ``head_sha`` exactly.
    """

    target_sha = str(head_sha or "").strip().lower()
    owners_lower = frozenset(
        str(login).strip().lower() for login in owner_logins if str(login).strip()
    )
    if not target_sha or not owners_lower:
        return False

    latest_by_owner: dict[str, tuple[tuple[str, int, int], str, str]] = {}
    for index, review in enumerate(reviews):
        if not isinstance(review, Mapping):
            continue
        user_obj = review.get("user")
        login = (
            str(user_obj.get("login") or "").strip().lower()
            if isinstance(user_obj, Mapping)
            else ""
        )
        if not login or login not in owners_lower:
            continue
        state = str(review.get("state") or "").strip().upper()
        if state not in _DECISIVE_REVIEW_STATES:
            continue
        commit_id = str(review.get("commit_id") or "").strip().lower()
        submitted_at = str(review.get("submitted_at") or "").strip()
        raw_id = review.get("id")
        review_id = raw_id if type(raw_id) is int and raw_id > 0 else 0
        cand_key = (submitted_at, review_id, index)
        prev = latest_by_owner.get(login)
        if prev is None:
            is_newer = True
        else:
            prev_submitted, prev_id, prev_idx = prev[0]
            if submitted_at and prev_submitted:
                is_newer = cand_key >= prev[0]
            elif review_id > 0 and prev_id > 0:
                is_newer = (review_id, index) >= (prev_id, prev_idx)
            else:
                is_newer = index >= prev_idx
        if is_newer:
            latest_by_owner[login] = (cand_key, state, commit_id)

    if any(state == "CHANGES_REQUESTED" for _key, state, _sha in latest_by_owner.values()):
        return False
    return any(
        state == "APPROVED" and commit_id == target_sha
        for _key, state, commit_id in latest_by_owner.values()
    )


def _has_owner_changes_requested(
    reviews: Sequence[Mapping[str, Any]], *, owner_logins: Sequence[str] | frozenset[str]
) -> bool:
    owners_lower = frozenset(str(u).strip().lower() for u in owner_logins if str(u).strip())
    if not owners_lower:
        return False
    latest: dict[str, tuple[tuple[str, int, int], str]] = {}
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, Mapping):
            continue
        user_obj = rev.get("user")
        login = str(user_obj.get("login") or "").strip().lower() if isinstance(user_obj, Mapping) else ""
        state = str(rev.get("state") or "").strip().upper()
        if not login or login not in owners_lower or state not in _DECISIVE_REVIEW_STATES:
            continue
        rid = rev.get("id") if type(rev.get("id")) is int and rev.get("id") > 0 else 0
        key = (str(rev.get("submitted_at") or "").strip(), rid, idx)
        prev = latest.get(login)
        if prev is None or (key >= prev[0] if key[0] and prev[0][0] else (rid, idx) >= (prev[0][1], prev[0][2])):
            latest[login] = (key, state)
    return any(st == "CHANGES_REQUESTED" for _k, st in latest.values())


def _has_recognized_agent_builder_provenance(labels: Sequence[str]) -> bool:
    """Return True iff labels carry only recognized non-human agent builder provenance."""
    raw = [str(lbl).strip() for lbl in labels if str(lbl).strip().lower().startswith("builder:")]
    parsed = {_normalize_audit_lane(lbl.split(":", 1)[1].strip()) for lbl in raw}
    return bool(raw) and all(n in RECOGNIZED_BUILDER_LANES and n != "human" for n in parsed)


def _allow_solo_org(repo_policy: policy_parity.RepoPolicy | None, *, repo_owner_type: str = "") -> bool:
    return (
        repo_policy is not None
        and repo_policy.policy_error is None
        and repo_policy.from_default_branch_config is True
        and repo_policy.policy_profile == "solo"
        and str(repo_owner_type or "").strip().lower() == "organization"
    )


def has_exact_head_owner_gate_override(
    timeline_events: Sequence[Mapping[str, Any]],
    *,
    labels: Sequence[str],
    head_sha: str,
    owner_logins: Sequence[str] | frozenset[str],
    override_label: str = DEFAULT_GATE_OVERRIDE_LABEL,
    pr_author: str | None = None,
    repo: str | None = None,
    allow_solo_org: bool = False,
) -> bool:
    """Return True iff a configured owner applied ``override_label`` strictly for exact ``head_sha``."""
    target_sha = str(head_sha or "").strip().lower()
    target_label = str(override_label or "").strip().lower()
    author_lower = str(pr_author or "").strip().lower()
    raw_owners = frozenset(u for raw in owner_logins if (u := str(raw).strip().lower()) and u != "todo_owner_login")
    repo_owner = str(repo or "").strip().split("/", 1)[0].lower() if "/" in str(repo or "") else ""
    allow_solo_self = (
        len(raw_owners) == 1
        and bool(repo_owner)
        and _has_recognized_agent_builder_provenance(labels)
        and (allow_solo_org is True or next(iter(raw_owners)) == repo_owner)
    )
    owners_lower = raw_owners if allow_solo_self else frozenset(u for u in raw_owners if not author_lower or u != author_lower)
    if not target_sha or not target_label or not owners_lower:
        return False
    if not any(str(lbl).strip().lower() == target_label for lbl in labels):
        return False
    override_actor, override_index, head_move_index, latest_head_matches = "", None, None, False
    for index, event in enumerate(timeline_events):
        if not isinstance(event, Mapping):
            continue
        ev = str(event.get("event") or "").strip().lower()
        if ev == "committed":
            sha = str(event.get("sha") or "").strip().lower()
            if sha:
                head_move_index, latest_head_matches = index, sha == target_sha
        elif ev == "head_ref_force_pushed":
            after = event.get("after_commit")
            after_sha = str(after.get("sha") or after.get("id") or "").strip().lower() if isinstance(after, Mapping) else str(after or "").strip().lower()
            cid = str(event.get("commit_id") or "").strip().lower()
            head_move_index, latest_head_matches = index, (after_sha == target_sha or cid == target_sha)
        elif ev == "head_ref_restored":
            cid = str(event.get("commit_id") or "").strip().lower()
            head_move_index, latest_head_matches = index, (cid == target_sha if cid else latest_head_matches)
        elif ev in {"base_ref_changed", "automatic_base_change_succeeded", "base_ref_force_pushed"}:
            head_move_index = index
        elif ev in {"labeled", "unlabeled"}:
            lbl_obj = event.get("label")
            lbl_name = str(lbl_obj.get("name") or "").strip().lower() if isinstance(lbl_obj, Mapping) else ""
            if lbl_name != target_label:
                continue
            if ev == "unlabeled":
                override_actor, override_index = "", None
            else:
                actor_obj = event.get("actor")
                override_actor = str(actor_obj.get("login") or "").strip().lower() if isinstance(actor_obj, Mapping) else ""
                override_index = index
    return (
        override_index is not None and latest_head_matches and head_move_index is not None
        and override_index > head_move_index and override_actor in owners_lower
    )


def _snapshot_changed_paths(snapshot: PullRequestSnapshot) -> tuple[str, ...] | None:
    if snapshot.changed_files is None or snapshot.changed_files_incomplete or snapshot.changed_files_count not in (None, len(snapshot.changed_files)): return None  # noqa: E701
    paths: list[str] = []
    for raw in snapshot.changed_files:
        if isinstance(raw, str): fn, st, prev = raw, "modified", None  # noqa: E701
        elif isinstance(raw, ChangedFileMetadata): fn, st, prev = raw.filename, raw.status, raw.previous_filename  # noqa: E701
        elif isinstance(raw, Mapping): fn, st, prev = raw.get("filename"), raw.get("status") or "modified", raw.get("previous_filename")  # noqa: E701
        elif isinstance(raw, tuple) and raw: fn, st, prev = raw[0], (raw[1] if len(raw) > 1 and raw[1] is not None else "modified"), (raw[4] if len(raw) > 4 else None)  # noqa: E701
        else: return None  # noqa: E701
        if type(fn) is not str or not fn or fn != fn.strip() or (prev is not None and (type(prev) is not str or not prev or prev != prev.strip())) or (str(st).strip().lower() in {"renamed", "copied"} and prev is None): return None  # noqa: E701
        paths.extend((fn, prev) if prev is not None else (fn,))
    return tuple(paths)


def extract_exact_head_audit_verdicts(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
    attested_comment_ids: set[int] | None = None,
) -> dict[str, str]:
    """Extract lane audit verdicts strictly bound to ``snapshot.head_sha``.

    Accepted exact-HEAD evidence sources:
    1. Canonical ``CODE_MOWER_AUDIT_PUBLICATION`` comments from ``github-actions[bot]``
       (when present in ``trusted_audit_authors``) whose ``repository_id``, ``pr_number``,
       ``head_sha_start``, ``head_sha_end``, ``CODE_MOWER_AUDIT_RUN`` body digest, AND
       completed-success default-branch publication workflow receipt attestation all verify.
    2. Optional opt-in commit statuses on ``snapshot.head_sha`` with context
       ``code-mower/audit/<lane>`` created by an explicitly configured
       ``trusted_audit_creators`` / ``trusted_audit_app_slugs`` identity (empty ``()`` by
       default so PR-branch ``github-actions`` workflows cannot forge statuses; never
       accepts empty metadata or the PR author).
    3. Optional opt-in check runs on ``snapshot.head_sha`` with name
       ``code-mower/audit/<lane>`` owned by an explicitly configured
       ``trusted_audit_app_slugs`` identity (empty ``()`` by default).

    PR labels (``<lane>-audit-done``), unauthenticated statuses/check-runs, and
    unattested comments are never accepted as exact-HEAD proof.
    """

    target_sha = snapshot.head_sha.lower()
    pr_author_lower = str(snapshot.author or "").strip().lower()
    trusted_app_slugs_lower, trusted_creators_lower = validate_trusted_audit_identities(
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
    )
    verdicts: dict[str, str] = {}

    # 1. Authenticated exact-HEAD commit statuses (newest trusted status first).
    seen_audit_status_lanes: set[str] = set()
    for st in snapshot.commit_statuses:
        ctx = str(st.get("context") or "").strip()
        if not ctx.startswith(AUDIT_STATUS_PREFIX):
            continue
        lane = _normalize_audit_product_lane(ctx[len(AUDIT_STATUS_PREFIX) :])
        if not lane or lane in seen_audit_status_lanes:
            continue
        if not _is_trusted_audit_status(
            st,
            pr_author=pr_author_lower,
            trusted_creators_lower=trusted_creators_lower,
            trusted_app_slugs_lower=trusted_app_slugs_lower,
        ):
            continue
        seen_audit_status_lanes.add(lane)
        state = str(st.get("state") or "").lower()
        if state == "success":
            verdicts[lane] = _merge_lane_state(verdicts.get(lane), "pass")
        elif state in {"failure", "error"}:
            verdicts[lane] = _merge_lane_state(verdicts.get(lane), "blocked")
        elif state == "pending":
            verdicts[lane] = _merge_lane_state(verdicts.get(lane), "pending")

    eff_owners = policy_parity.merge_decision_authorities(snapshot.repo_policy.owner_logins if snapshot.repo_policy is not None else (), snapshot.owner_logins)
    eff_auth = policy_parity.effective_decision_authorities(snapshot, owners=eff_owners)
    repo_owner = snapshot.repo.split("/", 1)[0].lower() if "/" in snapshot.repo else ""
    decision_records, _ = policy_parity.collect_trusted_decisions(snapshot.comments, authorities=eff_auth, owner_authorities=eff_owners, head_sha=target_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at, allow_solo_owner_self=_has_recognized_agent_builder_provenance(snapshot.labels), repo_owner=repo_owner, allow_solo_org=_allow_solo_org(snapshot.repo_policy, repo_owner_type=snapshot.repo_owner_type))
    blk_sevs = policy_parity.effective_snapshot_blocker_severities(snapshot, _snapshot_changed_paths(snapshot))

    # 2. Authenticated exact-HEAD check runs (latest per lane by execution recency:
    #    started_at/id, NOT completed_at first so an in-progress/queued rerun overrides
    #    a stale completed run).
    latest_check_by_lane: dict[str, tuple[tuple[str, int, int], str, Mapping[str, Any]]] = {}
    for index, run in enumerate(snapshot.check_runs):
        name = str(run.get("name") or "").strip()
        if not name.startswith(AUDIT_STATUS_PREFIX):
            continue
        run_sha = str(run.get("head_sha") or "").strip().lower()
        if run_sha and run_sha != target_sha:
            continue
        if not _is_trusted_audit_check_run(
            run,
            pr_author=pr_author_lower,
            trusted_creators_lower=trusted_creators_lower,
            trusted_app_slugs_lower=trusted_app_slugs_lower,
        ):
            continue
        if isinstance(out := run.get("output"), Mapping) and (tm := policy_parity._CHECK_RUN_TITLE_RE.fullmatch(str(out.get("title") or ""))) is not None and int(tm.group("pr")) != snapshot.pr_number:
            continue
        lane = _normalize_audit_product_lane(name[len(AUDIT_STATUS_PREFIX) :])
        if not lane:
            continue
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status in NON_TERMINAL_CHECK_STATUSES:
            mapped = "pending"
        elif conclusion == "success":
            mapped = "pass"
        elif conclusion in FAILING_CHECK_CONCLUSIONS:
            mapped = "blocked"
        else:
            mapped = "pending"
        started_at = str(run.get("started_at") or "").strip()
        run_id = run.get("id") if type(run.get("id")) is int else 0
        cand_key = (started_at, run_id, index)
        prev = latest_check_by_lane.get(lane)
        if prev is None:
            is_newer = True
        else:
            prev_started, prev_id, prev_idx = prev[0]
            if started_at and prev_started:
                is_newer = cand_key >= prev[0]
            elif run_id > 0 and prev_id > 0:
                is_newer = (run_id, index) >= (prev_id, prev_idx)
            else:
                is_newer = cand_key >= prev[0]
        if is_newer:
            latest_check_by_lane[lane] = (cand_key, mapped, run)
    for lane, (_key, mapped, run) in latest_check_by_lane.items():
        if mapped == "blocked" and str(run.get("status") or "").lower() == "completed" and str(run.get("conclusion") or "").lower() == "failure" and policy_parity.is_blocked_check_run_waived(run, lane=lane, pr_number=snapshot.pr_number, head_sha=target_sha, decision_records=decision_records, norm_lane=_normalize_audit_product_lane, latest_base_change_at=snapshot.latest_base_change_at, blocker_severities=blk_sevs):
            mapped = "pass"
        verdicts[lane] = _merge_lane_state(verdicts.get(lane), mapped)

    # 3. Attested canonical CODE_MOWER_AUDIT_PUBLICATION comments bound to exact HEAD.
    trusted_lower = {author.lower() for author in trusted_audit_authors}
    latest_comment_by_lane: dict[str, tuple[tuple[int, int, int], str]] = {}
    for index, comment in enumerate(snapshot.comments):
        author = str(((comment.get("user") or {}).get("login")) or "").strip().lower()
        if author != "github-actions[bot]" or author not in trusted_lower:
            continue
        parsed = _parse_publication_comment_binding(
            comment,
            repo_id=snapshot.repo_id,
            pr_number=snapshot.pr_number,
            head_sha=target_sha,
        )
        if parsed is None:
            continue
        marker, run_id, comment_id, _workflow_head_sha = parsed
        body = str(comment.get("body") or "")
        if not _is_publication_comment_attested(
            snapshot,
            body=body,
            run_id=run_id,
            comment_id=comment_id,
        ):
            continue
        if attested_comment_ids is not None:
            attested_comment_ids.add(comment_id)
        raw_lane = str(marker.get("lane") or "")
        lane = _normalize_audit_product_lane(raw_lane)
        verdict_val = str(marker.get("verdict") or "").strip().upper()
        if not lane or verdict_val not in {"PASS", "BLOCKED"}:
            continue
        created_at = marker.get("created_at") if type(marker.get("created_at")) is int else 0
        sort_key = (created_at, comment_id, index)
        waived = verdict_val == "BLOCKED" and policy_parity.is_blocked_publication_waived(comment, marker, lane=raw_lane, decision_records=decision_records, latest_base_change_at=snapshot.latest_base_change_at, blocker_severities=blk_sevs)
        mapped = "pass" if (verdict_val == "PASS" or waived) else "blocked"
        prev = latest_comment_by_lane.get(lane)
        if prev is None or sort_key >= prev[0]:
            latest_comment_by_lane[lane] = (sort_key, mapped)
    for lane, (_key, mapped) in latest_comment_by_lane.items():
        verdicts[lane] = _merge_lane_state(verdicts.get(lane), mapped)

    return verdicts


def _builder_vendors(labels: Sequence[str]) -> tuple[str, ...]:
    return tuple(label[8:].strip().lower() for label in labels if label.lower().startswith("builder:"))


def _evaluate_optional_auto_approve(snapshot: PullRequestSnapshot, *, verdict: GateVerdict, scorecard=None, now=None, **audit_trust) -> cm_auto_approve.AutoApproveDecision:
    policy = snapshot.repo_policy
    if (policy is None or policy.policy_error is not None or policy.from_default_branch_config is not True
            or policy.auto_approve is None or not policy.auto_approve.enabled):
        return cm_auto_approve.evaluate_auto_approve_eligibility(
            cm_auto_approve.AutoApprovePolicy(), changed_paths=None, diff_bytes=None, ci_passed=False, peer_verdicts=(), scorecard=None)
    peers = extract_exact_head_audit_verdicts(snapshot, **audit_trust)
    builders, raw = _builder_vendors(snapshot.labels), snapshot.changed_files or ()
    files = [entry for item in raw if (entry := _normalize_changed_file_entry(item)) is not None]
    complete = not snapshot.changed_files_incomplete and len(files) == len(raw) and snapshot.changed_files_count in (None, len(files))
    return cm_auto_approve.evaluate_auto_approve_eligibility(
        policy.auto_approve, repo=snapshot.repo, repo_protected_paths=policy.protected_paths, scorecard=scorecard, now=now,
        changed_paths=[p for f in files for p in (f.filename, f.previous_filename) if p] if complete else None,
        deleted_paths=[f.filename for f in files if f.status == "removed"],
        test_deletions_detected=any(_triggers_test_integrity_guard(f) for f in files),
        diff_bytes=snapshot.diff_bytes, ci_passed=verdict.state == "success",
        peer_verdicts=[cm_auto_approve.PeerAuditVerdict(k, v) for k, v in peers.items()],
        builder=builders[0] if builders else None, contributors=builders)


def default_metadata_gate_evaluator(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
    require_changed_files: bool = True,
    protected_path_prefixes: Sequence[str] = DEFAULT_PROTECTED_PATH_PREFIXES,
    owner_approval_labels: frozenset[str] = frozenset(),
    budget_thresholds: pr_budget.PrBudgetThresholds | None = None,
    scorecard=None, now=None,
) -> GateVerdict:
    verdict = _evaluate_metadata_gate_core(
        snapshot,
        trusted_audit_authors=trusted_audit_authors,
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
        require_changed_files=require_changed_files,
        protected_path_prefixes=protected_path_prefixes,
        owner_approval_labels=owner_approval_labels,
    )
    decision = _evaluate_optional_auto_approve(snapshot, verdict=verdict, trusted_audit_authors=trusted_audit_authors,
        trusted_audit_app_slugs=trusted_audit_app_slugs, trusted_audit_creators=trusted_audit_creators, scorecard=scorecard, now=now)
    verdict = replace(verdict, auto_approve_eligible=decision.eligible, auto_approve_demoted=decision.demoted, auto_approve=decision.to_dict())
    budget_report = evaluate_snapshot_pr_budget(snapshot, thresholds=budget_thresholds)
    if budget_report is None:
        return verdict
    return replace(
        verdict,
        pr_budget=budget_report.to_dict(),
        pr_budget_summary=pr_budget.format_pr_budget_summary(budget_report).strip(),
    )


def _pr_size_guardrail(snapshot: PullRequestSnapshot, repo_owner: str) -> GateVerdict | None:
    policy = snapshot.repo_policy
    if policy is None or (policy.max_pr_lines is None and policy.max_pr_files is None):
        return None
    entries = None if snapshot.changed_files_incomplete else snapshot.changed_files
    files = _as_non_negative_int(snapshot.pr_changed_files)
    if files is None:
        files = _as_non_negative_int(snapshot.changed_files_count)
    if files is None and entries is not None:
        files = len(entries)
    lines = _as_non_negative_int(snapshot.pr_changed_lines)
    if lines is None and policy.max_pr_lines is not None:
        added, deleted = _as_non_negative_int(snapshot.additions), _as_non_negative_int(snapshot.deletions)
        if added is not None and deleted is not None:
            lines = added + deleted
        elif entries is not None:
            normalized = [_normalize_changed_file_entry(item) for item in entries]
            if all(_has_explicit_file_line_counts(entry) for entry in normalized):
                lines = sum(entry.additions + entry.deletions for entry in normalized if entry is not None)

    limits = ((lines, policy.max_pr_lines, "LOC", "max_pr_lines"), (files, policy.max_pr_files, "files", "max_pr_files"))
    if all(limit is None or (count is not None and count <= limit) for count, limit, _, _ in limits):
        return None
    if not snapshot.owner_changes_requested and not snapshot.invalid_gate_override_reason:
        override_label = snapshot.gate_override_label.strip().lower()
        if snapshot.owner_approved and override_label and any(lbl.strip().lower() == override_label for lbl in snapshot.labels):
            return None
        owners = policy_parity.merge_decision_authorities(policy.owner_logins, snapshot.owner_logins)
        if policy_parity.has_exact_head_pr_size_waiver(
            snapshot.comments, authorities=policy_parity.effective_decision_authorities(snapshot, owners=owners),
            owner_authorities=owners, head_sha=snapshot.head_sha, pr_author=snapshot.author, base_ref=snapshot.base_ref,
            base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at,
            allow_solo_owner_self=_has_recognized_agent_builder_provenance(snapshot.labels), repo_owner=repo_owner,
            allow_solo_org=_allow_solo_org(policy, repo_owner_type=snapshot.repo_owner_type),
        ):
            return None
    for count, limit, unit, key in limits:
        if limit is not None and count is not None and count > limit:
            description = f"PR size {count} {unit} exceeds {key}={limit} — split PR or request owner exception"
            return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "failure", description[:140], reasons=("pr_size_exceeded",))
    description = f"Policy evidence unavailable: PR size metadata missing for {snapshot.head_sha[:7]}."
    return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "pending", description[:140], reasons=("pr_size_metadata_unavailable",))


def _evaluate_metadata_gate_core(
    snapshot: PullRequestSnapshot,
    *,
    trusted_audit_authors: frozenset[str] = DEFAULT_TRUSTED_AUDIT_AUTHORS,
    trusted_audit_app_slugs: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_APP_SLUGS,
    trusted_audit_creators: Sequence[str] | frozenset[str] = DEFAULT_TRUSTED_AUDIT_CREATORS,
    require_changed_files: bool = True,
    protected_path_prefixes: Sequence[str] = DEFAULT_PROTECTED_PATH_PREFIXES,
    owner_approval_labels: frozenset[str] = frozenset(),
) -> GateVerdict:
    """Deterministic metadata-only merge-bar evaluator enforcing exact-HEAD and green CI.

    Checks (fail-closed):
    - Draft PR -> ``pending``.
    - Non-gate CI check runs AND latest per-context commit statuses failing ->
      ``failure``; non-terminal/pending -> ``pending``.
    - Any ``*-audit-blocked`` label or exact-HEAD blocked verdict -> ``failure``.
    - Independent cross-vendor exact-HEAD audit PASS evidence bound to
      ``snapshot.head_sha`` (excluding PR builder lane) -> ``success`` only when
      all required independent lanes have exact-HEAD PASS evidence; PR labels
      alone never produce ``success``.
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
    owner_holds = sorted(lbl for lbl in snapshot.labels if lbl.strip().lower() in _OWNER_HOLD_LABELS)
    if owner_holds:
        return GateVerdict(repo=snapshot.repo, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, state="pending", description=f"{owner_holds[0]}: waiting on owner", reasons=("owner_hold_label",))
    if snapshot.repo_policy is not None and snapshot.repo_policy.policy_error and not snapshot.invalid_gate_override_reason:
        return GateVerdict(repo=snapshot.repo, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, state="pending", description=f"Default-branch code-mower.yml policy unavailable ({snapshot.repo_policy.policy_error})."[:140], reasons=(snapshot.repo_policy.policy_error,))
    repo_owner = snapshot.repo.split("/", 1)[0].lower() if "/" in snapshot.repo else ""
    size_verdict = _pr_size_guardrail(snapshot, repo_owner)
    if size_verdict and (not snapshot.invalid_gate_override_reason or "pr_size_exceeded" in size_verdict.reasons):
        return size_verdict
    if snapshot.invalid_gate_override_reason:
        return GateVerdict(repo=snapshot.repo, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, state="failure", description=f"Owner gate override label is invalid or stale for {snapshot.head_sha[:7]}.", reasons=(snapshot.invalid_gate_override_reason,))

    failing_checks: list[str] = []
    pending_checks: list[str] = []
    passing_checks: list[str] = []
    target_sha = snapshot.head_sha.lower()

    for run in snapshot.check_runs:
        name = str(run.get("name") or "").strip()
        app_obj = run.get("app")
        app_slug = str(app_obj.get("slug") or "") if isinstance(app_obj, Mapping) else None
        run_id = _extract_actions_run_id(run, snapshot.repo)
        suite_obj = run.get("check_suite")
        raw_suite_id = suite_obj.get("id") if isinstance(suite_obj, Mapping) else None
        run_suite_id = raw_suite_id if type(raw_suite_id) is int and raw_suite_id > 0 else None
        wf_path = (
            snapshot.verified_check_workflows.get((run_id, run_suite_id))
            if run_id is not None and run_suite_id is not None
            else None
        )
        if _is_internal_code_mower_check(
            name, app_slug=app_slug, is_check_run=True, verified_workflow_path=wf_path,
        ):
            continue
        run_sha = str(run.get("head_sha") or "").strip().lower()
        if run_sha and run_sha != target_sha:
            continue
        status = str(run.get("status") or "").lower()
        conclusion = str(run.get("conclusion") or "").lower()
        if status in NON_TERMINAL_CHECK_STATUSES or status != "completed":
            pending_checks.append(name or "check")
        elif conclusion in FAILING_CHECK_CONCLUSIONS:
            failing_checks.append(name or "check")
        elif conclusion in PASSING_CHECK_CONCLUSIONS:
            slug_l = str(app_slug or "").strip().lower()
            is_verified_hk_passing = False
            is_verified_non_hk = False
            if slug_l == "github-actions" and _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(name.lower()) is not None:
                if run_id is not None and run_id in snapshot.verified_housekeeping_passing_workflows:
                    is_verified_hk_passing = True
                elif run_id is not None and run_id in snapshot.verified_non_housekeeping_workflows:
                    expected_non_hk_suite = snapshot.verified_non_housekeeping_workflows[run_id]
                    is_verified_non_hk = (
                        expected_non_hk_suite is None
                        or run_suite_id is None
                        or run_suite_id == expected_non_hk_suite
                    )
                else:
                    # Fail closed for housekeeping-named github-actions checks when Actions
                    # metadata is unavailable so housekeeping success never satisfies CI.
                    is_verified_hk_passing = True
            if is_verified_non_hk or not is_verified_hk_passing:
                passing_checks.append(name or "check")
        else:
            # Fail closed on unrecognized/missing conclusions rather than treating as green.
            pending_checks.append(name or "check")

    # Evaluate latest status per non-gate CI context in snapshot.commit_statuses.
    seen_ci_contexts: set[str] = set()
    for st in snapshot.commit_statuses:
        ctx = str(st.get("context") or "").strip()
        if _is_internal_code_mower_check(ctx, is_check_run=False) or ctx in seen_ci_contexts:
            continue
        seen_ci_contexts.add(ctx)
        state = str(st.get("state") or "").lower()
        if state in {"failure", "error"}:
            failing_checks.append(ctx or "status")
        elif state == "success":
            passing_checks.append(ctx or "status")
        else:
            pending_checks.append(ctx or "status")

    if failing_checks:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="failure",
            description=f"CI checks failed: {', '.join(sorted(set(failing_checks))[:3])}",
            reasons=("ci_failed",),
        )
    if pending_checks:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=f"Waiting for CI checks: {', '.join(sorted(set(pending_checks))[:3])}",
            reasons=("ci_pending",),
        )

    label_set = set(snapshot.labels)
    effective_protected_paths = tuple(dict.fromkeys((*protected_path_prefixes, *snapshot.repo_policy.protected_paths))) if snapshot.repo_policy is not None else protected_path_prefixes
    exact_head_verdicts = extract_exact_head_audit_verdicts(
        snapshot,
        trusted_audit_authors=trusted_audit_authors,
        trusted_audit_app_slugs=trusted_audit_app_slugs,
        trusted_audit_creators=trusted_audit_creators,
    )
    trusted_app_slugs_lower, trusted_creators_lower = validate_trusted_audit_identities(trusted_audit_app_slugs=trusted_audit_app_slugs, trusted_audit_creators=trusted_audit_creators)
    pr_author_lower = str(snapshot.author or "").strip().lower()
    is_trusted_cr = (lambda r: _is_trusted_audit_check_run(r, pr_author=pr_author_lower, trusted_creators_lower=trusted_creators_lower, trusted_app_slugs_lower=trusted_app_slugs_lower)) if trusted_app_slugs_lower else None
    blk_sevs = policy_parity.effective_snapshot_blocker_severities(snapshot, _snapshot_changed_paths(snapshot))
    p2_enabled = bool(snapshot.repo_policy and snapshot.repo_policy.p2_round_limit is not None)
    decision_waived_lanes, protected_path_waived, p2_entries, pub_blocked_lanes = policy_parity.collect_publication_signals(snapshot, trusted_audit_authors=trusted_audit_authors, exact_head_verdicts=exact_head_verdicts, collect_p2_history=p2_enabled, parse_binding=_parse_publication_comment_binding, is_attested=_is_publication_comment_attested, norm_lane=_normalize_audit_product_lane, allow_solo_owner_self=_has_recognized_agent_builder_provenance(snapshot.labels), repo_owner=repo_owner, allow_solo_org=_allow_solo_org(snapshot.repo_policy, repo_owner_type=snapshot.repo_owner_type), is_trusted_check_run=is_trusted_cr, blocker_severities=blk_sevs)
    blocked_labels = sorted(
        label for label in label_set if label.endswith(("-audit-blocked", "-review-blocked"))
        and _normalize_audit_product_lane(label.removesuffix("-audit-blocked").removesuffix("-review-blocked")) not in decision_waived_lanes
    )
    blocked_head_lanes = sorted(
        lane for lane, state in exact_head_verdicts.items() if state == "blocked"
    )
    if blocked_labels or blocked_head_lanes:
        structured_cr_lanes = policy_parity.structured_blocked_check_run_lanes(snapshot, is_trusted_check_run=is_trusted_cr, norm_lane=_normalize_audit_product_lane, blocker_severities=blk_sevs) if is_trusted_cr is not None else frozenset()
        non_pub_runs = tuple(r for r in snapshot.check_runs if not (structured_cr_lanes and str(r.get("name") or "").strip().startswith(AUDIT_STATUS_PREFIX) and (not (rsha := str(r.get("head_sha") or "").strip().lower()) or rsha == target_sha) and _normalize_audit_product_lane(str(r.get("name") or "").strip()[len(AUDIT_STATUS_PREFIX):]) in structured_cr_lanes))
        non_pub_states = extract_exact_head_audit_verdicts(replace(snapshot, comments=(), check_runs=non_pub_runs), trusted_audit_authors=trusted_audit_authors, trusted_audit_app_slugs=trusted_audit_app_slugs, trusted_audit_creators=trusted_audit_creators)
        if p2_enabled and snapshot.repo_policy is not None and passing_checks and not any(st in {"blocked", "pending"} for st in non_pub_states.values()) and set(blocked_head_lanes).issubset(pub_blocked_lanes) and (p2_v := _evaluate_p2_cap_override(snapshot, label_set=label_set, blocked_head_lanes=blocked_head_lanes, pub_blocked_lanes=pub_blocked_lanes, exact_head_verdicts=exact_head_verdicts, p2_entries=p2_entries, require_changed_files=require_changed_files, protected_paths=effective_protected_paths, has_test_integrity_approval=snapshot.owner_approved or bool(owner_approval_labels and (label_set & owner_approval_labels)), trusted_audit_creators=trusted_audit_creators)) is not None:
            return p2_v
        details = sorted(set(blocked_labels + [f"{lane}:blocked" for lane in blocked_head_lanes]))
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="failure",
            description=f"Audit blocked: {', '.join(details[:3])}",
            reasons=("audit_blocked",),
        )

    if not passing_checks:
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=f"Waiting for affirmative CI evidence on {snapshot.head_sha[:7]}.",
            reasons=("ci_missing",),
        )

    # Identify recognized builder lanes for strict author exclusion and provenance enforcement.
    raw_builder_labels = [
        label for label in label_set if label.lower().startswith("builder:")
    ]
    parsed_builder_lanes: set[str] = set()
    unknown_builder_labels: list[str] = []
    for label in raw_builder_labels:
        suffix = label.split(":", 1)[1].strip()
        normalized = _normalize_audit_lane(suffix)
        if normalized in RECOGNIZED_BUILDER_LANES:
            parsed_builder_lanes.add(normalized)
        else:
            unknown_builder_labels.append(label)

    if not parsed_builder_lanes or unknown_builder_labels:
        detail = (
            f"unrecognized builder label(s): {', '.join(sorted(unknown_builder_labels)[:3])}"
            if unknown_builder_labels
            else "missing recognized builder:<lane> label"
        )
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=(
                f"Waiting for builder provenance on {snapshot.head_sha[:7]}: {detail}"
            )[:140],
            reasons=("builder_provenance_missing",),
        )
    # builder:human establishes non-agent human provenance without excluding AI audit lanes.
    builder_lanes = parsed_builder_lanes - {"human"}
    needed_lanes_set: set[str] = set()
    for label in label_set:
        if not label.startswith("needs-"):
            continue
        for suffix in ("-audit", "-review"):
            if label.endswith(suffix):
                lane_norm = _normalize_audit_product_lane(label[len("needs-") : -len(suffix)])
                if lane_norm:
                    needed_lanes_set.add(lane_norm)
                break
    needed_lanes = sorted(needed_lanes_set)
    # Require exact-HEAD PASS evidence; PR labels alone never grant merge authority.
    def _excluded_by_builder(lane: str) -> bool:
        return lane in builder_lanes or any(
            vendor_families.same_vendor_family(lane, builder) for builder in builder_lanes
        )

    exact_head_passed = {
        lane for lane, state in exact_head_verdicts.items() if state == "pass"
    }
    independent_passed = sorted(
        lane for lane in exact_head_passed if not _excluded_by_builder(lane)
    )

    unattested_without_actions_read = _has_unattested_publication_comment_without_actions_read(
        snapshot,
        trusted_audit_authors=trusted_audit_authors,
    )

    if needed_lanes:
        missing = [
            lane
            for lane in needed_lanes
            if not _excluded_by_builder(lane) and lane not in exact_head_passed
        ]
        if missing:
            if unattested_without_actions_read:
                return GateVerdict(
                    repo=snapshot.repo,
                    pr_number=snapshot.pr_number,
                    head_sha=snapshot.head_sha,
                    state="pending",
                    description=(
                        f"Publication comment on {snapshot.head_sha[:7]} is unattested "
                        f"(actions:read disabled); enable --actions-read or use a reviewer App."
                    )[:140],
                    reasons=(
                        "unattested_publication_comment_actions_read_disabled",
                        "audit_pending",
                    ),
                )
            return GateVerdict(
                repo=snapshot.repo,
                pr_number=snapshot.pr_number,
                head_sha=snapshot.head_sha,
                state="pending",
                description=(
                    f"Waiting for exact-HEAD independent audit ({snapshot.head_sha[:7]}): "
                    f"{', '.join(missing)}"
                ),
                reasons=("audit_pending",),
            )

    if not independent_passed:
        if unattested_without_actions_read:
            return GateVerdict(
                repo=snapshot.repo,
                pr_number=snapshot.pr_number,
                head_sha=snapshot.head_sha,
                state="pending",
                description=(
                    f"Publication comment on {snapshot.head_sha[:7]} is unattested "
                    f"(actions:read disabled); enable --actions-read or use a reviewer App."
                )[:140],
                reasons=(
                    "unattested_publication_comment_actions_read_disabled",
                    "independent_review_required",
                ),
            )
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=(
                f"Waiting for exact-HEAD independent review verdict for {snapshot.head_sha[:7]}."
            ),
            reasons=("independent_review_required",),
        )

    # ADR #1146 / #1096 metadata-only policy guardrails before publishing success:
    # (a) changed-file metadata must be available and complete when required,
    # (b) protected-path edits require explicit owner approval,
    # (c) test deletions/emptying trigger the test-integrity guard without owner approval.
    if require_changed_files and (snapshot.changed_files_incomplete or snapshot.changed_files is None):
        if snapshot.changed_files_incomplete:
            return GateVerdict(
                repo=snapshot.repo,
                pr_number=snapshot.pr_number,
                head_sha=snapshot.head_sha,
                state="pending",
                description=(
                    f"Policy evidence incomplete: changed-file metadata truncated or count "
                    f"mismatched for {snapshot.head_sha[:7]}."
                )[:140],
                reasons=("changed_file_metadata_incomplete",),
            )
        return GateVerdict(
            repo=snapshot.repo,
            pr_number=snapshot.pr_number,
            head_sha=snapshot.head_sha,
            state="pending",
            description=(
                f"Policy evidence unavailable: changed-file metadata missing for "
                f"{snapshot.head_sha[:7]}."
            ),
            reasons=("policy_evidence_unavailable",),
        )

    if snapshot.changed_files is not None:
        normalized_files = [
            entry
            for raw in snapshot.changed_files
            if (entry := _normalize_changed_file_entry(raw)) is not None
        ]
        has_test_approval = snapshot.owner_approved or bool(
            owner_approval_labels and (label_set & owner_approval_labels)
        )
        has_prot_approval = has_test_approval or (protected_path_waived and not snapshot.owner_changes_requested)
        if not has_prot_approval:
            protected_hits = sorted(
                {
                    path
                    for entry in normalized_files
                    for path in (
                        (entry.filename, entry.previous_filename)
                        if entry.previous_filename
                        else (entry.filename,)
                    )
                    if _matches_protected_path(path, effective_protected_paths)
                }
            )
            if protected_hits:
                return GateVerdict(
                    repo=snapshot.repo,
                    pr_number=snapshot.pr_number,
                    head_sha=snapshot.head_sha,
                    state="pending",
                    description=(
                        f"Owner action required: protected path modified "
                        f"({', '.join(protected_hits[:2])})."
                    )[:140],
                    reasons=("protected_path_owner_approval_required",),
                )
        if not has_test_approval:
            test_integrity_hits = sorted(
                {
                    (
                        entry.previous_filename
                        if entry.previous_filename
                        and _is_test_file_path(entry.previous_filename)
                        and not _is_test_file_path(entry.filename)
                        else entry.filename
                    )
                    for entry in normalized_files
                    if _triggers_test_integrity_guard(entry)
                }
            )
            if test_integrity_hits:
                return GateVerdict(
                    repo=snapshot.repo,
                    pr_number=snapshot.pr_number,
                    head_sha=snapshot.head_sha,
                    state="failure",
                    description=(
                        f"Owner action required: test integrity guard triggered "
                        f"({', '.join(test_integrity_hits[:2])})."
                    )[:140],
                    reasons=("test_integrity_guard_triggered",),
                )

    return GateVerdict(
        repo=snapshot.repo,
        pr_number=snapshot.pr_number,
        head_sha=snapshot.head_sha,
        state="success",
        description=f"Independent exact-HEAD gate passed ({', '.join(independent_passed)}).",
        reasons=("gate_passed",),
    )


LOGGER = logging.getLogger(__name__)


def _compute_p2_cap_context(snapshot: PullRequestSnapshot, *, label_set: set[str], blocked_head_lanes: Sequence[str], pub_blocked_lanes: frozenset[str], exact_head_verdicts: Mapping[str, str], p2_entries: Sequence[policy_parity.P2RoundEntry], require_changed_files: bool, protected_paths: Sequence[str], has_test_integrity_approval: bool, trusted_audit_creators: Sequence[str] | frozenset[str]) -> tuple[p2_cap.P2CapEvaluation, tuple[str, ...], tuple[str, ...], tuple[str, ...]] | GateVerdict | None:
    if snapshot.repo_policy is None or (req_info := policy_parity.required_p2_lanes(label_set, blocked_head_lanes=blocked_head_lanes, norm_builder=_normalize_audit_lane, norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES)) is None:
        return None
    req_p2, b_lanes = req_info
    if any(exact_head_verdicts.get(ln) != "pass" and ln not in pub_blocked_lanes for ln in req_p2):
        return None
    excl = lambda ln: ln in b_lanes or any(vendor_families.same_vendor_family(ln, b) for b in b_lanes)  # noqa: E731
    if (p2_eval := policy_parity.evaluate_p2_history(p2_entries, current_head_sha=snapshot.head_sha, repo_policy=snapshot.repo_policy, required_lanes=req_p2, current_ci_passed=True, round_diffs=snapshot.p2_round_diffs, round_ci_passed=snapshot.p2_round_ci_passed)) is None or not (p2_eval.eligible or p2_eval.owner_decision_required):
        return None
    if require_changed_files and (snapshot.changed_files_incomplete or snapshot.changed_files is None):
        return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "pending", f"Policy evidence unavailable for P2 graduation on {snapshot.head_sha[:7]}.", reasons=("changed_file_metadata_incomplete" if snapshot.changed_files_incomplete else "policy_evidence_unavailable",))
    nfiles = [e for r in (snapshot.changed_files or ()) if (e := _normalize_changed_file_entry(r)) is not None]
    prot_hits = tuple(sorted({p for e in nfiles for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if _matches_protected_path(p, protected_paths)}))
    test_hits = sorted({(e.previous_filename if e.previous_filename and _is_test_file_path(e.previous_filename) and not _is_test_file_path(e.filename) else e.filename) for e in nfiles if _triggers_test_integrity_guard(e)})
    if test_hits and not has_test_integrity_approval:
        return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "failure", f"Owner action required: test integrity guard triggered ({', '.join(test_hits[:2])})."[:140], reasons=("test_integrity_guard_triggered",))
    latest_head_p2: dict[str, tuple[tuple[tuple[int, float], int, int], str]] = {}
    for e in p2_entries:
        if e.head_sha == snapshot.head_sha.lower():
            pts = policy_parity.p2_cap._parse_timestamp(e.timestamp)
            key = (pts, e.comment_id, e.order_index)
            if pts[0] != 1: latest_head_p2[e.lane] = (((2, float("inf")), 0, 0), "blocked")  # noqa: E701
            elif e.lane not in latest_head_p2 or key >= latest_head_p2[e.lane][0]: latest_head_p2[e.lane] = (key, e.verdict)  # noqa: E701
    pr_bound_passes = {ln for ln, (_k, v) in latest_head_p2.items() if v == "pass"}
    return p2_eval, prot_hits, tuple(sorted(ln for ln, st in exact_head_verdicts.items() if st == "pass" and ln in pr_bound_passes and not excl(ln))), (*trusted_audit_creators, snapshot.app_bot_login, *snapshot.owner_logins, *(snapshot.repo_policy.owner_logins if snapshot.repo_policy else ()))


def _evaluate_p2_cap_override(snapshot: PullRequestSnapshot, *, label_set: set[str], blocked_head_lanes: Sequence[str], pub_blocked_lanes: frozenset[str], exact_head_verdicts: Mapping[str, str], p2_entries: Sequence[policy_parity.P2RoundEntry], require_changed_files: bool, protected_paths: Sequence[str], has_test_integrity_approval: bool, trusted_audit_creators: frozenset[str]) -> GateVerdict | None:
    ctx = _compute_p2_cap_context(snapshot, label_set=label_set, blocked_head_lanes=blocked_head_lanes, pub_blocked_lanes=pub_blocked_lanes, exact_head_verdicts=exact_head_verdicts, p2_entries=p2_entries, require_changed_files=require_changed_files, protected_paths=protected_paths, has_test_integrity_approval=has_test_integrity_approval, trusted_audit_creators=trusted_audit_creators)
    if ctx is None or isinstance(ctx, GateVerdict):
        return ctx
    p2_eval, prot_hits, independent_passed, trusted_authors = ctx
    out = policy_parity.resolve_p2_cap_verdict(p2_eval, comments=snapshot.comments, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, protected_hits=prot_hits, independent_passed=independent_passed, trusted_authors=trusted_authors, base_ref=snapshot.base_ref, base_sha=snapshot.base_sha, latest_base_change_at=snapshot.latest_base_change_at)
    return GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, out[0], out[1], reasons=out[2]) if out else None


def _extract_p2_followup_findings(snapshot: PullRequestSnapshot, *, remaining_ids: Sequence[str], blocked_lanes: Sequence[str] = (), is_trusted_check_run: Callable[[Mapping[str, Any]], bool] | None, blocker_severities: Sequence[str]) -> tuple[p2_cap.P2FollowupFinding, ...]:
    """Extract sanitized remaining P2 findings from newest winning current-head publications and Check Runs."""
    remaining_set, blocked_set, target_sha = set(remaining_ids), set(blocked_lanes), snapshot.head_sha.lower()
    if not remaining_set: return ()  # noqa: E701
    by_id, win_pub = {}, {}
    for idx, c in enumerate(snapshot.comments):
        if isinstance(c, Mapping) and str(((c.get("user") or {}).get("login")) or "").strip().lower() == "github-actions[bot]" and policy_parity._after_base_change(c, snapshot.latest_base_change_at) and (parsed := _parse_publication_comment_binding(c, repo_id=snapshot.repo_id, pr_number=snapshot.pr_number, head_sha=target_sha)) is not None:
            marker, run_id, comment_id, _ = parsed
            if _is_publication_comment_attested(snapshot, body=str(c.get("body") or ""), run_id=run_id, comment_id=comment_id, target_head_sha=target_sha) and (lane := _normalize_audit_product_lane(str(marker.get("lane") or ""))) and (not blocked_set or lane in blocked_set):
                sk, pts = (marker.get("created_at") if type(marker.get("created_at")) is int else 0, comment_id, idx), policy_parity.p2_cap._parse_timestamp(policy_parity.utc_iso_from_epoch(marker.get("created_at"), str(c.get("created_at") or "")))
                if lane not in win_pub or sk >= win_pub[lane][0]: win_pub[lane] = (sk, marker, pts)  # noqa: E701
    for lane, (_sk, marker, pts) in win_pub.items():
        if str(marker.get("verdict") or "").strip().upper() == "BLOCKED" and isinstance(raw_f := marker.get("findings"), list):
            for it in raw_f:
                if isinstance(it, Mapping) and str(it.get("severity") or "").strip().upper() == "P2" and (fid := str(it.get("finding_id") or "").strip()) in remaining_set and (fid not in by_id or pts >= by_id[fid][0]):
                    by_id[fid] = (pts, p2_cap.P2FollowupFinding(finding_id=fid, file=str(it.get("file") or ""), line=ln if type(ln := it.get("line")) is int and ln > 0 else None, summary=str(it.get("title") or ""), lane=lane))
    if is_trusted_check_run is not None:
        for (_sha, lane), (_k, run) in policy_parity._latest_trusted_check_runs(snapshot.check_runs, target_sha=target_sha, is_trusted_check_run=is_trusted_check_run, norm_lane=_normalize_audit_product_lane, expected_pr_number=snapshot.pr_number).items():
            if (not blocked_set or lane in blocked_set) and str(run.get("status") or "").lower() == "completed" and str(run.get("conclusion") or "").lower() == "failure" and (ts := policy_parity._valid_check_run_ts(run)) and policy_parity._check_run_after_base_change(run, snapshot.latest_base_change_at) and (rows := policy_parity.parse_check_run_findings(run, expected_lane=lane, expected_pr_number=snapshot.pr_number, norm_lane=_normalize_audit_product_lane, blocker_severities=blocker_severities)) is not None:
                pts = policy_parity.p2_cap._parse_timestamp(ts)
                for row in rows:
                    if row["severity"] == "P2" and (fid := row["finding_id"]) in remaining_set and (fid not in by_id or pts >= by_id[fid][0]):
                        by_id[fid] = (pts, p2_cap.P2FollowupFinding(finding_id=fid, file=str(row["file"]), line=ln if type(ln := row.get("line")) is int and ln > 0 else None, summary=str(row["title"]), lane=lane))
    return tuple(by_id[fid][1] for fid in sorted(by_id))


def _format_p2_followup_issue_body(*, repo_slug: str, pr_number: int, head_sha: str, evaluation: p2_cap.P2CapEvaluation, findings: Sequence[p2_cap.P2FollowupFinding] = ()) -> str:
    """Format a bounded, sanitized P2 follow-up issue body with exact deduplication marker."""
    safe_ids = p2_cap._normalize_finding_ids(evaluation.remaining_finding_ids)
    entry_marker = p2_graduation.format_p2_followup_entry_marker(pr_number=pr_number, head_sha=head_sha, remaining_finding_ids=safe_ids)
    def _render(items: Sequence[p2_cap.P2FollowupFinding]) -> str:
        md = p2_cap.format_p2_followup_markdown(repo_slug=repo_slug, pr_number=pr_number, head_sha=head_sha, evaluation=evaluation, findings=items)
        if missing := [fid for fid in safe_ids if f"`{fid}`" not in md]: md = f"{md.rstrip()}\n\n**Additional remaining P2 finding IDs:**\n" + "\n".join(f"- `{fid}`" for fid in missing) + "\n"  # noqa: E701
        return f"{md.replace('<!--', '').replace('-->', '').rstrip()}\n\n{entry_marker}\n"
    body = _render(findings)
    if len(body) > 16_384: body = _render(())  # noqa: E701
    return f"{body.split(p2_graduation.P2_FOLLOWUP_ENTRY_MARKER_PREFIX, 1)[0].rstrip()[: max(1, 16_384 - len(entry_marker) - 8)].rstrip()}\n\n{entry_marker}\n" if len(body) > 16_384 else body


@dataclass(frozen=True)
class _HeadMoved:
    """Internal sentinel when PR head or gate-relevant PR metadata drifts mid-evaluation."""

    head_sha: str
    repo_id: int | None
    reason: str = "head_moving"


def _pr_metadata_fingerprint(pr_payload: Mapping[str, Any]) -> tuple[Any, ...]:
    """Canonical tuple of gate-relevant PR metadata for snapshot drift detection."""

    head_obj = pr_payload.get("head") or {}
    base_obj = pr_payload.get("base") or {}
    repo_obj = base_obj.get("repo") or {}
    labels = tuple(
        sorted(
            str(item.get("name") or "")
            for item in (pr_payload.get("labels") or [])
            if isinstance(item, Mapping) and item.get("name")
        )
    )
    raw_changed_files = pr_payload.get("changed_files")
    changed_files = (
        raw_changed_files
        if type(raw_changed_files) is int and raw_changed_files >= 0
        else None
    )
    return (
        str(pr_payload.get("state") or "").lower(),
        str(head_obj.get("sha") or "").lower(),
        labels,
        bool(pr_payload.get("draft", False)),
        str(base_obj.get("ref") or ""),
        str(base_obj.get("sha") or "").lower(),
        changed_files,
        _as_non_negative_int(pr_payload.get("additions")),
        _as_non_negative_int(pr_payload.get("deletions")),
        str(head_obj.get("ref") or ""),
        str((pr_payload.get("user") or {}).get("login") or ""),
        str(repo_obj.get("default_branch") or ""),
        repo_obj.get("private") if type(repo_obj.get("private")) is bool else None,
    )


@dataclass(frozen=True)
class PrReconcileResult:
    """Structured outcome of reconciling a single PR."""

    repo: str
    pr_number: int
    head_sha: str
    source: str
    profile: str
    status: str  # "published" | "skipped_unchanged" | "skipped_fresh" | "deferred_rate_limit" | "shadow_observed" | "pr_closed" | "halted" | "error" | "head_moving" | "dispatched"
    verdict: GateVerdict | None = None
    publish_result: StatusPublishResult | None = None
    stale_expected_head: bool = False
    evaluation_passes: int = 1
    coalesced: bool = False
    owner_action: OwnerActionDiagnostic | None = None
    error: str | None = None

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
            "error": self.error,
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
    status: str  # "reconciled" | "not_modified" | "halted" | "error"
    not_modified: bool
    etag: str | None
    open_pr_count: int
    pr_results: tuple[PrReconcileResult, ...] = ()
    owner_action: OwnerActionDiagnostic | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "status": self.status,
            "not_modified": self.not_modified,
            "etag": self.etag,
            "open_pr_count": self.open_pr_count,
            "pr_results": [item.to_dict() for item in self.pr_results],
            "owner_action": self.owner_action.to_dict() if self.owner_action else None,
            "error": self.error,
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


@dataclass
class _RefCountedLock:
    lock: threading.Lock = field(default_factory=threading.Lock)
    waiters: int = 0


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
    ) -> None:
        if audit_dispatcher is not None and not isinstance(audit_dispatcher, IdempotentAuditDispatcher):
            raise TypeError("audit_dispatcher must be an IdempotentAuditDispatcher")
        if state_store is not None and not isinstance(state_store, GateStateStore):
            raise TypeError("state_store must be a GateStateStore")
        if isinstance(policy_auto_read_ttl_seconds, bool) or not isinstance(policy_auto_read_ttl_seconds, (int, float)) or not math.isfinite(float(policy_auto_read_ttl_seconds)) or float(policy_auto_read_ttl_seconds) <= 0.0:
            raise ValueError("policy_auto_read_ttl_seconds must be a finite positive number")
        self._dry_run = bool(dry_run)
        self._audit_dispatcher = None if self._dry_run else audit_dispatcher
        self._state_store: GateStateStore | None = state_store
        self._policy_auto_read_ttl_seconds = float(policy_auto_read_ttl_seconds)
        self._policy_generations: dict[str, int] = {}
        self._policy_branches: dict[str, str] = {}
        self._policy_cached_at: dict[str, float] = {}
        self._dirty_store_policy_repos: set[str] = set()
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
        self._policy_lock = threading.RLock()
        if repo_policies is None:
            policy_parity.assert_no_removed_repo_policy_env()
        self._repo_policies, self._p2_diff_provider = {normalize_repo_slug(k): v for k, v in ({} if repo_policies is None else repo_policies).items()}, (policy_parity.load_p2_diff_provider_from_env() if p2_diff_provider is None else p2_diff_provider)
        self._pinned_policy_repos, self._p2_followup_identity_mismatch_repos, self._p2_graduated_claims = set(self._repo_policies), set(), OrderedDict()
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
        self._checkpoint_lock = threading.RLock()
        self._max_checkpoint_pr_entries = max(1, int(max_checkpoint_pr_entries))
        self._settled_pr_refresh_ttl_seconds = max(0.0, float(settled_pr_refresh_ttl_seconds))
        self._pr_poll_freshness: OrderedDict[str, tuple[str, str, str, float]] = OrderedDict()
        self._repo_poll_cursor = 0
        self._clock = clock if clock is not None else time.time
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
        self._head_locks_guard = threading.Lock()
        self._head_locks: dict[tuple[str, str], _RefCountedLock] = {}
        self._repo_inventory_locks_guard = threading.Lock()
        self._repo_inventory_locks: dict[str, threading.Lock] = {}
        self._open_pulls_cache: dict[str, tuple[str, tuple[Mapping[str, Any], ...]]] = {}
        self._workflow_meta_lock = threading.Lock()
        self._workflow_meta_cache: OrderedDict[tuple[str, int], tuple[Mapping[str, Any] | None, float | None]] = OrderedDict()
        self._steward_comment_lock = threading.Lock()
        self._steward_comment_inflight: dict[tuple[str, int], float] = {}
        with self._checkpoint_lock:
            self._prune_checkpoint_bounds_locked()
            if self._checkpoint.etags:
                self._client.load_etags(dict(self._checkpoint.etags))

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

    @contextmanager
    def _head_coordination_lock(self, slug: str, head_sha: str) -> Iterator[None]:
        """Acquire a ref-counted per-(repo, head_sha) lock spanning evaluation and publication."""

        key = (slug, head_sha.lower())
        with self._head_locks_guard:
            entry = self._head_locks.get(key)
            if entry is None:
                entry = _RefCountedLock()
                self._head_locks[key] = entry
            entry.waiters += 1
        entry.lock.acquire()
        try:
            yield
        finally:
            entry.lock.release()
            with self._head_locks_guard:
                entry.waiters -= 1
                if entry.waiters == 0 and self._head_locks.get(key) is entry:
                    del self._head_locks[key]

    def _get_repo_inventory_lock(self, slug: str) -> threading.Lock:
        with self._repo_inventory_locks_guard:
            lock = self._repo_inventory_locks.get(slug)
            if lock is None:
                lock = threading.Lock()
                self._repo_inventory_locks[slug] = lock
            return lock

    def _fetch_authoritative_open_pulls(
        self,
        slug: str,
        *,
        force: bool = False,
        include_pr_number: int | None = None,
    ) -> tuple[tuple[Mapping[str, Any], ...], bool, str | None]:
        """Fetch or conditionally revalidate the single authoritative open-PR inventory.

        Pairs each cached open-PR inventory strictly with its own ETag under a per-repo
        lock, only reusing a cached inventory when its paired ETag is validated by
        ``304 Not Modified``. On every ``200 OK`` refresh (from ``poll_once``,
        commit-level webhooks, or shared-HEAD peer discovery), atomically updates both
        the paired ``(etag, open_pulls)`` cache and ``checkpoint.open_prs_by_repo`` /
        ``pr_heads`` / ``last_seen_updated_at``.
        """

        pulls_etag_path = self._client.open_pulls_etag_path(slug)
        with self._get_repo_inventory_lock(slug):
            cached_entry = self._open_pulls_cache.get(slug)
            client_etag = self._client.get_cached_etag(pulls_etag_path)
            has_paired_cache = (
                cached_entry is not None
                and bool(cached_entry[0])
                and client_etag == cached_entry[0]
            )
            use_conditional = (not force) and has_paired_cache
            pulls, not_modified, etag = self._client.list_open_pulls(
                slug,
                use_etag=use_conditional,
                update_etag=True,
            )
            if not_modified and has_paired_cache and cached_entry is not None:
                return cached_entry[1], True, etag or cached_entry[0]

            if not_modified:
                # Never pair a 304 response with a missing or mismatched inventory.
                pulls, not_modified, etag = self._client.list_open_pulls(
                    slug,
                    use_etag=False,
                    update_etag=True,
                )

            fresh_tuple = tuple(pulls)
            cleaned_etag = str(etag or "").strip()
            if cleaned_etag:
                self._open_pulls_cache[slug] = (cleaned_etag, fresh_tuple)
            else:
                self._open_pulls_cache.pop(slug, None)

            open_pr_numbers: list[int] = []
            pr_heads: list[tuple[int, str]] = []
            latest_updated = ""
            for pr in fresh_tuple:
                pr_num = pr.get("number")
                if type(pr_num) is not int or pr_num <= 0:
                    continue
                open_pr_numbers.append(pr_num)
                pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
                if pr_head:
                    pr_heads.append((pr_num, pr_head))
                updated_at = str(pr.get("updated_at") or "")
                if updated_at > latest_updated:
                    latest_updated = updated_at
            if include_pr_number is not None and include_pr_number > 0:
                open_pr_numbers.append(include_pr_number)

            with self._checkpoint_lock:
                self._replace_repo_open_prs_locked(slug, open_pr_numbers)
                for pr_num, pr_head in pr_heads:
                    self._set_pr_head_locked(slug, pr_num, pr_head)
                if latest_updated > self._checkpoint.last_seen_updated_at.get(slug, ""):
                    self._checkpoint.last_seen_updated_at[slug] = latest_updated

            return fresh_tuple, False, etag

    def _collect_live_shared_head_peer_verdicts(
        self,
        slug: str,
        primary_pr_number: int,
        head_sha: str,
    ) -> tuple[list[GateVerdict], list[str]]:
        """Resolve ALL live open peer PRs sharing ``head_sha`` and evaluate each freshly.

        Uses ``GET /repos/{owner}/{repo}/commits/{head_sha}/pulls`` (O(1) live-fresh
        lookup requiring only ``pull_requests: read``) for normal unmerged feature
        commits. If GitHub returns any merged/closed PR or omits ``primary_pr_number``
        (which GitHub's ``/commits/{sha}/pulls`` endpoint does for commits already on
        the default branch), falls back to the authoritative open-PR inventory via
        ``_fetch_authoritative_open_pulls()`` so open PRs targeting release or
        maintenance branches are never omitted. Every discovered peer PR is fetched
        and revalidated live via ``get_pull_request``. Returns
        ``(peer_verdicts, incomplete_reasons)`` where any non-empty
        ``incomplete_reasons`` signals callers MUST withhold ``success`` (fail closed).
        """

        target_sha = head_sha.lower()
        try:
            associated_pulls = self._client.list_pulls_for_commit(slug, target_sha)
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError) as exc:
            return [], [f"peer_discovery: {_transient_error_label(exc)}"]

        peer_nums_set: set[int] = set()
        has_non_open_or_merged = False
        primary_seen_open = False
        for pr in associated_pulls:
            pr_num = pr.get("number")
            if type(pr_num) is not int or pr_num <= 0:
                continue
            pr_state = str(pr.get("state") or "").lower()
            if pr_state != "open" or bool(pr.get("merged_at")):
                has_non_open_or_merged = True
                continue
            pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
            if pr_head == target_sha:
                if pr_num == primary_pr_number:
                    primary_seen_open = True
                else:
                    peer_nums_set.add(pr_num)

        with self._get_repo_inventory_lock(slug):
            cached_entry = self._open_pulls_cache.get(slug)
            if cached_entry is not None:
                for pr in cached_entry[1]:
                    pr_num = pr.get("number")
                    if type(pr_num) is not int or pr_num <= 0 or pr_num == primary_pr_number:
                        continue
                    if str(pr.get("state") or "").lower() != "open":
                        continue
                    pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
                    if pr_head == target_sha:
                        peer_nums_set.add(pr_num)

        if has_non_open_or_merged or not primary_seen_open:
            try:
                live_pulls, _, _ = self._fetch_authoritative_open_pulls(
                    slug,
                    include_pr_number=primary_pr_number,
                )
            except _FATAL_AUTH_ERRORS:
                raise
            except (GitHubAPIError, GitHubAppAuthError) as exc:
                return [], [f"peer_discovery: {_transient_error_label(exc)}"]
            for pr in live_pulls:
                pr_num = pr.get("number")
                if type(pr_num) is not int or pr_num <= 0 or pr_num == primary_pr_number:
                    continue
                if str(pr.get("state") or "").lower() != "open":
                    continue
                pr_head = str((pr.get("head") or {}).get("sha") or "").lower()
                if pr_head == target_sha:
                    peer_nums_set.add(pr_num)

        peer_verdicts: list[GateVerdict] = []
        incomplete_peers: list[str] = []
        for peer_num in sorted(peer_nums_set):
            try:
                peer_pr = self._client.get_pull_request(slug, peer_num)
            except _FATAL_AUTH_ERRORS:
                raise
            except (GitHubAPIError, GitHubAppAuthError) as exc:
                incomplete_peers.append(f"#{peer_num}: {_transient_error_label(exc)}")
                continue
            if peer_pr is None:
                incomplete_peers.append(f"#{peer_num}: missing_snapshot")
                continue
            if str(peer_pr.get("state") or "").lower() != "open":
                self._forget_open_pr(slug, peer_num)
                continue
            self._remember_open_pr(slug, peer_num)
            live_peer_head = str((peer_pr.get("head") or {}).get("sha") or "").lower()
            if not live_peer_head:
                incomplete_peers.append(f"#{peer_num}: missing_head_sha")
                continue
            with self._checkpoint_lock:
                self._set_pr_head_locked(slug, peer_num, live_peer_head)
            if live_peer_head != target_sha:
                continue
            peer_verdict: GateVerdict | None = None
            peer_drifted = False
            for _peer_attempt in range(MAX_HEAD_RACE_RETRIES):
                peer_drifted = False
                peer_override_drifted = False
                try:
                    peer_snapshot = self._build_snapshot(slug, peer_pr)
                    confirmed_peer = self._client.get_pull_request(slug, peer_num)
                    if (
                        peer_snapshot.invalid_gate_override_reason is None
                        and self._gate_override_label
                        and peer_snapshot.owner_logins
                        and any(lbl.strip().lower() == self._gate_override_label for lbl in peer_snapshot.labels)
                    ):
                        peer_override_drifted = not has_exact_head_owner_gate_override(
                            self._client.list_issue_timeline(slug, peer_num),
                            labels=peer_snapshot.labels,
                            head_sha=peer_snapshot.head_sha,
                            owner_logins=peer_snapshot.owner_logins,
                            override_label=self._gate_override_label,
                            pr_author=peer_snapshot.author,
                            repo=peer_snapshot.repo,
                            allow_solo_org=_allow_solo_org(peer_snapshot.repo_policy, repo_owner_type=peer_snapshot.repo_owner_type),
                        )
                except _FATAL_AUTH_ERRORS:
                    raise
                except (GitHubAPIError, GitHubAppAuthError) as exc:
                    incomplete_peers.append(f"#{peer_num}: {_transient_error_label(exc)}")
                    peer_verdict = None
                    break
                if confirmed_peer is None:
                    incomplete_peers.append(f"#{peer_num}: missing_snapshot")
                    peer_verdict = None
                    break
                if str(confirmed_peer.get("state") or "").lower() != "open":
                    self._forget_open_pr(slug, peer_num)
                    peer_verdict = None
                    break
                confirmed_peer_head = str(
                    (confirmed_peer.get("head") or {}).get("sha") or ""
                ).lower()
                if not confirmed_peer_head:
                    incomplete_peers.append(f"#{peer_num}: missing_head_sha")
                    peer_verdict = None
                    break
                if confirmed_peer_head != target_sha:
                    with self._checkpoint_lock:
                        self._set_pr_head_locked(slug, peer_num, confirmed_peer_head)
                    peer_verdict = None
                    break
                if peer_override_drifted or _pr_metadata_fingerprint(confirmed_peer) != _pr_metadata_fingerprint(peer_pr):
                    peer_pr = confirmed_peer
                    peer_drifted = True
                    continue
                peer_verdict = self._evaluator(peer_snapshot)
                if peer_verdict.state == "success" and peer_verdict.reasons == ("p2_round_limit_graduated",):
                    peer_res = self._maybe_log_p2_cap_followup(peer_snapshot, confirmed_peer, verdict=peer_verdict, repo_mode="shadow", publish_context=None, snapshot_policy_gen=0, dry_run=True)
                    if isinstance(peer_res, tuple): peer_verdict = peer_res[1]  # noqa: E701
                break
            if peer_drifted:
                incomplete_peers.append(f"#{peer_num}: metadata_drifted")
                continue
            if peer_verdict is None:
                continue
            with self._checkpoint_lock:
                self._set_pr_verdict_locked(slug, peer_num, peer_verdict)
            peer_verdicts.append(peer_verdict)
        return peer_verdicts, incomplete_peers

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

    def close(self, *, flush_debounce: bool = True, timeout: float = 5.0) -> int:
        return 0 if self._webhook_debouncer is None else self._webhook_debouncer.close(flush=flush_debounce, timeout=timeout)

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
    def state_store(self) -> GateStateStore | None: return self._state_store  # noqa: E701
    def attach_state_store(self, state_store: GateStateStore | None) -> None:
        if state_store is not None and not isinstance(state_store, GateStateStore): raise TypeError("state_store must be a GateStateStore")  # noqa: E701
        with self._policy_lock: self._state_store = state_store  # noqa: E701
    def _clear_repo_etags(self, slug: str) -> None:
        prefix = f"/repos/{slug}/"
        if (etag_lock := getattr(self._client, "_etag_lock", None)) is not None and isinstance(etags := getattr(self._client, "_etags", None), dict):
            with etag_lock:
                for k in [k for k in etags if k.lower().startswith(prefix)]: etags.pop(k, None)  # noqa: E701
        with self._checkpoint_lock:
            for k in [k for k in self._checkpoint.etags if k.lower().startswith(prefix)]: self._checkpoint.etags.pop(k, None)  # noqa: E701
    def _is_policy_auto_read_enabled(self) -> bool: return bool(getattr(self._client, "allow_policy_auto_read", False) or getattr(self._client, "allow_private_policy_read", False))  # noqa: E701
    def _auto_read_privacy_ok(self, repo_private: bool | None) -> bool: return bool(getattr(self._client, "allow_private_policy_read", False)) or repo_private is False  # noqa: E701
    @staticmethod
    def _branch_tag(branch: str) -> str:
        return hashlib.sha256(f"v{policy_parity.POLICY_PROJECTION_VERSION}:{branch}".encode("utf-8")).hexdigest()[:24]
    @staticmethod
    def _auto_read_actor_tag(updated_by: object) -> tuple[bool, str]:
        a = str(updated_by or "")
        return (True, a.split(":", 1)[1] if ":" in a else "") if (a == "github_api_auto_read" or a.startswith("github_api_auto_read:")) else (False, "")
    def _is_auto_read_expired(self, cached_at: float | None) -> bool: return cached_at is None or (self._clock() - cached_at) >= self._policy_auto_read_ttl_seconds  # noqa: E701
    def _drop_mem_policy_locked(self, slug: str) -> None:
        self._repo_policies.pop(slug, None); self._policy_branches.pop(slug, None); self._policy_cached_at.pop(slug, None)  # noqa: E702
    def _evict_store_policy_locked(self, slug: str, *, auto_read_only: bool) -> Exception | None:
        if self._state_store is None: return None  # noqa: E701
        try:
            deleted = self._state_store.delete_repo_policy(slug, auto_read_only=auto_read_only)
            if auto_read_only and not deleted and (actor := self._state_store.get_repo_policy_actor(slug)) is not None and not self._auto_read_actor_tag(actor)[0]:
                self._drop_mem_policy_locked(slug); self._pinned_policy_repos.add(slug); self._policy_generations[slug] = self._policy_generations.get(slug, 0) + 1; self._clear_repo_etags(slug); self.invalidate_poll_freshness(slug)  # noqa: E702
            self._dirty_store_policy_repos.discard(slug); return None  # noqa: E702
        except (GateStateStoreError, sqlite3.Error) as exc:
            self._dirty_store_policy_repos.add(slug); return exc  # noqa: E702
    def _load_policy_from_store_locked(self, slug: str, *, fail_closed: bool, default_branch: str = "", repo_private: bool | None = None) -> policy_parity.RepoPolicy | None:
        if self._state_store is None: return None  # noqa: E701
        if slug in self._dirty_store_policy_repos:
            if self._evict_store_policy_locked(slug, auto_read_only=True) is not None: return policy_parity.RepoPolicy(policy_error="repo_policy_invalid") if fail_closed else None  # noqa: E701
            if slug not in self._pinned_policy_repos: return None  # noqa: E701
            self._dirty_store_policy_repos.discard(slug)
        try: stored = self._state_store.get_repo_policy(slug)  # noqa: E701
        except (GateStateStoreError, sqlite3.Error):
            if self._is_policy_auto_read_enabled() and slug not in self._pinned_policy_repos:
                try:
                    if self._state_store.delete_repo_policy(slug, auto_read_only=True): return None  # noqa: E701
                except (GateStateStoreError, sqlite3.Error): pass  # noqa: E701
            return policy_parity.RepoPolicy(policy_error="repo_policy_invalid") if fail_closed else None
        if stored is None: return None  # noqa: E701
        is_auto, stored_tag = self._auto_read_actor_tag(stored.get("updated_by"))
        if is_auto:
            if slug in self._pinned_policy_repos or not self._is_policy_auto_read_enabled() or not self._auto_read_privacy_ok(repo_private): return None  # noqa: E701
            if self._is_auto_read_expired(float(stored["updated_at"])) or (default_branch and stored_tag != self._branch_tag(default_branch)):
                self._evict_store_policy_locked(slug, auto_read_only=True); return None  # noqa: E702
        parsed = policy_parity.parse_repo_policy_projection(stored["policy"])
        if parsed.policy_error is not None:
            if is_auto and self._is_policy_auto_read_enabled():
                self._evict_store_policy_locked(slug, auto_read_only=True); return None  # noqa: E702
            return parsed if fail_closed else None
        self._repo_policies[slug] = parsed
        if not is_auto: self._pinned_policy_repos.add(slug)  # noqa: E701
        else: self._policy_branches[slug], self._policy_cached_at[slug] = stored_tag, float(stored["updated_at"])  # noqa: E701
        return parsed
    def get_repo_policy(self, repo: str) -> policy_parity.RepoPolicy | None:
        slug, known_meta = normalize_repo_slug(repo), getattr(self._client, "_known_repo_meta", None)
        repo_private = known_meta(slug)[1] if callable(known_meta) else None
        with self._policy_lock:
            if slug in self._repo_policies: return None if (slug not in self._pinned_policy_repos and not self._auto_read_privacy_ok(repo_private)) else self._repo_policies[slug]  # noqa: E701
            return self._load_policy_from_store_locked(slug, fail_closed=False, repo_private=repo_private)
    def set_repo_policy(self, repo: str, policy: policy_parity.RepoPolicy) -> None:
        if not isinstance(policy, policy_parity.RepoPolicy) or policy.policy_error is not None: raise ValueError("policy must be a valid RepoPolicy without policy_error")  # noqa: E701
        slug = self._client.allowlist.assert_allowed(repo)
        with self._policy_lock:
            try: row = self._state_store.get_repo_policy(slug) if self._state_store is not None else None  # noqa: E701
            except (GateStateStoreError, sqlite3.Error): row = None  # noqa: E701
            if row is not None and (info := self._auto_read_actor_tag(row.get("updated_by")))[0] and policy_parity.parse_repo_policy_projection(row["policy"]) == policy:
                if slug in self._pinned_policy_repos or not self._is_policy_auto_read_enabled() or self._is_auto_read_expired(float(row["updated_at"])): return  # noqa: E701
                self._repo_policies[slug], self._policy_branches[slug], self._policy_cached_at[slug] = policy, info[1], float(row["updated_at"])
                self._pinned_policy_repos.discard(slug)
            else:
                self._drop_mem_policy_locked(slug); self._repo_policies[slug] = policy; self._pinned_policy_repos.add(slug)  # noqa: E702
            self._policy_generations[slug] = self._policy_generations.get(slug, 0) + 1; self._dirty_store_policy_repos.discard(slug)  # noqa: E702
            self._clear_repo_etags(slug); self.invalidate_poll_freshness(slug)  # noqa: E702
    def invalidate_repo_policy(self, repo: str, *, auto_read_only: bool = False) -> bool:
        slug = self._client.allowlist.assert_allowed(repo)
        with self._policy_lock:
            if auto_read_only and (not self._is_policy_auto_read_enabled() or slug in self._pinned_policy_repos): return False  # noqa: E701
            store_err = self._evict_store_policy_locked(slug, auto_read_only=auto_read_only)
            if auto_read_only and slug in self._pinned_policy_repos: return False  # noqa: E701
            self._drop_mem_policy_locked(slug)
            if not auto_read_only: self._pinned_policy_repos.discard(slug)  # noqa: E701
            self._policy_generations[slug] = self._policy_generations.get(slug, 0) + 1
            self._clear_repo_etags(slug); self.invalidate_poll_freshness(slug)  # noqa: E702
        if store_err is not None: raise store_err  # noqa: E701
        return True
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
        pr_number = int(pr_payload["number"])
        head_obj = pr_payload.get("head") or {}
        base_obj = pr_payload.get("base") or {}
        repo_obj = base_obj.get("repo") or {}
        raw_repo_id = repo_obj.get("id")
        repo_id = raw_repo_id if type(raw_repo_id) is int and raw_repo_id > 0 else None
        default_branch = str(repo_obj.get("default_branch") or "")
        raw_repo_private = repo_obj.get("private")
        repo_private = raw_repo_private if type(raw_repo_private) is bool else None
        owner_obj = repo_obj.get("owner") if isinstance(repo_obj, Mapping) else None
        owner_login = str(owner_obj.get("login") or "").strip().lower() if isinstance(owner_obj, Mapping) else ""
        slug_owner = slug.split("/", 1)[0].lower() if "/" in slug else ""
        repo_owner_type = (
            str(owner_obj.get("type") or "").strip().lower()
            if isinstance(owner_obj, Mapping) and bool(slug_owner) and owner_login == slug_owner
            else ""
        )
        head_sha = str(head_obj.get("sha") or "").lower()
        labels = tuple(
            str(item.get("name") or "")
            for item in (pr_payload.get("labels") or [])
            if isinstance(item, Mapping) and item.get("name")
        )
        pr_author = str((pr_payload.get("user") or {}).get("login") or "")
        trusted_app_slugs_l, trusted_creators_l = validate_trusted_audit_identities(trusted_audit_app_slugs=self._trusted_audit_app_slugs, trusted_audit_creators=self._trusted_audit_creators)
        is_trusted_cr = (lambda r: _is_trusted_audit_check_run(r, pr_author=pr_author.strip().lower(), trusted_creators_lower=trusted_creators_l, trusted_app_slugs_lower=trusted_app_slugs_l)) if trusted_app_slugs_l else None
        check_runs, _ = policy_parity._expand_cross_pr_audit_check_runs(self._client, slug, head_sha, self._client.list_check_runs(slug, head_sha), pr_number=pr_number, is_trusted_check_run=is_trusted_cr, norm_lane=_normalize_audit_product_lane, raise_on_error=True)
        commit_statuses = tuple(self._client.list_commit_statuses(slug, head_sha))

        changed_files: tuple[ChangedFileMetadata, ...] | None = None
        changed_files_incomplete = False
        declared_changed_files = _as_non_negative_int(pr_payload.get("changed_files"))
        if self._fetch_files_metadata:
            raw_files = self._client.list_pull_files_metadata(slug, pr_number)
            parsed_files: list[ChangedFileMetadata] = []
            for item in raw_files:
                if not isinstance(item, Mapping) or not item.get("filename"):
                    continue
                additions = item.get("additions")
                deletions = item.get("deletions")
                has_counts = _as_non_negative_int(additions) is not None and _as_non_negative_int(deletions) is not None
                raw_prev = item.get("previous_filename")
                previous_filename = raw_prev if isinstance(raw_prev, str) else ("" if raw_prev is not None else None)
                parsed_files.append(
                    ChangedFileMetadata(
                        filename=str(item["filename"]),
                        status=str(item.get("status") or "modified").strip().lower(),
                        additions=additions if type(additions) is int and additions >= 0 else 0,
                        deletions=deletions if type(deletions) is int and deletions >= 0 else 0,
                        previous_filename=previous_filename,
                        has_line_counts=has_counts,
                    )
                )
            # Fail closed when PR changed_files count is missing/invalid, exceeds GitHub's
            # 3,000-file API cap, or does not match the fetched changed-file inventory exactly.
            if (
                declared_changed_files is None
                or declared_changed_files > GITHUB_PULL_FILES_API_CAP
                or len(parsed_files) != declared_changed_files
            ):
                changed_files = None
                changed_files_incomplete = True
            else:
                changed_files = tuple(parsed_files)

        comments: tuple[Mapping[str, Any], ...] = ()
        if self._fetch_comments_metadata:
            comments = tuple(self._client.list_issue_comments(slug, pr_number))

        publication_runs: dict[int, Mapping[str, Any]] = {}
        if self._client.actions_read_enabled and comments and repo_id is not None:
            # GitHub returns issue comments oldest-first; collect parsed publication
            # candidates and prioritize the most recent distinct workflow run_ids first
            # before applying the bounded per-PR fetch cap.
            pub_candidates: list[tuple[tuple[int, int, int], int]] = []
            for idx in range(len(comments) - 1, -1, -1):
                comment = comments[idx]
                author = str(((comment.get("user") or {}).get("login")) or "").strip().lower()
                if author != "github-actions[bot]":
                    continue
                parsed = _parse_publication_comment_binding(
                    comment,
                    repo_id=repo_id,
                    pr_number=pr_number,
                    head_sha=head_sha,
                )
                if parsed is None:
                    continue
                marker, run_id, comment_id, _wf_sha = parsed
                created_at = marker.get("created_at") if type(marker.get("created_at")) is int else 0
                pub_candidates.append(((created_at, comment_id, idx), run_id))

            pub_candidates.sort(key=lambda item: item[0], reverse=True)
            seen_run_ids: set[int] = set()
            for _sort_key, run_id in pub_candidates:
                if run_id in seen_run_ids or len(seen_run_ids) >= _MAX_PUBLICATION_RUNS_PER_PR:
                    continue
                seen_run_ids.add(run_id)
                try:
                    publication_runs[run_id] = self._client.get_publication_workflow_run(
                        slug, run_id
                    )
                except GitHubAPIError as exc:
                    if exc.status == 404:
                        continue
                    raise

        verified_check_workflows: dict[tuple[int, int], str] = {}
        verified_housekeeping_passing_workflows: dict[int, int | None] = {}
        verified_non_housekeeping_workflows: dict[int, int | None] = {}
        base_branch, pr_created_at = str(base_obj.get("ref") or "").strip(), str(pr_payload.get("created_at") or "").strip()
        pr_head_ref = str(head_obj.get("ref") or "").strip()
        pr_head_repo = head_obj.get("repo")
        pr_head_repo_ok = isinstance(pr_head_repo, Mapping) and pr_head_repo.get("id") == repo_id
        commit_pulls_cache: list[Sequence[Mapping[str, Any]] | None] = []
        hk_timeline_cache: list[Sequence[Mapping[str, Any]] | None] = []
        if self._client.actions_read_enabled and repo_id is not None:
            hk_run_priority: dict[int, int] = {}
            for run in check_runs:
                run_sha = str(run.get("head_sha") or "").strip().lower()
                if run_sha and run_sha != head_sha:
                    continue
                app_obj = run.get("app")
                if not isinstance(app_obj, Mapping) or str(app_obj.get("slug") or "").strip().lower() != "github-actions":
                    continue
                if _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(str(run.get("name") or "").strip().lower()) is None:
                    continue
                rid = _extract_actions_run_id(run, slug)
                if rid is None:
                    continue
                suite_obj = run.get("check_suite")
                raw_run_suite = suite_obj.get("id") if isinstance(suite_obj, Mapping) else None
                run_st = str(run.get("status") or "").lower()
                run_conc = str(run.get("conclusion") or "").lower()
                is_passing = run_st == "completed" and run_conc in PASSING_CHECK_CONCLUSIONS
                if not is_passing and (type(raw_run_suite) is not int or raw_run_suite <= 0):
                    continue
                prio = (
                    2
                    if is_passing
                    else (
                        0
                        if run_st == "completed" and run_conc in FAILING_CHECK_CONCLUSIONS
                        else 1
                    )
                )
                if rid not in hk_run_priority or prio < hk_run_priority[rid]:
                    hk_run_priority[rid] = prio
            # Prioritize failing/cancelled, then pending, then passing runs (newest-first per tier)
            # so >5 newer passing runs cannot starve verification of older non-passing runs.
            hk_run_ids = sorted(hk_run_priority, key=lambda rid: (hk_run_priority[rid], -rid))
            resolved_lookups = 0
            http_lookups = 0
            now_wf_ts = self._clock()
            initial_rl = self._client.last_rate_limit
            initial_remaining = (
                initial_rl.remaining if initial_rl is not None and initial_rl.remaining is not None else None
            )
            for rid in hk_run_ids:
                wf: Mapping[str, Any] | None = publication_runs.get(rid)
                cached = wf is not None
                if not cached:
                    with self._workflow_meta_lock:
                        entry = self._workflow_meta_cache.get((slug, rid))
                        if entry is not None:
                            cached_wf, expires_at = entry
                            if expires_at is not None and now_wf_ts >= expires_at:
                                self._workflow_meta_cache.pop((slug, rid), None)
                            else:
                                wf = cached_wf
                                self._workflow_meta_cache.move_to_end((slug, rid))
                                cached = True
                if not cached:
                    if (
                        resolved_lookups >= _MAX_PUBLICATION_RUNS_PER_PR
                        or http_lookups >= _MAX_PUBLICATION_RUNS_PER_PR * 2
                        or not self._has_housekeeping_lookup_headroom(
                            http_lookups, initial_remaining=initial_remaining
                        )
                    ):
                        continue
                    http_lookups += 1
                    try:
                        wf = self._client.get_workflow_run(slug, rid)
                    except _FATAL_AUTH_ERRORS:
                        raise
                    except (GitHubAPIError, GitHubAppAuthError) as exc:
                        if isinstance(exc, GitHubAPIError) and exc.status == 404:
                            with self._workflow_meta_lock:
                                self._workflow_meta_cache[(slug, rid)] = (
                                    None,
                                    self._clock() + _WORKFLOW_META_404_TTL_SECONDS,
                                )
                                self._workflow_meta_cache.move_to_end((slug, rid))
                                while len(self._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                                    self._workflow_meta_cache.popitem(last=False)
                        continue
                    resolved_lookups += 1
                    with self._workflow_meta_lock:
                        self._workflow_meta_cache[(slug, rid)] = (wf, None)
                        self._workflow_meta_cache.move_to_end((slug, rid))
                        while len(self._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                            self._workflow_meta_cache.popitem(last=False)
                if wf is None or wf.get("id") != rid:
                    continue
                wf_repo = wf.get("repository")
                wf_repo_ok = isinstance(wf_repo, Mapping) and (
                    str(wf_repo.get("full_name") or "").lower() == slug
                    and wf_repo.get("id") == repo_id
                )
                wf_path = str(wf.get("path") or "").strip()
                wf_head_sha = str(wf.get("head_sha") or "").strip().lower()
                raw_wf_suite = wf.get("check_suite_id")
                wf_suite_id = raw_wf_suite if type(raw_wf_suite) is int and raw_wf_suite > 0 else None
                if not wf_repo_ok or not wf_path:
                    continue
                if _INTERNAL_HOUSEKEEPING_WORKFLOW_RE.fullmatch(wf_path.lower()) is None:
                    verified_non_housekeeping_workflows[rid] = wf_suite_id
                    continue
                # Verified Code Mower housekeeping workflow: exclude passing checks from affirmative CI.
                verified_housekeeping_passing_workflows[rid] = wf_suite_id
                wf_event = str(wf.get("event") or "").strip().lower()
                event_ok = wf_event == "pull_request_target" or (wf_event == "pull_request" and _PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE.fullmatch(wf_path.lower()) is not None and isinstance(wf.get("head_repository"), Mapping) and wf["head_repository"].get("id") == repo_id and changed_files is not None and not changed_files_incomplete and not any(e.filename.strip().lower() == wf_path.lower() or (e.previous_filename or "").strip().lower() == wf_path.lower() for e in changed_files))
                # Only default-branch pull_request_target runs with a positive check_suite_id bound
                # to this exact PR/HEAD can suppress pending/failing housekeeping check runs.
                if (
                    wf_suite_id is None
                    or wf_head_sha != head_sha
                    or not default_branch
                    or base_branch != default_branch
                    or not event_ok
                ):
                    continue
                wf_prs = wf.get("pull_requests")

                def _prt_base_ok(entry: Any) -> bool:
                    if not isinstance(entry, Mapping):
                        return False
                    b = entry.get("base")
                    br = b.get("repo") if isinstance(b, Mapping) else None
                    return (
                        isinstance(b, Mapping)
                        and isinstance(br, Mapping)
                        and str(b.get("ref") or "").strip() == default_branch
                        and br.get("id") == repo_id
                    )

                wf_head_branch, wf_head_repo = str(wf.get("head_branch") or "").strip(), wf.get("head_repository")
                empty_prt_meta_ok = wf_event == "pull_request_target" and isinstance(wf_prs, list) and not wf_prs and pr_head_repo_ok and bool(pr_head_ref) and wf_head_branch == pr_head_ref and isinstance(wf_head_repo, Mapping) and wf_head_repo.get("id") == repo_id
                if empty_prt_meta_ok:
                    if not commit_pulls_cache:
                        http_lookups += int(can_pull := self._has_housekeeping_lookup_headroom(http_lookups, initial_remaining=initial_remaining))
                        commit_pulls_cache.append(policy_parity._safe_api(self._client.list_pulls_for_commit, slug, head_sha) if can_pull else None)
                    if commit_pulls_cache[0] and not hk_timeline_cache:
                        http_lookups += int(can_tl := self._has_housekeeping_lookup_headroom(http_lookups, initial_remaining=initial_remaining))
                        hk_timeline_cache.append(policy_parity._safe_api(self._client.list_issue_timeline, slug, pr_number) if can_tl else None)
                    hk_bc = "__unknown__" if (not hk_timeline_cache or hk_timeline_cache[0] is None) else policy_parity.latest_base_change_timestamp(hk_timeline_cache[0])
                    ep = commit_pulls_cache[0]
                    source_ok = isinstance(ep, list) and len(ep) == 1 and _prt_base_ok(ep[0]) and ep[0].get("number") == pr_number and isinstance(ep[0].get("head"), Mapping) and str(ep[0]["head"].get("sha") or "").strip().lower() == head_sha and policy_parity._wf_not_before_pr(wf.get("created_at"), pr_created_at) and policy_parity._after_base_change({"created_at": str(wf.get("created_at") or "")}, hk_bc)
                else:
                    source_ok = (
                        isinstance(wf_prs, list)
                        and bool(wf_prs)
                        and all(_prt_base_ok(entry) for entry in wf_prs)
                        and any(
                            entry.get("number") == pr_number
                            and isinstance(entry.get("head"), Mapping)
                            and str(entry["head"].get("sha") or "").strip().lower() == head_sha
                            for entry in wf_prs
                        )
                    )
                if source_ok:
                    verified_check_workflows[(rid, wf_suite_id)] = wf_path

        base_sha = str(base_obj.get("sha") or "").strip().lower()
        repo_policy = self._resolve_repo_policy(slug, default_branch, repo_private=repo_private)
        eff_owners = policy_parity.merge_decision_authorities(self._owner_logins, repo_policy.owner_logins if repo_policy is not None else ())
        eff_auth = self._decision_authorities if self._decision_authorities_override else (policy_parity.merge_decision_authorities(policy_parity.cm_decisions.decision_authorities_from_env(raw_ov)) if (raw_ov := os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip()) else policy_parity.merge_decision_authorities(repo_policy.decision_authorities if repo_policy is not None else (), self._decision_authorities, eff_owners))
        base_touched, hist_wf_runs = (None if (changed_files is None or changed_files_incomplete) else frozenset(p.strip().lower() for e in changed_files for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if p.strip())), {}

        hist_commit_pulls, hist_lookups = {}, [0]

        def _verify_hist_hk(run_obj: Mapping[str, Any], target_sha: str, touched: frozenset[str] | None) -> tuple[str | None, bool, bool]:
            if repo_id is None or (rid := _extract_actions_run_id(run_obj, slug)) is None:
                return None, False, False
            sid = run_obj["check_suite"].get("id") if isinstance(run_obj.get("check_suite"), Mapping) else None
            wf = publication_runs[rid] if rid in publication_runs else (hist_wf_runs[rid] if rid in hist_wf_runs else (hist_wf_runs.setdefault(rid, self._fetch_cached_workflow_run(slug, rid, publication_runs)) if len(hist_wf_runs) < 48 else None))
            if wf is None or wf.get("id") != rid:
                return None, False, False
            is_empty_prt = str(wf.get("event") or "").strip().lower() == "pull_request_target" and isinstance(wf.get("pull_requests"), list) and not wf.get("pull_requests")
            if is_empty_prt and target_sha not in hist_commit_pulls:
                can_pull = self._has_housekeeping_lookup_headroom(hist_lookups[0], initial_remaining=None)
                hist_lookups[0] += int(can_pull)
                hist_commit_pulls[target_sha] = policy_parity._safe_api(self._client.list_pulls_for_commit, slug, target_sha) if can_pull else None
            cp = hist_commit_pulls.get(target_sha) if is_empty_prt else None
            if is_empty_prt and cp and not hk_timeline_cache:
                can_tl = self._has_housekeeping_lookup_headroom(hist_lookups[0], initial_remaining=None)
                hist_lookups[0] += int(can_tl)
                hk_timeline_cache.append(policy_parity._safe_api(self._client.list_issue_timeline, slug, pr_number) if can_tl else None)
            hk_bc = ("__unknown__" if (not hk_timeline_cache or hk_timeline_cache[0] is None) else policy_parity.latest_base_change_timestamp(hk_timeline_cache[0])) if is_empty_prt else ""
            return policy_parity.classify_housekeeping_workflow(wf, slug=slug, repo_id=repo_id, pr_number=pr_number, target_sha=target_sha, default_branch=default_branch, base_branch=base_branch, run_suite_id=sid if type(sid) is int and sid > 0 else None, touched_paths=touched, hk_wf_re=_INTERNAL_HOUSEKEEPING_WORKFLOW_RE, pr_hk_wf_re=_PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE, head_ref=pr_head_ref if pr_head_repo_ok else "", commit_pulls=cp, latest_base_change_at=hk_bc, pr_created_at=pr_created_at)

        owner_approved = False
        owner_changes_requested = False
        invalid_gate_override_reason: str | None = None
        if eff_owners:
            reviews = self._client.list_pull_reviews(slug, pr_number)
            owner_approved = has_exact_head_owner_approval(
                reviews,
                head_sha=head_sha,
                owner_logins=eff_owners,
            )
            owner_changes_requested = _has_owner_changes_requested(reviews, owner_logins=eff_owners)
        ci_cr = [r for r in check_runs if not ((rs := str(r.get("head_sha") or "").strip().lower()) and rs != head_sha) and not _is_internal_code_mower_check(str(r.get("name") or "").strip(), app_slug=(str(r["app"].get("slug") or "") if isinstance(r.get("app"), Mapping) else None), is_check_run=True, verified_workflow_path=(verified_check_workflows.get((rid, sid)) if (rid := _extract_actions_run_id(r, slug)) is not None and isinstance(cs := r.get("check_suite"), Mapping) and type(sid := cs.get("id")) is int else None))]
        ci_st: dict[str, str] = {}
        for st in commit_statuses:
            if (sctx := str(st.get("context") or "").strip()) and sctx not in ci_st and not _is_internal_code_mower_check(sctx, is_check_run=False): ci_st[sctx] = str(st.get("state") or "").lower()  # noqa: E701
        head_ci_ok = all(str(r.get("status") or "").lower() == "completed" and str(r.get("conclusion") or "").lower() in PASSING_CHECK_CONCLUSIONS for r in ci_cr) and all(s == "success" for s in ci_st.values()) and (any(str(r.get("conclusion") or "").lower() == "success" for r in ci_cr) or any(s == "success" for s in ci_st.values()))
        can_collect_p2 = bool(head_ci_ok and repo_policy is not None and repo_policy.p2_round_limit is not None and repo_policy.p2_round_limit <= 48 and (repo_private is False or self._p2_diff_provider is not None))
        has_dec_c = bool(eff_auth and any(policy_parity.cm_decisions.decision_comment_is_trusted(c, authorities=eff_auth) and policy_parity.cm_decisions.DECISION_MARKER_RE.search(str(c.get("body") or "")) for c in comments if isinstance(c, Mapping)))
        head_cr_map = policy_parity._latest_trusted_check_runs(check_runs, target_sha=head_sha, is_trusted_check_run=is_trusted_cr, norm_lane=_normalize_audit_product_lane, expected_pr_number=pr_number) if (can_collect_p2 and is_trusted_cr is not None) else {}
        _is_p2_cr = lambda ln, r: (rows := policy_parity.parse_check_run_findings(r, expected_lane=ln, expected_pr_number=pr_number, norm_lane=_normalize_audit_product_lane)) is not None and (c := policy_parity._p2_counts_from_rows(rows))[:2] == (0, 0) and c[2] > 0  # noqa: E731
        _is_hard_cr = lambda ln, r: not (str(r.get("status") or "").lower() == "completed" and str(r.get("conclusion") or "").lower() == "success") and not _is_p2_cr(ln, r)  # noqa: E731
        latest_pub_v, st_by_ctx = {}, {}
        for st in (commit_statuses if can_collect_p2 else ()):
            if (sctx := str(st.get("context") or "").strip()).startswith(AUDIT_STATUS_PREFIX) and sctx not in st_by_ctx and _is_trusted_audit_status(st, pr_author=pr_author.strip().lower(), trusted_creators_lower=trusted_creators_l, trusted_app_slugs_lower=trusted_app_slugs_l): st_by_ctx[sctx] = str(st.get("state") or "").lower()  # noqa: E701
        if can_collect_p2 and self._client.actions_read_enabled and repo_id is not None:
            pub_snap = PullRequestSnapshot(repo=slug, repo_id=repo_id, pr_number=pr_number, head_sha=head_sha, state="open", draft=False, author=pr_author, labels=(), head_ref="", base_ref=base_branch, updated_at="", default_branch=default_branch, publication_runs=publication_runs, actions_read_enabled=True, repo_private=repo_private)
            for c_idx, c in enumerate(comments):
                if isinstance(c, Mapping) and str(((c.get("user") or {}).get("login")) or "").strip().lower() == "github-actions[bot]" and (pb := _parse_publication_comment_binding(c, repo_id=repo_id, pr_number=pr_number, head_sha=head_sha)) is not None and (pln := _normalize_audit_product_lane(str(pb[0].get("lane") or ""))) and (pv := str(pb[0].get("verdict") or "").strip().upper()) in {"PASS", "BLOCKED"} and _is_publication_comment_attested(pub_snap, body=(pbody := str(c.get("body") or "")), run_id=pb[1], comment_id=pb[2]):
                    psk, pf = (pb[0].get("created_at") if type(pb[0].get("created_at")) is int else 0, pb[2], c_idx), policy_parity.extract_p2_round_findings(pb[0], body=pbody)
                    if pln not in latest_pub_v or psk >= latest_pub_v[pln][0]: latest_pub_v[pln] = (psk, pv, pf[:2] == (0, 0) and pf[2] > 0)  # noqa: E701
        hard_blk = any(s != "success" for s in st_by_ctx.values()) or (not has_dec_c and (any(_is_hard_cr(ln, r) for (_s, ln), (_k, r) in head_cr_map.items()) or any(v == "BLOCKED" and not p2_only for _k, v, p2_only in latest_pub_v.values())))
        has_blocked_cr, has_blocked_pub_c = bool(head_cr_map and not hard_blk and any(_is_p2_cr(ln, r) for (_s, ln), (_k, r) in head_cr_map.items())), bool(not hard_blk and any(v == "BLOCKED" and p2_only for _k, v, p2_only in latest_pub_v.values()))
        timeline: Sequence[Mapping[str, Any]] = ()
        if self._gate_override_label and any(lbl.strip().lower() == self._gate_override_label for lbl in labels):
            if not eff_owners:
                invalid_gate_override_reason = "gate_override_owner_unconfigured"
            else:
                timeline = self._client.list_issue_timeline(slug, pr_number)
                if has_exact_head_owner_gate_override(timeline, labels=labels, head_sha=head_sha, owner_logins=eff_owners, override_label=self._gate_override_label, pr_author=pr_author, repo=slug, allow_solo_org=_allow_solo_org(repo_policy, repo_owner_type=repo_owner_type)):
                    if not owner_changes_requested:
                        owner_approved = True
                else:
                    invalid_gate_override_reason = "gate_override_invalid_or_stale"
        elif has_blocked_cr or has_blocked_pub_c or has_dec_c or any(str(((c.get("user") or {}).get("login")) or "").strip().lower() in {a for raw in (*self._trusted_audit_creators, getattr(self._client, "status_creator_login", None) or "", *eff_owners) if (a := str(raw).strip().lower()) and a not in policy_parity._FORBIDDEN_GRAD_AUTHORS} and policy_parity.p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX in str(c.get("body") or "") for c in comments if isinstance(c, Mapping)):
            timeline = self._client.list_issue_timeline(slug, pr_number)
        latest_base_change_at = policy_parity.latest_base_change_timestamp(timeline)
        if (has_blocked_cr or has_blocked_pub_c) and has_dec_c:
            head_decs = policy_parity.collect_trusted_decisions(comments, authorities=eff_auth, owner_authorities=eff_owners, head_sha=head_sha, pr_author=pr_author, base_ref=base_branch, base_sha=base_sha, latest_base_change_at=latest_base_change_at, allow_solo_owner_self=_has_recognized_agent_builder_provenance(labels), repo_owner=slug.split("/", 1)[0].lower() if "/" in slug else "", allow_solo_org=_allow_solo_org(repo_policy, repo_owner_type=repo_owner_type))[0]
            if any(_is_hard_cr(ln, r) and not policy_parity.is_blocked_check_run_waived(r, lane=ln, pr_number=pr_number, head_sha=head_sha, decision_records=head_decs, norm_lane=_normalize_audit_product_lane, latest_base_change_at=latest_base_change_at) for (_s, ln), (_k, r) in head_cr_map.items()): has_blocked_cr = has_blocked_pub_c = False  # noqa: E701
            elif has_blocked_cr: has_blocked_cr = any(_is_p2_cr(ln, r) and not policy_parity.is_blocked_check_run_waived(r, lane=ln, pr_number=pr_number, head_sha=head_sha, decision_records=head_decs, norm_lane=_normalize_audit_product_lane, latest_base_change_at=latest_base_change_at) for (_s, ln), (_k, r) in head_cr_map.items())  # noqa: E701
        p2_historical_check_runs: tuple[Mapping[str, Any], ...] = ()
        if is_trusted_cr is not None and (has_blocked_cr or has_blocked_pub_c):
            p2_round_diffs, p2_round_ci_passed, p2_historical_check_runs = policy_parity.collect_check_run_p2_history_evidence(self._client, slug, pr_number=pr_number, head_sha=head_sha, base_branch=base_branch, repo_private=repo_private, labels=labels, check_runs=check_runs, timeline=timeline, repo_policy=repo_policy, is_trusted_check_run=is_trusted_cr, is_internal_check=_is_internal_code_mower_check, housekeeping_re=_INTERNAL_HOUSEKEEPING_CHECK_RE, passing_conclusions=PASSING_CHECK_CONCLUSIONS, norm_builder=_normalize_audit_lane, norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES, verify_hk=_verify_hist_hk if self._client.actions_read_enabled else None, base_touched_paths=base_touched, diff_provider=self._p2_diff_provider, latest_base_change_at=latest_base_change_at, comments=comments, publication_runs=publication_runs, repo_id=repo_id, default_branch=default_branch, parse_binding=_parse_publication_comment_binding, is_trusted_audit_status=lambda st: _is_trusted_audit_status(st, pr_author=pr_author.strip().lower(), trusted_creators_lower=trusted_creators_l, trusted_app_slugs_lower=trusted_app_slugs_l), current_ci_passed=head_ci_ok)
        else:
            p2_round_diffs, p2_round_ci_passed = policy_parity.collect_p2_history_evidence(self._client, slug, repo_id=repo_id, pr_number=pr_number, head_sha=head_sha, default_branch=default_branch, base_branch=base_branch, repo_private=repo_private, labels=labels, comments=comments, publication_runs=publication_runs, repo_policy=repo_policy, parse_binding=_parse_publication_comment_binding, is_internal_check=_is_internal_code_mower_check, housekeeping_re=_INTERNAL_HOUSEKEEPING_CHECK_RE, passing_conclusions=PASSING_CHECK_CONCLUSIONS, norm_builder=_normalize_audit_lane, norm_product=_normalize_audit_product_lane, recognized_builders=RECOGNIZED_BUILDER_LANES, verify_hk=_verify_hist_hk, base_touched_paths=base_touched, diff_provider=self._p2_diff_provider, latest_base_change_at=latest_base_change_at)

        additions = _as_non_negative_int(pr_payload.get("additions"))
        deletions = _as_non_negative_int(pr_payload.get("deletions"))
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
            default_branch=default_branch,
            changed_files=changed_files,
            changed_files_incomplete=changed_files_incomplete,
            check_runs=check_runs,
            commit_statuses=commit_statuses,
            comments=comments,
            publication_runs=publication_runs,
            actions_read_enabled=self._client.actions_read_enabled,
            owner_approved=owner_approved,
            reviews=tuple(reviews) if eff_owners else None,
            invalid_gate_override_reason=invalid_gate_override_reason,
            gate_override_label=self._gate_override_label,
            verified_check_workflows=verified_check_workflows,
            verified_housekeeping_passing_workflows=verified_housekeeping_passing_workflows,
            verified_non_housekeeping_workflows=verified_non_housekeeping_workflows,
            repo_private=repo_private,
            repo_owner_type=repo_owner_type,
            additions=additions, deletions=deletions, changed_files_count=declared_changed_files,
            pr_changed_lines=additions + deletions if additions is not None and deletions is not None else None,
            pr_changed_files=declared_changed_files,
            repo_policy=repo_policy, decision_authorities=eff_auth, decision_authorities_override=self._decision_authorities_override, owner_logins=eff_owners, owner_changes_requested=owner_changes_requested,
            base_sha=base_sha, latest_base_change_at=latest_base_change_at, app_bot_login=getattr(self._client, "status_creator_login", None) or "", p2_round_diffs=p2_round_diffs, p2_round_ci_passed=p2_round_ci_passed, p2_historical_check_runs=p2_historical_check_runs,
        )

    def _fetch_cached_workflow_run(self, slug: str, rid: int, pub_runs: Mapping[int, Mapping[str, Any]]) -> Mapping[str, Any] | None:
        if (wf := pub_runs.get(rid)) is not None:
            return wf
        with self._workflow_meta_lock:
            if (ent := self._workflow_meta_cache.get((slug, rid))) is not None and (ent[1] is None or self._clock() < ent[1]):
                return ent[0]
        if (wf := policy_parity._safe_api(self._client.get_workflow_run, slug, rid)) is not None:
            with self._workflow_meta_lock:
                self._workflow_meta_cache[(slug, rid)] = (wf, None)
                self._workflow_meta_cache.move_to_end((slug, rid))
                if len(self._workflow_meta_cache) > _MAX_WORKFLOW_META_CACHE_ENTRIES:
                    self._workflow_meta_cache.popitem(last=False)
        return wf
    def _effective_publish_context(self, slug: str, publish_context: str | None, repo_policy: policy_parity.RepoPolicy | None) -> str | None:
        return (self._shadow_status_context if (self._shadow_status_context and ((rc := getattr(self._client, "_repo_status_contexts", None)) is None or rc.get(slug) == self._shadow_status_context)) else None) if (publish_context == GATE_STATUS_CONTEXT and repo_policy is not None and repo_policy.policy_error is None and repo_policy.gate_publisher_explicit and repo_policy.gate_publisher != "cloud_app") else publish_context

    def _resolve_repo_policy(self, slug: str, default_branch: str | None = None, *, repo_private: bool | None = None, halt_on_unauthorized: bool = True, allow_retry: bool = True) -> policy_parity.RepoPolicy | None:
        slug, known_meta = normalize_repo_slug(slug), getattr(self._client, "_known_repo_meta", None)
        branch = str(default_branch or "").strip() or (known_meta(slug)[0] if callable(known_meta) else "") or ""
        branch_tag = self._branch_tag(branch) if branch else ""
        for _attempt in range(2):
            with self._policy_lock:
                if slug in self._repo_policies:
                    if slug in self._pinned_policy_repos: return self._repo_policies[slug]  # noqa: E701
                    if not self._auto_read_privacy_ok(repo_private): self._drop_mem_policy_locked(slug)  # noqa: E701
                    elif self._is_auto_read_expired(self._policy_cached_at.get(slug)) or (bool(branch_tag) and self._policy_branches.get(slug) != branch_tag):
                        self._drop_mem_policy_locked(slug); self._evict_store_policy_locked(slug, auto_read_only=True)  # noqa: E702
                    else: return self._repo_policies[slug]  # noqa: E701
                if (from_db := self._load_policy_from_store_locked(slug, fail_closed=True, default_branch=branch, repo_private=repo_private)) is not None: return from_db  # noqa: E701
                if not getattr(self._client, "allow_single_file_config_read", False): return None  # noqa: E701
                auto_read, gen = self._is_policy_auto_read_enabled(), self._policy_generations.get(slug, 0)
            if auto_read and not self._auto_read_privacy_ok(repo_private): return policy_parity.RepoPolicy(policy_error="repo_policy_private_config_required")  # noqa: E701
            if not branch: return policy_parity.RepoPolicy(policy_error="repo_policy_invalid")  # noqa: E701
            try:
                if not auto_read: return policy_parity.parse_repo_policy_text(self._client.get_default_branch_config_text(slug, branch, repo_private=repo_private))  # noqa: E701
                fetched = self._client.get_default_branch_policy_text(slug, branch, repo_private=repo_private, halt_on_unauthorized=halt_on_unauthorized, allow_retry=allow_retry) if (not halt_on_unauthorized or not allow_retry) else self._client.get_default_branch_policy_text(slug, branch, repo_private=repo_private)
            except PermissionProfileError: return policy_parity.RepoPolicy(policy_error="repo_policy_private_config_required" if repo_private is not False else "repo_policy_invalid")  # noqa: E701
            except GitHubAPIError as exc:
                if exc.status in {403, 404}: return policy_parity.RepoPolicy(policy_error="repo_policy_read_forbidden" if exc.status == 403 else "repo_policy_not_found")  # noqa: E701
                raise
            except (ValueError, UnicodeError): return policy_parity.RepoPolicy(policy_error="repo_policy_invalid")  # noqa: E701
            if fetched is None: return policy_parity.RepoPolicy(policy_error="repo_policy_not_found")  # noqa: E701
            policy = policy_parity.parse_repo_policy_text(text := fetched[0])
            if policy.policy_error is not None: return policy  # noqa: E701
            try: projection = policy_parity.export_repo_policy_projection(text)  # noqa: E701
            except ValueError: return policy_parity.RepoPolicy(policy_error="repo_policy_invalid")  # noqa: E701
            now_ts, actor = self._clock(), f"github_api_auto_read:{branch_tag}"
            with self._policy_lock:
                if slug in self._pinned_policy_repos and slug in self._repo_policies: return self._repo_policies[slug]  # noqa: E701
                if self._policy_generations.get(slug, 0) != gen: continue  # noqa: E701
                if slug in self._repo_policies:
                    if self._policy_branches.get(slug) == branch_tag and not self._is_auto_read_expired(self._policy_cached_at.get(slug)) and self._auto_read_privacy_ok(repo_private): return self._repo_policies[slug]  # noqa: E701
                    continue
                if self._state_store is not None:
                    try:
                        saved = self._state_store.upsert_repo_policy(slug, projection, updated_by=actor, now=now_ts, preserve_pinned=True)
                        self._dirty_store_policy_repos.discard(slug)
                    except (GateStateStoreError, sqlite3.Error) as exc: return policy_parity.RepoPolicy(policy_error="repo_policy_invalid") if isinstance(exc, GateStateStoreCorruptError) else policy  # noqa: E701
                    if not self._auto_read_actor_tag(saved.get("updated_by"))[0]:
                        synced = policy_parity.parse_repo_policy_projection(saved["policy"])
                        if synced.policy_error is not None: return synced  # noqa: E701
                        self._drop_mem_policy_locked(slug); self._repo_policies[slug] = synced; self._pinned_policy_repos.add(slug)  # noqa: E702
                        return synced
                self._repo_policies[slug], self._policy_branches[slug], self._policy_cached_at[slug] = policy, branch_tag, now_ts
                return policy
        return policy_parity.RepoPolicy(policy_error="repo_policy_invalidated")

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
        attested: set[int] = set()
        existing = extract_exact_head_audit_verdicts(snapshot, trusted_audit_app_slugs=self._trusted_audit_app_slugs,
            trusted_audit_creators=self._trusted_audit_creators, attested_comment_ids=attested)
        lanes, plan, fresh = pr_ops.extract_lane_specs(cfg), None, {}
        if "lanes" in cfg:
            if (reviews := snapshot.reviews) is None:
                read_reviews = getattr(client, "list_pull_reviews", None)
                reviews = read_reviews(slug, number) if read_reviews else ()
            signals = owner_and_fix_ops.extract_trailer_and_saas_verdicts(
                cfg=cfg, pr_number=number, head_sha=sha, comments=snapshot.comments, reviews=reviews,
                check_runs=snapshot.check_runs, attested_comment_ids=attested)
            # Resolve dispatch aliases before comparing exact-HEAD and trailer evidence.
            terminal = {k: v.upper() for k, v in existing.items() if v != "pending"}
            for lane_id, verdict in pr_ops_parity._resolve_lane_verdicts(lanes, terminal).items():
                if signals.get(lane_id) != "blocked":
                    signals[lane_id] = "blocked" if verdict == "BLOCKED" else "done"
            fresh = owner_and_fix_ops.to_pr_ops_fresh_verdicts(signals)
            existing.update({k: v.lower() for k, v in fresh.items()})
            messages = ()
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
            owners = policy_parity.merge_decision_authorities(policy.owner_logins if policy else (), snapshot.owner_logins)
            plan_kw = dict(
                repo=slug, pr_number=number, cfg=cfg, head_sha=sha, head_ref=snapshot.head_ref, base_ref=snapshot.base_ref,
                pr_author=snapshot.author, current_labels=snapshot.labels, comments=snapshot.comments, commit_messages=messages,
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
            required = sorted(m[1] for label in labels if (m := re.fullmatch(r"needs-([a-z0-9][a-z0-9_-]{0,31})-audit", label.lower())))
        requests = audit_dispatch.plan_lane_audit_dispatches(slug, number, sha, required, existing_verdicts=existing,
            ledger=self._audit_dispatcher.ledger, excluded_vendors=excluded - {"", "human"}, claim=False, now=self._clock())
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
        policy = snapshot.repo_policy
        slug, pr_number, head_sha = snapshot.repo, snapshot.pr_number, snapshot.head_sha.lower()
        if not self._dry_run and self._state_store is not None and repo_mode == "active" and publish_context == GATE_STATUS_CONTEXT:
            try:
                if self._state_store.get_steward_branch_update_status(slug, pr_number, head_sha=head_sha, now=self._clock()) == "pending":
                    return "ambiguous", None
            except (GateStateStoreError, sqlite3.Error):
                return "ambiguous", None
        if (self._dry_run or policy is None or policy.policy_error is not None
                or not bool(getattr(policy, "steward_auto_update_branch", False))
                or self._state_store is None or not self._fetch_comments_metadata
                or repo_mode != "active" or publish_context != GATE_STATUS_CONTEXT
                or self._client.profile.name != "active_pr_ops" or not self._client.profile.allows_pr_ops
                or self._client.token_provider.config.profile.name != "active_pr_ops"
                or self._client.token_provider.config.allow_auto_merge is not True
                or getattr(self._client, "allow_auto_merge", False) is not True
                or self._client.token_provider.is_halted_for(repo=snapshot.repo)):
            return "skipped", None
        snap_branch_tag = self._branch_tag(snapshot.default_branch) if snapshot.default_branch else ""

        def _policy_state(expected_branch_tag: str = "", *, live_def: str = "", live_private: bool | None = None) -> str:
            tag = expected_branch_tag or snap_branch_tag
            if self._client.token_provider.is_halted_for(repo=slug):
                return "unverified"
            auto_read = self._is_policy_auto_read_enabled()
            with self._policy_lock:
                if self._policy_generations.get(slug, 0) != snapshot_policy_gen:
                    return "changed"
                cur = self._repo_policies.get(slug)
                if cur is not None:
                    if cur.policy_error is not None or cur != policy:
                        return "changed"
                    if slug in self._pinned_policy_repos:
                        return "current"
                    if not isinstance(live_private, bool) or (auto_read and not self._auto_read_privacy_ok(live_private)):
                        return "unverified"
                    if self._is_auto_read_expired(self._policy_cached_at.get(slug)) or (tag and self._policy_branches.get(slug) != tag):
                        return "changed"
            if not getattr(self._client, "allow_single_file_config_read", False) or not isinstance(live_private, bool) or (auto_read and not self._auto_read_privacy_ok(live_private)):
                return "unverified"
            branch_arg = live_def or str(snapshot.default_branch or "").strip()
            if not branch_arg:
                return "unverified"
            live_pol: policy_parity.RepoPolicy | None = None
            try:
                if auto_read:
                    fetched = self._client.get_default_branch_policy_text(slug, branch_arg, repo_private=live_private, halt_on_unauthorized=False, allow_retry=False)
                    live_pol = None if fetched is None else policy_parity.parse_repo_policy_text(fetched[0])
                else:
                    live_pol = policy_parity.parse_repo_policy_text(self._client.get_default_branch_config_text(slug, branch_arg, repo_private=live_private, halt_on_unauthorized=False, allow_retry=False))
            except _FATAL_AUTH_ERRORS:
                raise
            except GitHubAPIError as exc:
                if exc.status != 404:
                    return "retry" if (isinstance(exc, RateLimitExceededError) or exc.status not in {403, 409, 422}) else "unverified"
            except (GitHubAppAuthError, PermissionProfileError, UnicodeError) as exc:
                return "retry" if isinstance(exc, GitHubAppAuthError) else "unverified"
            except ValueError:
                pass
            if self._client.token_provider.is_halted_for(repo=slug):
                return "unverified"
            if live_pol is None or live_pol.policy_error is not None or live_pol != policy:
                if auto_read:
                    try:
                        self.invalidate_repo_policy(slug, auto_read_only=True)
                    except (GateStateStoreError, sqlite3.Error):
                        pass
                return "changed"
            with self._policy_lock:
                if self._policy_generations.get(slug, 0) != snapshot_policy_gen:
                    return "changed"
                if (cur_after := self._repo_policies.get(slug)) is not None and (cur_after.policy_error is not None or cur_after != policy):
                    return "changed"
            return "current"

        def _is_fork(pr_obj: Mapping[str, Any]) -> bool:
            hr = pr_obj["head"].get("repo") if isinstance(pr_obj.get("head"), Mapping) else None
            return not isinstance(hr, Mapping) or str(hr.get("full_name") or "").strip().lower() != slug or (snapshot.repo_id is not None and type(hr.get("id")) is int and hr["id"] != snapshot.repo_id)

        owners = policy_parity.merge_decision_authorities(policy.owner_logins, snapshot.owner_logins)
        auth_accounts = policy_parity.effective_decision_authorities(snapshot, owners=owners)

        def _lin_ctrl(items: Sequence[Mapping[str, Any]]) -> tuple[tuple[Any, str, tuple[str, ...]], ...]:
            return tuple((cm.get("id"), str((cm.get("user") or {}).get("login") if isinstance(cm.get("user"), Mapping) else "").strip().lower(), ct) for cm in items if isinstance(cm, Mapping) and (ct := pr_ops_parity.lineage_core.lineage_control_comments(cm.get("body", ""))))

        def _has_recorded_lineage(raw_comments: Sequence[Mapping[str, Any]]) -> bool:
            try:
                hist = pr_ops_parity.lineage_core.History(list(raw_comments))
                auths = pr_ops_parity.lineage_core.Authorities(auth_accounts)
                return any(True for _ in pr_ops_parity.lineage_core.parse_markers(hist, auths))
            except pr_ops_parity.lineage_core.ContractError:
                return True

        def _comments_complete(pr_obj: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> bool:
            cnt, ids = pr_obj.get("comments"), {c["id"] for c in items if isinstance(c, Mapping) and type(c.get("id")) is int and c["id"] > 0}
            return type(cnt) is int and cnt >= 0 and len(ids) == len(items) and len(ids) >= cnt

        snap_lin_ctrl = _lin_ctrl(snapshot.comments)
        if not _comments_complete(confirmed_pr, snapshot.comments) or _has_recorded_lineage(snapshot.comments):
            return "skipped", None
        has_protected = True
        if snapshot.changed_files is not None and not snapshot.changed_files_incomplete:
            norm_files = [e for raw in snapshot.changed_files if (e := _normalize_changed_file_entry(raw)) is not None]
            distinct_names = {e.filename for e in norm_files if e.filename}
            if len(norm_files) == len(snapshot.changed_files) and len(distinct_names) == len(norm_files) and snapshot.changed_files_count in (None, len(distinct_names)) and (type(confirmed_pr.get("changed_files")) is not int or len(distinct_names) == confirmed_pr["changed_files"]) and not any(e.status == "renamed" and not e.previous_filename for e in norm_files):
                paths = [p for e in norm_files for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if p]
                eff_prot = tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATH_PREFIXES, *policy_parity.cm_config.DEFAULT_PROTECTED_PATHS, *_AUTO_MERGE_GATE_PROTECTED_PATHS, *policy.protected_paths)))
                try:
                    has_protected = bool(policy_parity.cm_config.matched_protected_paths(paths, eff_prot))
                except ValueError:
                    has_protected = True
        try:
            recent_count, seen_shas = self._state_store.get_steward_branch_update(slug, pr_number)
        except (GateStateStoreError, sqlite3.Error):
            return "ambiguous", None

        def _obs_sha(pr_obj: Mapping[str, Any] | None) -> str | None:
            raw = str(pr_obj["head"].get("sha") or "").strip().lower() if isinstance(pr_obj, Mapping) and isinstance(pr_obj.get("head"), Mapping) else ""
            return raw if policy_parity._FULL_SHA_RE.fullmatch(raw) else None

        snap_labels_norm = frozenset(str(lbl).strip().lower() for lbl in snapshot.labels if str(lbl).strip())
        exp_base_sha = snapshot.base_sha or (str(confirmed_pr["base"].get("sha") or "").strip().lower() if isinstance(confirmed_pr.get("base"), Mapping) else "")
        exp_files_cnt = snapshot.changed_files_count if snapshot.changed_files_count is not None else (confirmed_pr.get("changed_files") if type(confirmed_pr.get("changed_files")) is int else (len(snapshot.changed_files) if snapshot.changed_files is not None else None))

        def _pr_check(pr_obj: Mapping[str, Any] | None, *, check_policy: bool = True, expected_private: bool | None = None) -> str:
            if not isinstance(pr_obj, Mapping):
                return "drifted"
            lh = pr_obj.get("head") if isinstance(pr_obj.get("head"), Mapping) else {}
            lb = pr_obj.get("base") if isinstance(pr_obj.get("base"), Mapping) else {}
            lb_repo = lb.get("repo") if isinstance(lb.get("repo"), Mapping) else {}
            live_def = str(lb_repo.get("default_branch") or "").strip()
            live_priv = lb_repo.get("private") if isinstance(lb_repo.get("private"), bool) else None
            live_tag = self._branch_tag(live_def) if live_def else ""
            raw_lbls = pr_obj.get("labels")
            live_labels = frozenset(s.strip().lower() for it in raw_lbls if isinstance(s := (it.get("name") if isinstance(it, Mapping) else it), str) and s.strip()) if isinstance(raw_lbls, (list, tuple)) else None
            live_author = str(pr_obj["user"].get("login") or "").strip().lower() if isinstance(pr_obj.get("user"), Mapping) else ""
            live_base_sha = str(lb.get("sha") or "").strip().lower()
            files_drifted = (exp_files_cnt is not None and (type(pr_obj.get("changed_files")) is not int or pr_obj.get("changed_files") != exp_files_cnt)) or (bool(snapshot.updated_at) and str(pr_obj.get("updated_at") or "") != snapshot.updated_at) or any(pr_obj.get(k) != confirmed_pr.get(k) for k in ("changed_files", "additions", "deletions", "commits", "comments", "updated_at") if k in confirmed_pr)
            if (
                str(pr_obj.get("state") or "").lower() != "open" or bool(pr_obj.get("merged_at"))
                or pr_obj.get("draft") is not False or _is_fork(pr_obj) or files_drifted
                or str(lh.get("sha") or "").strip().lower() != head_sha
                or str(lh.get("ref") or "").strip() != snapshot.head_ref.strip()
                or str(lb.get("ref") or "").strip() != snapshot.base_ref
                or policy_parity._FULL_SHA_RE.fullmatch(exp_base_sha) is None or live_base_sha != exp_base_sha
                or (bool(snapshot.default_branch) and live_def != str(snapshot.default_branch).strip())
                or live_labels != snap_labels_norm
                or (bool(snapshot.author) and live_author != snapshot.author.strip().lower())
            ):
                return "drifted"
            if not check_policy:
                if expected_private is not None and live_priv is not expected_private:
                    return "drifted"
                if slug not in self._pinned_policy_repos and (not isinstance(live_priv, bool) or (self._is_policy_auto_read_enabled() and not self._auto_read_privacy_ok(live_priv))):
                    return "skipped"
                return "ok"
            pol_state = _policy_state(expected_branch_tag=live_tag, live_def=live_def, live_private=live_priv)
            return "ok" if pol_state == "current" else ("drifted" if pol_state == "changed" else ("retry" if pol_state == "retry" else "skipped"))

        def _plan_for(pr_obj: Mapping[str, Any] | None, *, require_live_default: bool = False) -> steward.StewardBranchUpdatePlan:
            if not isinstance(pr_obj, Mapping):
                return steward.StewardBranchUpdatePlan(False, "pr_not_open")
            lh = pr_obj.get("head") if isinstance(pr_obj.get("head"), Mapping) else {}
            lb = pr_obj.get("base") if isinstance(pr_obj.get("base"), Mapping) else {}
            lb_repo = lb.get("repo") if isinstance(lb.get("repo"), Mapping) else {}
            lsha, lhref, lbref = str(lh.get("sha") or "").strip().lower(), str(lh.get("ref") or "").strip(), str(lb.get("ref") or "").strip()
            live_def = str(lb_repo.get("default_branch") or "").strip()
            snap_def = str(snapshot.default_branch or "").strip()
            exp_def = live_def if require_live_default else (live_def or snap_def)
            def_ok = bool(exp_def) and (not require_live_default or not snap_def or live_def == snap_def)
            base_sha_ok = not snapshot.base_sha or str(lb.get("sha") or "").strip().lower() == snapshot.base_sha
            safe_refs = def_ok and bool(lhref and lbref) and lhref == snapshot.head_ref.strip() and lbref == snapshot.base_ref and lbref == exp_def and base_sha_ok and lhref != lbref and lhref not in {live_def, snap_def}
            return steward.plan_behind_base_update(
                enabled=True, repo_mode=repo_mode,
                is_open=(snapshot.state == "open" and str(pr_obj.get("state") or "").lower() == "open" and not bool(pr_obj.get("merged_at")) and lsha == head_sha and safe_refs),
                is_draft=(snapshot.draft or pr_obj.get("draft") is not False), is_fork=_is_fork(pr_obj),
                mergeable=pr_obj.get("mergeable"), mergeable_state=pr_obj.get("mergeable_state"),
                head_sha=lsha, has_protected_paths=has_protected, recent_update_count=recent_count,
            )

        def _is_unknown_mergeability(pr_obj: Mapping[str, Any] | None, plan: steward.StewardBranchUpdatePlan) -> bool:
            if not isinstance(pr_obj, Mapping) or plan.should_update or recent_count >= 3 or plan.reason not in {"not_mergeable", "not_behind"}:
                return False
            m, ms = pr_obj.get("mergeable"), pr_obj.get("mergeable_state")
            if ms is not None and not isinstance(ms, str):
                return False
            ms_norm = ms.strip().lower() if isinstance(ms, str) else ""
            return (m is None and ms_norm in {"", "unknown", "behind"}) or (m is True and ms_norm in {"", "unknown"})

        if head_sha in seen_shas:
            try:
                return ("ambiguous", None) if self._state_store.get_steward_branch_update_status(slug, pr_number, head_sha=head_sha, now=self._clock()) == "pending" else ("skipped", None)
            except (GateStateStoreError, sqlite3.Error):
                return "ambiguous", None
        conf_plan = _plan_for(confirmed_pr)
        if not conf_plan.should_update:
            return ("retry", None) if _is_unknown_mergeability(confirmed_pr, conf_plan) else ("skipped", None)

        def _finish(sha_val: str, *, mode: str = "release", ttl: float = 60.0) -> None:
            try:
                if mode == "complete":
                    self._state_store.complete_steward_branch_update(slug, pr_number, head_sha=sha_val)
                elif mode == "pending":
                    self._state_store.mark_steward_branch_update_pending(slug, pr_number, head_sha=sha_val, pending_ttl_seconds=ttl, now=self._clock())
                else:
                    self._state_store.release_steward_branch_update(slug, pr_number, head_sha=sha_val, now=self._clock())
            except (GateStateStoreError, sqlite3.Error):
                pass

        try:
            live_pr = self._client.get_pull_request(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
            if (live_state := _pr_check(live_pr)) != "ok":
                return (live_state, _obs_sha(live_pr)) if live_state == "drifted" else (live_state, None)
            live_plan = _plan_for(live_pr, require_live_default=True)
            if live_plan.should_update and live_plan.expected_head_sha:
                tok = self._client.token_provider.mint_auto_merge_token(slug)
                live_repo = (live_pr.get("base") or {}).get("repo") if isinstance(live_pr.get("base"), Mapping) else {}
                live_def_ref = str(live_repo.get("default_branch") or "").strip() if isinstance(live_repo, Mapping) else ""
                live_priv_flag = live_repo.get("private") if isinstance(live_repo, Mapping) and isinstance(live_repo.get("private"), bool) else None
                if (pol_post := _policy_state(expected_branch_tag=self._branch_tag(live_def_ref) if live_def_ref else "", live_def=live_def_ref, live_private=live_priv_flag)) != "current":
                    return ("drifted", _obs_sha(live_pr)) if pol_post == "changed" else ("retry" if pol_post == "retry" else "skipped", None)
                live_comments = self._client.list_issue_comments(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
                if not _comments_complete(live_pr, live_comments):
                    return "skipped", None
                if _has_recorded_lineage(live_comments) or _lin_ctrl(live_comments) != snap_lin_ctrl:
                    return "drifted", None
                post_pr = self._client.get_pull_request(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
                if (post_state := _pr_check(post_pr, check_policy=False, expected_private=live_priv_flag)) != "ok":
                    return (post_state, _obs_sha(post_pr)) if post_state == "drifted" else ("skipped", None)
                if not _comments_complete(post_pr, live_comments):
                    return "drifted", _obs_sha(post_pr)
                post_plan = _plan_for(post_pr, require_live_default=True)
                if not (post_plan.should_update and post_plan.expected_head_sha == live_plan.expected_head_sha):
                    return ("retry", None) if _is_unknown_mergeability(post_pr, post_plan) else ("skipped", None)
                put_ttl = max(60.0, float(getattr(self._client, "_timeout_seconds", 30.0)) + float(getattr(self._client, "_max_backoff_seconds", 60.0)) + 15.0)
                if not self._state_store.try_reserve_steward_branch_update(slug, pr_number, head_sha=live_plan.expected_head_sha, max_updates=3, pending_ttl_seconds=put_ttl, now=self._clock()):
                    if self._state_store.get_steward_branch_update_status(slug, pr_number, head_sha=live_plan.expected_head_sha, now=self._clock()) == "pending":
                        return "ambiguous", None
                    return "skipped", None

                def _after_put_drift(*, complete_on_ok: bool = False) -> tuple[str, str | None]:
                    _finish(live_plan.expected_head_sha, mode="pending", ttl=put_ttl)
                    try:
                        after_pr = self._client.get_pull_request(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
                    except _FATAL_AUTH_ERRORS:
                        raise
                    except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, OSError):
                        _finish(live_plan.expected_head_sha, mode="pending")
                        return "ambiguous", None
                    if (st := _pr_check(after_pr)) == "drifted":
                        obs = _obs_sha(after_pr)
                        _finish(live_plan.expected_head_sha, mode="complete" if (obs is not None and obs != head_sha) else "pending")
                        return "drifted", obs
                    if st == "ok" and complete_on_ok:
                        _finish(live_plan.expected_head_sha, mode="complete")
                        return "confirmed", None
                    _finish(live_plan.expected_head_sha, mode="pending")
                    return "ambiguous", None

                update_attempted = False
                try:
                    if self._client.token_provider.is_halted_for(repo=slug):
                        _finish(live_plan.expected_head_sha)
                        return "skipped", None
                    with self._policy_lock:
                        if self._policy_generations.get(slug, 0) != snapshot_policy_gen or ((cur_now := self._repo_policies.get(slug)) is not None and (cur_now.policy_error is not None or cur_now != policy)):
                            _finish(live_plan.expected_head_sha)
                            return "drifted", None
                    update_attempted = True
                    self._client.update_pr_branch(slug, pr_number, expected_head_sha=live_plan.expected_head_sha, token_override=tok)
                    _finish(live_plan.expected_head_sha, mode="pending")
                    return "updated", None
                except (RateLimitExceededError, GitHubAppRateLimitError):
                    _finish(live_plan.expected_head_sha)
                    raise
                except GitHubAPIError as exc:
                    if not update_attempted or exc.status in {401, 429}:
                        _finish(live_plan.expected_head_sha)
                        raise
                    if exc.status == 403:
                        _finish(live_plan.expected_head_sha, mode="complete")
                        raise
                    if (res := _after_put_drift(complete_on_ok=exc.status in {404, 409, 422}))[0] == "confirmed":
                        raise
                    return res
                except _FATAL_AUTH_ERRORS:
                    if not update_attempted:
                        _finish(live_plan.expected_head_sha)
                    raise
                except (PermissionProfileError, ValueError):
                    _finish(live_plan.expected_head_sha)
                    raise
                except (GitHubAppAuthError, OSError):
                    if not update_attempted:
                        _finish(live_plan.expected_head_sha)
                        raise
                    return _after_put_drift()
            return ("retry", None) if _is_unknown_mergeability(live_pr, live_plan) else ("skipped", None)
        except _FATAL_AUTH_ERRORS:
            raise
        except (GateStateStoreError, sqlite3.Error) as exc:
            LOGGER.warning("PR steward branch update store error for %s#%d (%s)", slug, pr_number, type(exc).__name__)
            return "ambiguous", None
        except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, OSError) as exc:
            LOGGER.warning("PR steward branch update skipped for %s#%d (%s)", slug, pr_number, type(exc).__name__)
            if isinstance(exc, (GitHubAppAuthError, OSError)) or (isinstance(exc, GitHubAPIError) and (isinstance(exc, RateLimitExceededError) or exc.status not in {403, 404, 409, 422})):
                return "retry", None
        return "skipped", None

    def _summarize_snapshot_ci_for_steward(self, snapshot: PullRequestSnapshot) -> tuple[list[dict[str, str]], bool, bool]:
        """Summarize snapshot check runs and commit statuses with exact gate semantics."""
        slug, head_sha = snapshot.repo, snapshot.head_sha.lower()
        failing: list[dict[str, str]] = []
        pending_ci = passing_ci = False
        for run in snapshot.check_runs:
            name = str(run.get("name") or "").strip()
            app_slug = str(run["app"].get("slug") or "").strip().lower() if isinstance(run.get("app"), Mapping) else None
            run_id = _extract_actions_run_id(run, slug) if app_slug == "github-actions" else None
            raw_sid = run["check_suite"].get("id") if isinstance(run.get("check_suite"), Mapping) else None
            sid = raw_sid if type(raw_sid) is int and raw_sid > 0 else None
            rsha = str(run.get("head_sha") or "").strip().lower()
            wf_path = snapshot.verified_check_workflows.get((run_id, sid)) if (run_id is not None and sid is not None) else None
            if (rsha and rsha != head_sha) or _is_internal_code_mower_check(name, app_slug=app_slug, is_check_run=True, verified_workflow_path=wf_path):
                continue
            status, conc = str(run.get("status") or "").lower(), str(run.get("conclusion") or "").lower()
            if status in NON_TERMINAL_CHECK_STATUSES or status != "completed":
                pending_ci = True
            elif conc in FAILING_CHECK_CONCLUSIONS:
                failing.append({"name": name or "check", "conclusion": conc, "html_url": str(run.get("html_url") or ""), "details_url": str(run.get("details_url") or "")})
            elif conc in PASSING_CHECK_CONCLUSIONS:
                is_hk = app_slug == "github-actions" and _INTERNAL_HOUSEKEEPING_CHECK_RE.fullmatch(name.lower()) is not None
                if not is_hk or (run_id is not None and run_id not in snapshot.verified_housekeeping_passing_workflows and run_id in snapshot.verified_non_housekeeping_workflows and (sid is None or snapshot.verified_non_housekeeping_workflows[run_id] in (None, sid))):
                    passing_ci = True
            else:
                pending_ci = True
        seen_ctx: set[str] = set()
        for st in snapshot.commit_statuses:
            ctx = str(st.get("context") or "").strip()
            if _is_internal_code_mower_check(ctx, is_check_run=False) or ctx in seen_ctx:
                continue
            seen_ctx.add(ctx)
            state = str(st.get("state") or "").lower()
            if state in {"failure", "error"}:
                failing.append({"name": ctx or "status", "conclusion": state, "html_url": str(st.get("target_url") or "")})
            elif state == "success":
                passing_ci = True
            else:
                pending_ci = True
        return failing, pending_ci, passing_ci

    def _reconcile_pr_steward_ci_comments(
        self, snapshot: PullRequestSnapshot, confirmed_pr: Mapping[str, Any], *,
        repo_mode: str, publish_context: str | None, snapshot_policy_gen: int,
        resolved_labels: Sequence[str] | None = None, resolved_builder: str | None = "",
        snapshot_started_at: float | None = None,
    ) -> str:
        """Best-effort fail-closed rolling PR steward comment driven purely by snapshot CI."""
        policy = snapshot.repo_policy
        if (self._dry_run or policy is None or policy.policy_error is not None
                or not bool(getattr(policy, "steward_surface_ci_failures", False))
                or repo_mode != "active" or publish_context != GATE_STATUS_CONTEXT or not self._fetch_comments_metadata
                or self._client.profile.name != "active_pr_ops" or not self._client.profile.allows_pr_ops
                or self._client.token_provider.config.profile.name != "active_pr_ops"
                or self._client.token_provider.is_halted_for(repo=snapshot.repo)):
            return "skipped"
        slug, pr_number, head_sha = snapshot.repo, snapshot.pr_number, snapshot.head_sha.lower()
        snap_branch_tag = self._branch_tag(snapshot.default_branch) if snapshot.default_branch else ""

        def _policy_current(expected_branch_tag: str = "", *, live_def: str = "", live_private: bool | None = None) -> bool:
            tag = expected_branch_tag or snap_branch_tag
            if self._client.token_provider.is_halted_for(repo=slug):
                return False
            with self._policy_lock:
                if self._policy_generations.get(slug, 0) != snapshot_policy_gen:
                    return False
                cur = self._repo_policies.get(slug)
                if cur is not None:
                    if cur.policy_error is not None or cur != policy:
                        return False
                    if slug not in self._pinned_policy_repos:
                        if not isinstance(live_private, bool) or not self._auto_read_privacy_ok(live_private) or self._is_auto_read_expired(self._policy_cached_at.get(slug)):
                            return False
                        if tag and self._policy_branches.get(slug) != tag:
                            return False
                    return True
            if self._is_policy_auto_read_enabled() or not getattr(self._client, "allow_single_file_config_read", False) or not isinstance(live_private, bool):
                return False
            branch_arg = live_def or str(snapshot.default_branch or "").strip()
            if not branch_arg:
                return False
            try:
                cfg_text = self._client.get_default_branch_config_text(slug, branch_arg, repo_private=live_private, halt_on_unauthorized=False, allow_retry=False)
                live_pol = policy_parity.parse_repo_policy_text(cfg_text)
            except _FATAL_AUTH_ERRORS:
                raise
            except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, UnicodeError):
                return False
            if self._client.token_provider.is_halted_for(repo=slug):
                return False
            with self._policy_lock:
                if self._policy_generations.get(slug, 0) != snapshot_policy_gen:
                    return False
                if (cur_after := self._repo_policies.get(slug)) is not None and (cur_after.policy_error is not None or cur_after != policy):
                    return False
            return live_pol.policy_error is None and live_pol == policy

        def _is_fork(pr_obj: Mapping[str, Any]) -> bool:
            hr = pr_obj["head"].get("repo") if isinstance(pr_obj.get("head"), Mapping) else None
            return not isinstance(hr, Mapping) or str(hr.get("full_name") or "").strip().lower() != slug or (snapshot.repo_id is not None and type(hr.get("id")) is int and hr["id"] != snapshot.repo_id)

        bot = (snapshot.app_bot_login or self._client.status_creator_login or "").strip().lower()
        if not bot or _is_fork(confirmed_pr) or confirmed_pr.get("draft") is not False:
            return "skipped"
        failing, pending_ci, passing_ci = self._summarize_snapshot_ci_for_steward(snapshot)

        def _find_steward_comment(items: Sequence[Mapping[str, Any]]) -> tuple[int, str] | None:
            matches = [
                (cid, bt) for cm in items
                if isinstance(cm, Mapping) and type(cid := cm.get("id")) is int and cid > 0
                and isinstance(u := cm.get("user"), Mapping) and str(u.get("login") or "").strip().lower() == bot
                and str(u.get("type") or "").strip().lower() in {"", "bot"} and isinstance(bt := cm.get("body"), str)
                and bt.count("<!--") == 1 and bt.count("-->") == 1 and re.findall(r"<!--.*?-->", bt, re.S) == [steward.STEWARD_CI_COMMENT_MARKER]
            ]
            return max(matches, default=None, key=lambda item: item[0])

        existing = _find_steward_comment(snapshot.comments)
        cfg = policy.pr_ops_config if isinstance(policy.pr_ops_config, Mapping) else {}
        ident = cfg.get("builder_identity") if isinstance(cfg.get("builder_identity"), Mapping) else {}
        cfg_lbls = ident.get("labels") if isinstance(ident.get("labels"), Mapping) else {}
        mapped_keys = {k.strip().lower() for k in cfg_lbls if isinstance(k, str)}
        eff_labels = resolved_labels if resolved_labels is not None else snapshot.labels

        def _builder_label_set(raw_items: Sequence[Any]) -> frozenset[str]:
            names = [s.strip().lower() for it in raw_items if isinstance(s := (it.get("name") if isinstance(it, Mapping) else it), str) and s.strip()]
            return frozenset(n for n in names if n.startswith("builder:") or n in mapped_keys)

        exp_builder_labels = _builder_label_set(eff_labels)

        def _resolve_mention() -> str | None:
            raw_m = ident.get("fix_round_mentions") if isinstance(ident.get("fix_round_mentions"), Mapping) else None
            exp_c = confirmed_pr.get("commits")
            if resolved_builder is None or not isinstance(raw_m, Mapping) or type(exp_c) is not int or exp_c < 1:
                return None
            if resolved_builder.strip():
                raw_cands = [resolved_builder.strip().lower()]
            else:
                try:
                    commits = self._client.list_pull_commits(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
                    shas = [s for row in commits if isinstance(row, Mapping) and policy_parity._FULL_SHA_RE.fullmatch(s := str(row.get("sha") or "").strip().lower())]
                    if (len(commits) != exp_c or len(shas) != exp_c or len(set(shas)) != exp_c or shas[-1] != head_sha
                            or any(not isinstance(row, Mapping) or not isinstance(row.get("commit"), Mapping) or not isinstance(row["commit"].get("message"), str) for row in commits)):
                        return None
                    _, lin = pr_ops_parity.lib.lineage_decision(
                        pr_ops_parity.lineage_core.Target(slug, pr_number, snapshot.head_ref, head_sha), pr_ops_parity.lib.lineage_identity(cfg),
                        pr_ops_parity.lineage_core.Authorities(policy_parity.effective_decision_authorities(snapshot, owners=policy_parity.merge_decision_authorities(policy.owner_logins, snapshot.owner_logins))),
                        pr_ops_parity.lineage_core.History(list(snapshot.comments)), author=snapshot.author, labels=tuple(eff_labels),
                        commit_messages=tuple(row["commit"]["message"] for row in commits),
                    )
                except _FATAL_AUTH_ERRORS:
                    raise
                except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, KeyError, TypeError, pr_ops_parity.lineage_core.ContractError):
                    return None
                if lin.status != "ready":
                    return None
                if lin.current_writer:
                    raw_cands = [lin.current_writer.strip().lower()]
                else:
                    present_l = {str(lbl).strip().lower() for lbl in eff_labels}
                    unmapped = tuple(lbl for lbl in eff_labels if str(lbl).strip().lower() not in mapped_keys)
                    raw_cands = [str(v).strip().lower() for k, v in cfg_lbls.items() if isinstance(k, str) and isinstance(v, str) and k.strip().lower() in present_l] + list(_builder_vendors(unmapped)) + [c.strip().lower() for c in lin.contributors if isinstance(c, str) and c.strip()]
            canon_builders = {vendor_families.canonicalize_lane_alias(c) for c in raw_cands if c}
            if not (len(canon_builders) == 1 and "" not in canon_builders and "human" not in canon_builders):
                return None
            b_canon = next(iter(canon_builders))
            canon_hits = {v.strip() for k, v in raw_m.items() if isinstance(k, str) and isinstance(v, str) and vendor_families.canonicalize_lane_alias(k) == b_canon}
            return hit if len(canon_hits) == 1 and (hit := next(iter(canon_hits))) else None

        key = (slug, pr_number)
        has_persisted_cid, store_read_failed = False, False
        if existing is None and not failing and not pending_ci and passing_ci and self._state_store is not None:
            try:
                has_persisted_cid = self._state_store.get_steward_ci_comment_id(slug, pr_number) is not None
            except (GateStateStoreError, sqlite3.Error):
                has_persisted_cid, store_read_failed = False, True
        snap_ts = self._clock() if snapshot_started_at is None else snapshot_started_at

        def _record_observed() -> None:
            if self._state_store is not None:
                try:
                    self._state_store.record_steward_ci_observed(slug, pr_number, observed_at=snap_ts)
                except (GateStateStoreError, sqlite3.Error):
                    pass

        def _needs_retry_after_noop(*, expect_absent: bool = False) -> bool:
            with self._steward_comment_lock:
                if key in self._steward_comment_inflight:
                    return True
            if self._state_store is not None:
                try:
                    cid_now, active_now, fin_at = self._state_store.get_steward_ci_comment_state(slug, pr_number, now=self._clock())
                except (GateStateStoreError, sqlite3.Error):
                    return True
                return active_now or fin_at > snap_ts or (expect_absent and cid_now is not None)
            return False

        mention = _resolve_mention() if failing else None
        if failing:
            target_body = steward.format_steward_ci_comment(pr_number=pr_number, head_sha=head_sha, failing_checks=failing, builder_mention=mention, resolved=False)
        elif not pending_ci and passing_ci and (existing is not None or has_persisted_cid):
            target_body = steward.format_steward_ci_comment(pr_number=pr_number, head_sha=head_sha, failing_checks=(), resolved=True)
        else:
            _record_observed()
            return "retry" if (not pending_ci and passing_ci and (store_read_failed or _needs_retry_after_noop(expect_absent=True))) else "done"
        if existing is not None and existing[1] == target_body:
            _record_observed()
            return "retry" if _needs_retry_after_noop() else "done"

        def _live_head_current() -> bool:
            try:
                cur_pr = self._client.get_pull_request(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
            except _FATAL_AUTH_ERRORS:
                raise
            except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError):
                return False
            if not isinstance(cur_pr, Mapping):
                return False
            cb = cur_pr.get("base") if isinstance(cur_pr.get("base"), Mapping) else {}
            cb_repo = cb.get("repo") if isinstance(cb.get("repo"), Mapping) else {}
            live_base_ref, live_def = str(cb.get("ref") or "").strip(), str(cb_repo.get("default_branch") or "").strip()
            live_priv = cb_repo.get("private") if isinstance(cb_repo.get("private"), bool) else None
            live_tag = self._branch_tag(live_def) if live_def else ""
            raw_live_labels = cur_pr.get("labels")
            return (
                bool(live_tag) and (not snap_branch_tag or live_tag == snap_branch_tag)
                and _policy_current(expected_branch_tag=live_tag, live_def=live_def, live_private=live_priv)
                and str(cur_pr.get("state") or "").lower() == "open" and cur_pr.get("draft") is False and not _is_fork(cur_pr)
                and bool(live_base_ref) and live_base_ref == snapshot.base_ref
                and isinstance(ch := cur_pr.get("head"), Mapping) and str(ch.get("sha") or "").strip().lower() == head_sha and str(ch.get("ref") or "").strip() == snapshot.head_ref
                and isinstance(raw_live_labels, (list, tuple)) and _builder_label_set(raw_live_labels) == exp_builder_labels
                and str((cur_pr.get("user") or {}).get("login") if isinstance(cur_pr.get("user"), Mapping) else "").strip().lower() == snapshot.author.strip().lower()
                and (mention is None or (type(cur_pr.get("commits")) is int and type(confirmed_pr.get("commits")) is int and cur_pr["commits"] == confirmed_pr["commits"]))
            )

        claimed_local, local_holder_ts, claim_tok, created_cid, clear_cid, wrote_comment, head_verified = False, None, None, None, False, False, False
        with self._steward_comment_lock:
            if key not in self._steward_comment_inflight:
                self._steward_comment_inflight[key] = snap_ts
                claimed_local = True
            else:
                local_holder_ts = self._steward_comment_inflight[key]
        if not claimed_local:
            if local_holder_ts is not None and snap_ts < local_holder_ts:
                return "done"
            if _live_head_current():
                _record_observed()
                with self._steward_comment_lock:
                    if key in self._steward_comment_inflight and snap_ts > self._steward_comment_inflight[key]:
                        self._steward_comment_inflight[key] = snap_ts
            return "retry"
        result, before_patch_aborted = "retry", False
        try:
            persisted_cid, claim_status = None, "claimed"
            if self._state_store is not None:
                claim_tok, persisted_cid, claim_status = self._state_store.try_claim_steward_ci_comment(slug, pr_number, min_snapshot_ts=snap_ts, now=self._clock())
            if self._state_store is not None and claim_tok is None:
                if claim_status == "stale":
                    result = "done"
                    return result
                if _live_head_current():
                    _record_observed()
                return result

            def _claim_live() -> bool:
                with self._steward_comment_lock:
                    if self._steward_comment_inflight.get(key) != snap_ts:
                        return False
                return _live_head_current() and (self._state_store is None or (claim_tok is not None and self._state_store.verify_steward_ci_comment_claim(slug, pr_number, claim_tok, now=self._clock())))

            if not _claim_live():
                return result
            head_verified = True
            live_existing: tuple[int, str] | None = None
            live_comments: list[dict[str, Any]] | None = None
            list_ok = False
            try:
                live_comments = self._client.list_issue_comments(slug, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
                live_existing = _find_steward_comment(live_comments)
                list_ok = True
            except GitHubAPIError:
                if persisted_cid is None and existing is None:
                    raise
            if live_existing is None:
                for fallback_cid in dict.fromkeys(cid for cid in (persisted_cid, existing[0] if existing is not None else None) if cid is not None):
                    try:
                        cm = self._client.get_issue_comment(slug, fallback_cid, halt_on_unauthorized=False, allow_retry=False)
                    except GitHubAPIError as exc:
                        if exc.status not in {404, 410}:
                            raise
                        cm = None
                    cm_ok = isinstance(cm, Mapping) and isinstance(cm.get("issue_url"), str) and cm["issue_url"].strip().lower().rstrip("/").endswith(f"/repos/{slug}/issues/{pr_number}")
                    if (found := _find_steward_comment((cm,)) if cm_ok else None) is not None:
                        live_existing = found
                        break
                    if fallback_cid == persisted_cid:
                        clear_cid = True
            if mention is not None:
                if not list_ok or live_comments is None:
                    return result

                def _lin_ctrl(items: Sequence[Mapping[str, Any]]) -> tuple[tuple[Any, str, tuple[str, ...]], ...]:
                    return tuple((cm.get("id"), str((cm.get("user") or {}).get("login") if isinstance(cm.get("user"), Mapping) else "").strip().lower(), ct) for cm in items if isinstance(cm, Mapping) and (ct := pr_ops_parity.lineage_core.lineage_control_comments(cm.get("body", ""))))

                if _lin_ctrl(live_comments) != _lin_ctrl(snapshot.comments):
                    head_verified = False
                    return result
            if live_existing is not None:
                created_cid = live_existing[0]
                if live_existing[1] != target_body:
                    def _before_patch() -> bool:
                        nonlocal before_patch_aborted
                        if _claim_live():
                            return True
                        before_patch_aborted = True
                        return False

                    try:
                        self._client.update_managed_issue_comment(slug, live_existing[0], target_body, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False, before_patch=_before_patch)
                        wrote_comment, result = True, "written"
                    except GitHubAPIError as exc:
                        if exc.status not in {404, 410}:
                            raise
                        created_cid, clear_cid = None, True
                        if not failing:
                            result = "done"
                else:
                    wrote_comment, result = True, "written"
            elif failing and list_ok and _claim_live():
                posted = self._client.post_managed_issue_comment(slug, pr_number, target_body, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False)
                wrote_comment, result = True, "written"
                if isinstance(posted, Mapping) and type(pcid := posted.get("id")) is int and pcid > 0:
                    created_cid, clear_cid = pcid, False
            elif not failing and list_ok:
                result = "done"
            return result
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, GateStateStoreError, sqlite3.Error, ValueError) as exc:
            LOGGER.warning("PR steward CI comment skipped for %s#%d (%s)", slug, pr_number, type(exc).__name__)
            is_transient = (
                (isinstance(exc, PermissionProfileError) and before_patch_aborted)
                or isinstance(exc, (GitHubAppAuthError, GateStateStoreError, sqlite3.Error))
                or (isinstance(exc, GitHubAPIError) and (isinstance(exc, RateLimitExceededError) or exc.status not in {403, 404, 409, 422}))
            )
            return "retry" if is_transient else "done"
        finally:
            if self._state_store is not None and claim_tok is not None:
                try:
                    self._state_store.finish_steward_ci_comment(slug, pr_number, claim_tok, comment_id=created_cid, clear_comment_id=(clear_cid and created_cid is None), wrote_comment=wrote_comment, now=self._clock())
                except (GateStateStoreError, sqlite3.Error):
                    pass
            if head_verified and not wrote_comment:
                _record_observed()
            with self._steward_comment_lock:
                self._steward_comment_inflight.pop(key, None)

    def _maybe_auto_merge_pr(self, snapshot: PullRequestSnapshot, confirmed_pr: Mapping[str, Any], *, effective_verdict: GateVerdict, publish_result: StatusPublishResult, repo_mode: str, publish_context: str | None, snapshot_policy_gen: int) -> bool:
        """Strictly fail-closed opt-in squash auto-merge for clean, non-protected PRs."""
        slug, profile = snapshot.repo, self._client.profile
        if (effective_verdict.state != "success" or publish_context != GATE_STATUS_CONTEXT
                or publish_result.state != "success" or publish_result.context != GATE_STATUS_CONTEXT
                or publish_result.action not in {"published", "skipped_unchanged"}
                or repo_mode != "active" or profile.name != "active_pr_ops" or not profile.allows_pr_ops
                or self._client.token_provider.config.profile.name != "active_pr_ops"
                or self._client.token_provider.config.allow_auto_merge is not True
                or getattr(self._client, "allow_auto_merge", False) is not True
                or self._client.token_provider.is_halted_for(repo=slug)):
            return False
        policy = snapshot.repo_policy
        auto_merge = getattr(policy, "auto_merge", None) if policy is not None else None
        if policy is None or policy.policy_error is not None or auto_merge is None or auto_merge.enabled is not True or auto_merge.method != "squash":
            return False
        if snapshot.draft or snapshot.state != "open" or snapshot.owner_changes_requested or bool(confirmed_pr.get("draft", False)) or bool(confirmed_pr.get("merged_at")):
            return False
        cfg = policy.pr_ops_config if isinstance(policy.pr_ops_config, Mapping) else {}
        surface = cfg.get("owner_surface") if isinstance(cfg.get("owner_surface"), Mapping) else {}
        owner_holds = {"needs-owner", "owner-sitting", "owner-decision", *(str(s).strip().lower() for s in pr_ops_parity._owner_surface_labels(cfg) if str(s).strip()), *(str(surface.get(k) or "").strip().lower() for k in ("needs_owner_label", "owner_decision_label", "owner_sitting_label") if str(surface.get(k) or "").strip())}
        def _resolve_labels_and_builder(lbls: Sequence[str]) -> str | None:
            lowered = [str(lbl).strip().lower() for lbl in lbls]
            if any(lo in owner_holds or lo.endswith(("-audit-blocked", "-review-blocked")) for lo in lowered):
                return None
            if auto_merge.require_label is not None and auto_merge.require_label.lower() not in lowered:
                return None
            raw_b = [lbl for lbl in lbls if str(lbl).strip().lower().startswith("builder:")]
            raw_tokens = {str(lbl).split(":", 1)[1].strip().lower() for lbl in raw_b}
            if not raw_b or len(raw_tokens) != 1:
                return None
            tok = next(iter(raw_tokens))
            return tok if (_SAFE_BUILDER_TOKEN_RE.fullmatch(tok) and _normalize_audit_lane(tok) in RECOGNIZED_BUILDER_LANES) else None
        builder_token = _resolve_labels_and_builder(snapshot.labels)
        if builder_token is None or snapshot.changed_files is None or snapshot.changed_files_incomplete:
            return False
        norm_files = [e for raw in snapshot.changed_files if (e := _normalize_changed_file_entry(raw)) is not None]
        if len(norm_files) != len(snapshot.changed_files) or snapshot.changed_files_count not in (None, len(norm_files)):
            return False
        changed_paths = [p for e in norm_files for p in ((e.filename, e.previous_filename) if e.previous_filename else (e.filename,)) if p]
        eff_protected = tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATH_PREFIXES, *policy_parity.cm_config.DEFAULT_PROTECTED_PATHS, *_AUTO_MERGE_GATE_PROTECTED_PATHS, *policy.protected_paths)))
        try:
            if policy_parity.cm_config.matched_protected_paths(changed_paths, eff_protected):
                return False
            if snapshot.owner_logins and _has_owner_changes_requested(self._client.list_pull_reviews(slug, snapshot.pr_number), owner_logins=snapshot.owner_logins):
                return False
            live_pr = self._client.get_pull_request(slug, snapshot.pr_number)
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError, ValueError):
            return False
        if not isinstance(live_pr, Mapping) or str(live_pr.get("state") or "").lower() != "open" or bool(live_pr.get("draft", False)) or bool(live_pr.get("merged_at")):
            return False
        if snapshot.updated_at and (live_upd := str(live_pr.get("updated_at") or "")) and live_upd != snapshot.updated_at:
            return False
        live_head = live_pr.get("head") if isinstance(live_pr.get("head"), Mapping) else {}
        live_base = live_pr.get("base") if isinstance(live_pr.get("base"), Mapping) else {}
        live_head_repo = live_head.get("repo") if isinstance(live_head.get("repo"), Mapping) else None
        if (str(live_head.get("sha") or "").lower() != snapshot.head_sha
                or str(live_head.get("ref") or "").strip() != snapshot.head_ref.strip()
                or str(live_base.get("ref") or "") != snapshot.base_ref
                or (snapshot.base_sha and str(live_base.get("sha") or "").lower() != snapshot.base_sha)
                or not isinstance(live_head_repo, Mapping)
                or str(live_head_repo.get("full_name") or "").strip().lower() != slug
                or (snapshot.repo_id is not None and type(live_head_repo.get("id")) is int and live_head_repo["id"] != snapshot.repo_id)
                or live_pr.get("mergeable") is not True
                or str(live_pr.get("mergeable_state") or "").strip().lower() != "clean"):
            return False
        live_labels = tuple(str(it.get("name") or "") for it in (live_pr.get("labels") or ()) if isinstance(it, Mapping) and it.get("name"))
        if _resolve_labels_and_builder(live_labels) != builder_token:
            return False
        _needs_audit = lambda ls: {str(x).strip().lower() for x in ls if str(x).strip().lower().startswith("needs-") and str(x).strip().lower().endswith(("-audit", "-review"))}  # noqa: E731
        if not _needs_audit(live_labels).issubset(_needs_audit(snapshot.labels)):
            return False
        with self._policy_lock:
            if self._policy_generations.get(slug, 0) != snapshot_policy_gen:
                return False
        pr_title = " ".join(str(live_pr.get("title") or confirmed_pr.get("title") or "").splitlines()).strip() or f"PR #{snapshot.pr_number}"
        try:
            res = self._client.merge_pull_request(
                slug, snapshot.pr_number, sha=snapshot.head_sha,
                commit_title=f"{pr_title} (#{snapshot.pr_number})",
                commit_message=f"Auto-merged by Code Mower Cloud Gate.\n\nCODE_MOWER_BUILDER:{builder_token}",
                merge_method="squash",
            )
        except _FATAL_AUTH_ERRORS:
            raise
        except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError):
            return False
        if not isinstance(res, Mapping) or res.get("merged") is not True:
            return False
        # Head branch cleanup is intentionally delegated to GitHub's atomic
        # "Automatically delete head branches" repo setting because DELETE /git/refs
        # has no compare-and-delete precondition and cannot atomically guard against
        # concurrent pushes or stacked PRs.
        return True

    def _maybe_log_p2_cap_followup(self, snapshot: PullRequestSnapshot, confirmed_pr: Mapping[str, Any], *, verdict: GateVerdict, repo_mode: str, publish_context: str | None, snapshot_policy_gen: int, dry_run: bool = False, posted_graduation: list[bool] | None = None) -> tuple[PullRequestSnapshot, GateVerdict] | _HeadMoved:
        """Auto-file sanitized P2 follow-up issue + PR graduation comment in ``active_pr_ops``."""
        slug, profile, policy = snapshot.repo, self._client.profile, snapshot.repo_policy
        conf_head_repo = confirmed_pr.get("head", {}).get("repo") if isinstance(confirmed_pr.get("head"), Mapping) else None
        is_graduated_verdict, is_followup_pending = (verdict.state == "success" and verdict.reasons == ("p2_round_limit_graduated",)), (verdict.state == "pending" and verdict.reasons == ("p2_cap_followup_logging_required",))
        is_pr_ops = profile.name == "active_pr_ops" and profile.allows_pr_ops and self._client.token_provider.config.profile.name == "active_pr_ops"
        if (not is_graduated_verdict and not is_followup_pending) or (not is_pr_ops and not (is_graduated_verdict and policy is not None and type(policy.p2_followup_issue) is int)) or self._client.token_provider.is_halted_for(repo=slug) or not self._fetch_comments_metadata or snapshot.state != "open" or snapshot.draft or policy is None or policy.policy_error is not None or policy.p2_round_limit is None or policy.p2_limit_require_owner:
            return snapshot, verdict
        can_auto_log = is_pr_ops and not (dry_run or repo_mode != "active" or publish_context != GATE_STATUS_CONTEXT or policy.p2_followup_issue != "auto" or not {"create_p2_followup_issue", "post_p2_graduation_comment"}.issubset(profile.allowed_mutations) or not isinstance(conf_head_repo, Mapping) or str(conf_head_repo.get("full_name") or "").strip().lower() != slug or (snapshot.repo_id is not None and type(conf_head_repo.get("id")) is int and conf_head_repo["id"] != snapshot.repo_id))
        if is_followup_pending and not can_auto_log: return snapshot, verdict  # noqa: E701

        def _resolve_p2_ctx(snap: PullRequestSnapshot, pr_obj: Mapping[str, Any], *, require_config_bi: bool = False, check_lineage: bool = True) -> tuple[p2_cap.P2CapEvaluation, tuple[str, ...], tuple[str, ...], tuple[str, ...], Callable[[Mapping[str, Any]], bool] | None, tuple[str, ...]] | None:
            if snap.repo_policy is None: return None  # noqa: E701
            contribs: set[str] = set()
            if check_lineage:
                cfg = (snap.repo_policy.pr_ops_config if isinstance(snap.repo_policy.pr_ops_config, Mapping) else None) or {}
                if require_config_bi and "builder_identity" not in cfg: return None  # noqa: E701
                commits = self._client.list_pull_commits(slug, snap.pr_number)
                shas = [s for r in commits if isinstance(r, Mapping) and policy_parity._FULL_SHA_RE.fullmatch(s := str(r.get("sha") or "").strip().lower())]
                if type(exp_c := pr_obj.get("commits")) is not int or exp_c < 1 or len(commits) != exp_c or len(set(shas)) != exp_c or shas[-1] != snap.head_sha.lower() or any(not isinstance(r.get("commit"), Mapping) or not isinstance(r["commit"].get("message"), str) for r in commits): return None  # noqa: E701
                owners, lin_cfg = policy_parity.merge_decision_authorities(snap.repo_policy.owner_logins, snap.owner_logins), (cfg if "builder_identity" in cfg else {"builder_identity": policy_parity.policy_spec._canonical_builder_identity()})
                _, lin = pr_ops_parity.lib.lineage_decision(pr_ops_parity.lineage_core.Target(slug, snap.pr_number, snap.head_ref, snap.head_sha.lower()), pr_ops_parity.lib.lineage_identity(lin_cfg), pr_ops_parity.lineage_core.Authorities(policy_parity.effective_decision_authorities(snap, owners=owners)), pr_ops_parity.lineage_core.History(list(snap.comments)), author=snap.author, labels=snap.labels, commit_messages=tuple(r["commit"]["message"] for r in commits))
                if lin.status != "ready": return None  # noqa: E701
                contribs = {n for raw in (*_builder_vendors(snap.labels), *lin.contributors, lin.current_writer or "") if (n := _normalize_audit_lane(raw)) and n != "human"}
            _excl = lambda ln: ln in contribs or any(vendor_families.same_vendor_family(ln, b) for b in contribs)  # noqa: E731
            ehv = extract_exact_head_audit_verdicts(snap, trusted_audit_app_slugs=self._trusted_audit_app_slugs, trusted_audit_creators=self._trusted_audit_creators)
            sl, cl = validate_trusted_audit_identities(trusted_audit_app_slugs=self._trusted_audit_app_slugs, trusted_audit_creators=self._trusted_audit_creators)
            pa = str(snap.author or "").strip().lower()
            itcr = (lambda r: _is_trusted_audit_check_run(r, pr_author=pa, trusted_creators_lower=cl, trusted_app_slugs_lower=sl)) if sl else None
            bsevs = policy_parity.effective_snapshot_blocker_severities(snap, _snapshot_changed_paths(snap))
            _, _, p2e, pbl = policy_parity.collect_publication_signals(snap, trusted_audit_authors=DEFAULT_TRUSTED_AUDIT_AUTHORS, exact_head_verdicts=ehv, collect_p2_history=True, parse_binding=_parse_publication_comment_binding, is_attested=_is_publication_comment_attested, norm_lane=_normalize_audit_product_lane, allow_solo_owner_self=_has_recognized_agent_builder_provenance(snap.labels), repo_owner=slug.split("/", 1)[0].lower() if "/" in slug else "", is_trusted_check_run=itcr, blocker_severities=bsevs)
            blk_lanes = sorted(ln for ln, st in ehv.items() if st == "blocked")
            if any(_excl(ln) for ln in blk_lanes): return None  # noqa: E701
            extra_lbls, p2e_filt, prot_p = set(snap.labels) | {f"builder:{v}" for v in contribs}, tuple(e for e in p2e if not _excl(e.lane)), tuple(dict.fromkeys((*DEFAULT_PROTECTED_PATH_PREFIXES, *snap.repo_policy.protected_paths)))
            c = _compute_p2_cap_context(snap, label_set=extra_lbls, blocked_head_lanes=blk_lanes, pub_blocked_lanes=pbl, exact_head_verdicts=ehv, p2_entries=p2e_filt, require_changed_files=True, protected_paths=prot_p, has_test_integrity_approval=snap.owner_approved, trusted_audit_creators=self._trusted_audit_creators)
            if not isinstance(c, tuple) or c[1] or not c[0].eligible or c[0].require_owner or not c[2]: return None  # noqa: E701
            if (extra_lbls != set(snap.labels) or len(p2e_filt) != len(p2e)) and (not isinstance(bc := _compute_p2_cap_context(snap, label_set=set(snap.labels), blocked_head_lanes=blk_lanes, pub_blocked_lanes=pbl, exact_head_verdicts=ehv, p2_entries=p2e, require_changed_files=True, protected_paths=prot_p, has_test_integrity_approval=snap.owner_approved, trusted_audit_creators=self._trusted_audit_creators), tuple) or bc[0] != c[0]): return None  # noqa: E701
            return (c[0], tuple(blk_lanes), c[2], c[3], itcr, bsevs)

        def _valid_logged_issue(ref: int | str | None, *, eval_obj: p2_cap.P2CapEvaluation, snap: PullRequestSnapshot, trusted: Sequence[str]) -> bool:
            if snap.repo_policy is None or (pfi := snap.repo_policy.p2_followup_issue) is None: return True  # noqa: E701
            m_ref = re.fullmatch(r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#([1-9][0-9]*)", ref.strip()) if isinstance(ref, str) else None
            ref_num = ref if (type(ref) is int and ref > 0) else (int(m_ref.group(2)) if (m_ref is not None and (not m_ref.group(1) or m_ref.group(1).lower() == slug)) else None)
            return ref_num is not None and (type(pfi) is not int or ref_num == pfi) and self._client.verify_p2_followup_issue(slug, ref_num, pr_number=snap.pr_number, head_sha=snap.head_sha, remaining_finding_ids=eval_obj.remaining_finding_ids, trusted_authors=trusted)
        def _guard_graduated(snap: PullRequestSnapshot, pr_obj: Mapping[str, Any], v: GateVerdict) -> tuple[PullRequestSnapshot, GateVerdict]:
            if v.state != "success" or v.reasons != ("p2_round_limit_graduated",): return snap, v  # noqa: E701
            if (ctx := _resolve_p2_ctx(snap, pr_obj, check_lineage=is_pr_ops)) is None: return snap, GateVerdict(snap.repo, snap.pr_number, snap.head_sha, "failure", f"Audit blocked: P2 graduation rejected by builder lineage on {snap.head_sha[:7]}.", reasons=("audit_blocked",))  # noqa: E701
            bot_g = str(getattr(self._client, "status_creator_login", None) or snap.app_bot_login or "").strip().lower()
            trusted_g = tuple(dict.fromkeys((*ctx[3], *([bot_g] if bot_g else []))))
            hit = policy_parity.find_winning_p2_graduation_marker(ctx[0], comments=snap.comments, pr_number=snap.pr_number, head_sha=snap.head_sha, trusted_authors=trusted_g, base_ref=snap.base_ref, base_sha=snap.base_sha, latest_base_change_at=snap.latest_base_change_at)
            if hit is None or not _valid_logged_issue(hit[1], eval_obj=ctx[0], snap=snap, trusted=trusted_g): return snap, GateVerdict(snap.repo, snap.pr_number, snap.head_sha, "pending", f"P2 cap {ctx[0].counted_rounds}/{ctx[0].limit} follow-up issue unavailable on {snap.head_sha[:7]}.", reasons=("p2_cap_followup_logging_required",))  # noqa: E701
            return snap, v
        if is_graduated_verdict:
            try: g_snap, g_verdict = _guard_graduated(snapshot, confirmed_pr, verdict)  # noqa: E701
            except _FATAL_AUTH_ERRORS: raise  # noqa: E701
            except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError):
                return snapshot, GateVerdict(snapshot.repo, snapshot.pr_number, snapshot.head_sha, "pending", f"P2 graduation lineage verification unavailable for {snapshot.head_sha[:7]}.", reasons=("p2_graduation_lineage_unverified",))
            if g_verdict.reasons != ("p2_cap_followup_logging_required",) or not can_auto_log: return g_snap, g_verdict  # noqa: E701
            verdict = g_verdict
        with self._policy_lock:
            if self._policy_generations.get(slug, 0) != snapshot_policy_gen or slug in self._p2_followup_identity_mismatch_repos: return snapshot, verdict  # noqa: E701

        def _live_pr_unchanged(pr_obj: Any, ref_pr: Mapping[str, Any]) -> bool:
            if not isinstance(pr_obj, Mapping) or str(pr_obj.get("state") or "").strip().lower() != "open" or bool(pr_obj.get("draft", False)) or bool(pr_obj.get("merged_at")): return False  # noqa: E701
            lh, lb = (pr_obj.get("head") if isinstance(pr_obj.get("head"), Mapping) else {}), (pr_obj.get("base") if isinstance(pr_obj.get("base"), Mapping) else {})
            lhr = lh.get("repo") if isinstance(lh.get("repo"), Mapping) else None
            return str(lh.get("sha") or "").strip().lower() == snapshot.head_sha.lower() and bool(snapshot.base_ref.strip()) and str(lb.get("ref") or "").strip() == snapshot.base_ref.strip() and bool(snapshot.base_sha.strip()) and str(lb.get("sha") or "").strip().lower() == snapshot.base_sha.lower() and isinstance(lhr, Mapping) and str(lhr.get("full_name") or "").strip().lower() == slug and (snapshot.repo_id is None or type(lhr.get("id")) is not int or lhr["id"] == snapshot.repo_id) and _pr_metadata_fingerprint(pr_obj) == _pr_metadata_fingerprint(ref_pr)

        def _drift_event(pr_obj: Any = None) -> _HeadMoved:
            lh = pr_obj.get("head") if isinstance(pr_obj, Mapping) and isinstance(pr_obj.get("head"), Mapping) else {}
            lr = (pr_obj.get("base") or {}).get("repo") if isinstance(pr_obj, Mapping) and isinstance(pr_obj.get("base"), Mapping) else None
            live_sha, rid = str(lh.get("sha") or "").strip().lower(), (lr["id"] if isinstance(lr, Mapping) and type(lr.get("id")) is int and lr["id"] > 0 else snapshot.repo_id)
            return _HeadMoved(head_sha=live_sha, repo_id=rid, reason="head_moving") if (live_sha and live_sha != snapshot.head_sha.lower()) else _HeadMoved(head_sha=snapshot.head_sha, repo_id=rid, reason="pr_metadata_drifted")

        def _refresh_confirmed() -> tuple[PullRequestSnapshot, GateVerdict, Mapping[str, Any]] | _HeadMoved:
            cur_pr = self._client.get_pull_request(slug, snapshot.pr_number)
            if not _live_pr_unchanged(cur_pr, confirmed_pr): return _drift_event(cur_pr)  # noqa: E701
            fresh_snap, cur_pr2 = self._build_snapshot(slug, cur_pr), self._client.get_pull_request(slug, snapshot.pr_number)
            ov_bad = fresh_snap.invalid_gate_override_reason is None and bool(self._gate_override_label) and bool(fresh_snap.owner_logins) and any(lbl.strip().lower() == self._gate_override_label for lbl in fresh_snap.labels) and not has_exact_head_owner_gate_override(self._client.list_issue_timeline(slug, snapshot.pr_number), labels=fresh_snap.labels, head_sha=fresh_snap.head_sha, owner_logins=fresh_snap.owner_logins, override_label=self._gate_override_label, pr_author=fresh_snap.author, repo=fresh_snap.repo)
            if ov_bad or not _live_pr_unchanged(cur_pr2, cur_pr) or fresh_snap.repo_policy != policy or self._effective_publish_context(slug, self.publish_context_for_repo(slug), fresh_snap.repo_policy) != GATE_STATUS_CONTEXT: return _drift_event(cur_pr2)  # noqa: E701
            with self._policy_lock:
                if self._policy_generations.get(slug, 0) != snapshot_policy_gen: return _drift_event(cur_pr2)  # noqa: E701
            return fresh_snap, self._evaluator(fresh_snap), cur_pr2

        client_bot, snap_bot = str(getattr(self._client, "status_creator_login", None) or "").strip().lower(), str(snapshot.app_bot_login or "").strip().lower()
        if (client_bot and snap_bot and client_bot != snap_bot) or not (bot_login := client_bot or snap_bot):
            LOGGER.warning("Cloud Gate auto P2 follow-up skipped for %s#%d: app bot login unknown or mismatched", slug, snapshot.pr_number); return snapshot, verdict  # noqa: E702

        try:
            with _p2_followup_pr_lock(slug, snapshot.pr_number):
                with self._policy_lock:
                    if slug in self._p2_followup_identity_mismatch_repos: return snapshot, verdict  # noqa: E701
                if isinstance(pre_issue := _refresh_confirmed(), _HeadMoved): return pre_issue  # noqa: E701
                live_snap, live_verdict = _guard_graduated(pre_issue[0], pre_issue[2], pre_issue[1]); live_pr = pre_issue[2]  # noqa: E702
                if live_verdict.state != "pending" or live_verdict.reasons != ("p2_cap_followup_logging_required",): return live_snap, live_verdict  # noqa: E701
                if (live_ctx := _resolve_p2_ctx(live_snap, live_pr, require_config_bi=True)) is None: return live_snap, live_verdict  # noqa: E701
                p2_eval, trusted_live = live_ctx[0], tuple(dict.fromkeys((*live_ctx[3], bot_login)))
                if not live_snap.base_ref.strip() or not live_snap.base_sha.strip(): return live_snap, live_verdict  # noqa: E701
                store, norm_fids, claim_tok, iss_tok, issue_number = self._state_store, tuple(p2_cap._normalize_finding_ids(p2_eval.remaining_finding_ids)), None, None, None
                f_dig, iss_dig = hashlib.sha256("\0".join((*norm_fids, live_snap.base_ref.strip(), live_snap.base_sha.strip().lower(), str(live_snap.latest_base_change_at or "").strip(), str(p2_eval.counted_rounds), str(p2_eval.limit))).encode()).hexdigest(), f"issue:{hashlib.sha256('\0'.join(norm_fids).encode()).hexdigest()}"
                grad_key, issue_key = ("g", slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig), ("i", slug, snapshot.pr_number, snapshot.head_sha.lower(), norm_fids)
                def _mem_put(k: Any, v: Any) -> None:
                    with self._policy_lock: self._p2_graduated_claims[k] = v; (self._p2_graduated_claims.popitem(last=False) if len(self._p2_graduated_claims) > 1024 else None)  # noqa: E701,E702
                win_live = policy_parity.find_winning_p2_graduation_marker(p2_eval, comments=live_snap.comments, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, trusted_authors=trusted_live, base_ref=live_snap.base_ref, base_sha=live_snap.base_sha, latest_base_change_at=live_snap.latest_base_change_at)
                def _grad_comment_live(cid: int) -> bool:
                    if (win_live is not None and win_live[0] is not None and cid <= win_live[0]) or (c := self._client.get_issue_comment(slug, cid)) is None or (isinstance(iu := c.get("issue_url"), str) and iu.strip() and not iu.rstrip("/").endswith(f"/issues/{snapshot.pr_number}")): return False  # noqa: E701
                    return (hit := policy_parity.find_winning_p2_graduation_marker(p2_eval, comments=(c,), pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, trusted_authors=trusted_live, base_ref=live_snap.base_ref, base_sha=live_snap.base_sha, latest_base_change_at=live_snap.latest_base_change_at)) is not None and _valid_logged_issue(hit[1], eval_obj=p2_eval, snap=live_snap, trusted=trusted_live)
                if store is None:
                    with self._policy_lock: mem_grad, mem_issue = self._p2_graduated_claims.get(grad_key), self._p2_graduated_claims.get(issue_key)  # noqa: E701
                    if mem_grad is not None and (((not is_graduated_verdict or mem_grad[0] == 0) and self._clock() < mem_grad[1]) or (mem_grad[0] > 0 and _grad_comment_live(mem_grad[0]))): (posted_graduation.append(True) if posted_graduation is not None else None); return live_snap, live_verdict  # noqa: E701,E702
                    if mem_grad is not None:
                        with self._policy_lock: (self._p2_graduated_claims.pop(grad_key, None) if self._p2_graduated_claims.get(grad_key) == mem_grad else None)  # noqa: E701
                    if isinstance(mem_issue, tuple):
                        if self._clock() < mem_issue[1]: (posted_graduation.append(True) if posted_graduation is not None else None); return live_snap, live_verdict  # noqa: E701,E702
                        with self._policy_lock: (self._p2_graduated_claims.pop(issue_key, None) if self._p2_graduated_claims.get(issue_key) == mem_issue else None)  # noqa: E701
                    elif mem_issue is not None and self._client.verify_p2_followup_issue(slug, mem_issue, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=p2_eval.remaining_finding_ids, trusted_authors=trusted_live): issue_number = mem_issue  # noqa: E701
                    elif mem_issue is not None:
                        with self._policy_lock: (self._p2_graduated_claims.pop(issue_key, None) if self._p2_graduated_claims.get(issue_key) == mem_issue else None)  # noqa: E701
                def _rel_iss(clear_num: int | None = None) -> None:
                    nonlocal iss_tok
                    if store is not None and iss_tok is not None: store.release_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, iss_tok, clear_issue_number=clear_num); iss_tok = None  # noqa: E701,E702
                def _rel(clear_num: int | None = None) -> None:
                    _rel_iss(clear_num)
                    if store is not None and claim_tok is not None: store.release_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, clear_issue_number=clear_num)  # noqa: E701
                _claim_ok = lambda: store is None or (claim_tok is not None and store.verify_p2_followup_claim(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, now=self._clock()) and (iss_tok is None or store.verify_p2_followup_claim(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, iss_tok, now=self._clock())))  # noqa: E731
                def _policy_ok() -> bool:
                    with self._policy_lock: return self._policy_generations.get(slug, 0) == snapshot_policy_gen and slug not in self._p2_followup_identity_mismatch_repos and self._effective_publish_context(slug, self.publish_context_for_repo(slug), policy) == GATE_STATUS_CONTEXT and not self._client.token_provider.is_halted_for(repo=slug)  # noqa: E701
                if store is not None:
                    claim_tok, claimed_issue, done_cid = store.claim_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, now=self._clock(), allow_completed_check=is_graduated_verdict)
                    if claim_tok is None and done_cid is not None and not _grad_comment_live(done_cid): claim_tok, claimed_issue, _ = store.claim_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, now=self._clock(), clear_comment_id=done_cid, allow_completed_check=is_graduated_verdict)  # noqa: E701
                    if claim_tok is None: (posted_graduation.append(True) if posted_graduation is not None else None); return live_snap, live_verdict  # noqa: E701,E702
                    if claimed_issue is not None and self._client.verify_p2_followup_issue(slug, claimed_issue, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=p2_eval.remaining_finding_ids, trusted_authors=trusted_live): issue_number = claimed_issue  # noqa: E701
                    if issue_number is None:
                        iss_tok, shared_issue, _ = store.claim_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, now=self._clock())
                        if iss_tok is None: _rel(); (posted_graduation.append(True) if posted_graduation is not None else None); return live_snap, live_verdict  # noqa: E701,E702
                        if shared_issue is not None and shared_issue != claimed_issue and self._client.verify_p2_followup_issue(slug, shared_issue, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=p2_eval.remaining_finding_ids, trusted_authors=trusted_live): issue_number = shared_issue; store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, issue_number); _rel_iss()  # noqa: E701,E702
                if issue_number is None:
                    issue_number, lookup_truncated = self._client.find_p2_followup_issue(slug, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=p2_eval.remaining_finding_ids, trusted_authors=trusted_live)
                    if issue_number is None and lookup_truncated:
                        _rel(); LOGGER.warning("Cloud Gate auto P2 follow-up deferred for %s#%d: open follow-up issue search truncated", slug, snapshot.pr_number); return live_snap, live_verdict  # noqa: E702
                    if issue_number is not None:
                        if store is not None: (store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, iss_tok, issue_number) if iss_tok is not None else None); (store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, issue_number) if claim_tok is not None else None); _rel_iss()  # noqa: E701,E702
                        else: _mem_put(issue_key, issue_number)  # noqa: E701
                if issue_number is None:
                    if isinstance(pre_cr := _refresh_confirmed(), _HeadMoved): _rel(); return pre_cr  # noqa: E701,E702
                    if (cr_v := _guard_graduated(pre_cr[0], pre_cr[2], pre_cr[1])[1]).state != "pending" or cr_v.reasons != ("p2_cap_followup_logging_required",): _rel(); return pre_cr[0], cr_v  # noqa: E701,E702
                    if (cr_ctx := _resolve_p2_ctx(pre_cr[0], pre_cr[2], require_config_bi=True)) is None or cr_ctx[0] != p2_eval or not _policy_ok(): _rel(); return _drift_event(pre_cr[2])  # noqa: E701,E702
                    if not _claim_ok(): _rel(); return live_snap, live_verdict  # noqa: E701,E702
                    findings = _extract_p2_followup_findings(pre_cr[0], remaining_ids=cr_ctx[0].remaining_finding_ids, blocked_lanes=cr_ctx[1], is_trusted_check_run=cr_ctx[4], blocker_severities=cr_ctx[5])
                    try: created = self._client.create_issue(slug, title=f"Code Mower P2 follow-up: PR #{snapshot.pr_number} ({snapshot.head_sha[:12]})", body=_format_p2_followup_issue_body(repo_slug=slug, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, evaluation=cr_ctx[0], findings=findings), labels=(p2_cap.P2_FOLLOWUP_LABEL,), halt_on_forbidden=False)  # noqa: E701
                    except GitHubAPIError as exc:
                        if exc.status in {400, 403, 404, 422}: _rel()  # noqa: E701
                        elif store is None: _mem_put(issue_key, (0, self._clock() + 120.0))  # noqa: E701
                        raise
                    if store is not None: (store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), iss_dig, iss_tok, created["number"]) if iss_tok is not None else None); (store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, created["number"]) if claim_tok is not None else None)  # noqa: E701,E702
                    created_login = str(((created.get("user") or {}).get("login")) or "").strip().lower()
                    if created_login != bot_login or created_login not in {a.strip().lower() for a in trusted_live}:
                        with self._policy_lock: self._p2_followup_identity_mismatch_repos.add(slug)  # noqa: E701
                        _rel(); LOGGER.warning("Cloud Gate auto P2 follow-up halted for %s#%d: created issue author %r != expected bot login %r", slug, snapshot.pr_number, created_login, bot_login); return live_snap, live_verdict  # noqa: E702
                    issue_number = created["number"]; (_rel_iss() if store is not None else _mem_put(issue_key, issue_number))  # noqa: E702
                if isinstance(pre_post := _refresh_confirmed(), _HeadMoved): _rel(); return pre_post  # noqa: E701,E702
                if (pp_v := _guard_graduated(pre_post[0], pre_post[2], pre_post[1])[1]).state != "pending" or pp_v.reasons != ("p2_cap_followup_logging_required",): _rel(); return pre_post[0], pp_v  # noqa: E701,E702
                pre_ctx = _resolve_p2_ctx(pre_post[0], pre_post[2], require_config_bi=True)
                if pre_ctx is None or pre_ctx[0] != p2_eval or not self._client.verify_p2_followup_issue(slug, issue_number, pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, remaining_finding_ids=pre_ctx[0].remaining_finding_ids, trusted_authors=trusted_live) or not _policy_ok():
                    _rel(); return _drift_event(pre_post[2])  # noqa: E702
                if not pre_post[0].base_ref.strip() or not pre_post[0].base_sha.strip() or not _claim_ok(): _rel(); return pre_post[0], pp_v  # noqa: E701,E702
                grad_comment_body = p2_graduation.format_p2_graduation_comment(pr_number=snapshot.pr_number, head_sha=snapshot.head_sha, evaluation=pre_ctx[0], followup_issue_ref=f"#{issue_number}", base_ref=pre_post[0].base_ref.strip(), base_sha=pre_post[0].base_sha.strip())
                try: posted = self._client.post_managed_issue_comment(slug, snapshot.pr_number, grad_comment_body, halt_on_forbidden=False, allow_retry=False)  # noqa: E701
                except GitHubAPIError as exc:
                    if exc.status in {400, 403, 404, 422}: _rel()  # noqa: E701
                    elif store is None: _mem_put(grad_key, (0, self._clock() + 120.0))  # noqa: E701
                    raise
                if (posted_login := str(((posted.get("user") or {}).get("login")) or "").strip().lower()) and posted_login != bot_login:
                    with self._policy_lock: self._p2_followup_identity_mismatch_repos.add(slug)  # noqa: E701
                    _rel(); LOGGER.warning("Cloud Gate auto P2 follow-up halted for %s#%d: comment author %r != expected bot login %r", slug, snapshot.pr_number, posted_login, bot_login); return pre_post[0], pp_v  # noqa: E702
                cid = raw_cid if type(raw_cid := posted.get("id")) is int and raw_cid >= 1 else 1
                if store is not None and claim_tok is not None: store.complete_p2_followup(slug, snapshot.pr_number, snapshot.head_sha.lower(), f_dig, claim_tok, issue_number, comment_id=cid, now=self._clock())  # noqa: E701
                elif store is None: _mem_put(grad_key, (cid, self._clock() + 120.0))  # noqa: E701
                if posted_graduation is not None: posted_graduation.append(True)  # noqa: E701
                if isinstance(post := _refresh_confirmed(), _HeadMoved): return post  # noqa: E701
                return _guard_graduated(post[0], post[2], post[1])
        except _FATAL_AUTH_ERRORS: raise  # noqa: E701
        except (GitHubAPIError, GitHubAppAuthError, PermissionProfileError, ValueError, GateStateStoreError, sqlite3.Error) as exc:
            LOGGER.warning("Cloud Gate auto P2 follow-up logging failed for %s#%d (%s): %s", slug, snapshot.pr_number, snapshot.head_sha[:12], exc); return snapshot, verdict  # noqa: E702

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

                    peer_verdicts, incomplete_peers = (
                        self._collect_live_shared_head_peer_verdicts(
                            slug,
                            pr_number,
                            snapshot.head_sha,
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
                        ops_res = self._reconcile_active_pr_ops(snapshot, confirmed_pr, source=source, delivery_id=delivery_id,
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
                raw_result, passes, coalesced = (_evaluate_fresh_once(), 1, False) if effective_dry_run else self._coordinator.run(
                    coord_key, _evaluate_fresh_once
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

        halted = self._client.token_provider.is_halted
        return PollSweepReport(
            schema="code_mower.githubAppPollSweep.v1",
            profile=self._client.profile.name,
            observed_at=observed_at,
            halted=halted,
            repositories=tuple(repo_results),
            owner_action=self._client.token_provider.owner_action,
        )
