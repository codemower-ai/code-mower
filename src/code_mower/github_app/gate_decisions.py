"""Stateless gate-decision helpers for GitHub App reconciliation.

Covers protected-path matching, test-integrity guards, advisory PR budget
evaluation, and deterministic shared-``HEAD`` verdict aggregation.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .. import pr_budget
from .models import (
    ChangedFileMetadata,
    GateVerdict,
    PullRequestSnapshot,
    _normalize_changed_file_entry,
)

DEFAULT_PROTECTED_PATH_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    ".github/CODEOWNERS",
    "CODEOWNERS",
    ".code-mower/",
)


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
