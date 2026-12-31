"""Metadata-only data models and entry normalizers for GitHub App reconciliation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import KW_ONLY, dataclass, field
from typing import Any

from . import policy_parity
from .auth import OwnerActionDiagnostic
from .client import StatusPublishResult
from .dispatcher import DispatchReceipt
from .profiles import GATE_STATUS_CONTEXT

DEFAULT_GATE_OVERRIDE_LABEL = "gate:override"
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
    _: KW_ONLY
    default_branch: str = ""
    changed_files: tuple[ChangedFileMetadata | Mapping[str, Any] | tuple[Any, ...] | str, ...] | None = None
    changed_files_incomplete: bool = False
    check_runs: tuple[Mapping[str, Any], ...] = ()
    commit_statuses: tuple[Mapping[str, Any], ...] = ()
    comments: tuple[Mapping[str, Any], ...] = ()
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
    external_bot_verified: bool = False
    pr_title: str | None = None
    control_plane_decisions: tuple[Mapping[str, Any], ...] = ()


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
    p2_round: int | None = None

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
        if self.p2_round is not None:
            payload["p2_round"] = self.p2_round
        return payload


GateEvaluator = Callable[[PullRequestSnapshot], GateVerdict]


@dataclass(frozen=True)
class _HeadMoved:
    """Internal sentinel when PR head or gate-relevant PR metadata drifts mid-evaluation."""

    head_sha: str
    repo_id: int | None
    reason: str = "head_moving"


@dataclass(frozen=True)
class PrReconcileResult:
    """Structured outcome of reconciling a single PR."""

    repo: str
    pr_number: int
    head_sha: str
    source: str
    profile: str
    status: str  # "published" | "skipped_unchanged" | "skipped_fresh" | "deferred_rate_limit" | "shadow_observed" | "pr_closed" | "halted" | "quarantined" | "error" | "head_moving" | "dispatched"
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


__all__ = [
    "ChangedFileMetadata",
    "DEFAULT_GATE_OVERRIDE_LABEL",
    "GateEvaluator",
    "GateVerdict",
    "PollSweepReport",
    "PrReconcileResult",
    "PullRequestSnapshot",
    "RepoPollResult",
    "WebhookHandleResult",
]
