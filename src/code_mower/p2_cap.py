"""Bounded P2 round limit counter, graduation evaluator, and audit-trail formatters (#1252)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from typing import Iterable, Sequence

from .audit_publication import (
    FINDING_ID_RE,
    REDACTED_PATH,
    REDACTED_VALUE,
    contains_unsafe_finding_text,
    sanitize_finding_file,
    sanitize_finding_title,
)
from .config import DEFAULT_P2_LIMIT_REQUIRE_OWNER, DEFAULT_P2_ROUND_LIMIT

P2_CAP_GRADUATION_MARKER_PREFIX = "<!-- CODE_MOWER_P2_CAP_GRADUATED:"
P2_FOLLOWUP_LABEL = "code-mower:p2-followup"
_SAFE_SHA_RE = re.compile(r"^[A-Fa-f0-9]{7,64}$")
_STABLE_FINDING_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}:[0-9a-f]{6,24}$")
_SAFE_ISSUE_REF_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[1-9][0-9]*$")
_SAFE_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _check_int(value: object, name: str, *, min_value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        raise ValueError(f"{name} must be a {'positive integer' if min_value == 1 else f'integer >= {min_value}'}")
    return value


def _check_sha(head_sha: str) -> str:
    sha = head_sha.strip().lower() if isinstance(head_sha, str) else ""
    if not _SAFE_SHA_RE.fullmatch(sha):
        raise ValueError("head_sha must be a 7-64 character hexadecimal SHA")
    return sha


def _parse_timestamp(value: str) -> tuple[int, float]:
    text = value.strip()
    if not text:
        return (0, 0.0)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return (0, 0.0)
    return (1, (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp())


def _sanitize_single_line(value: str) -> str:
    return " ".join(_CONTROL_CHARS_RE.sub(" ", str(value)).split())


def _valid_finding_id(value: object, *, stable_only: bool = False) -> str | None:
    if not isinstance(value, str):
        raise ValueError("finding_ids entries must be strings")
    text = value.strip()
    pattern = _STABLE_FINDING_ID_RE if stable_only else FINDING_ID_RE
    if not text or pattern.fullmatch(text) is None or contains_unsafe_finding_text(text, check_high_entropy=False):
        return None
    return text


def _normalize_finding_ids(finding_ids: Iterable[str], *, stable_only: bool = False) -> tuple[str, ...]:
    return tuple(sorted({fid for item in finding_ids if (fid := _valid_finding_id(item, stable_only=stable_only)) is not None}))


def _escape_md_cell(value: str) -> str:
    return _sanitize_single_line(value).replace("|", r"\|").replace("`", "'")


@dataclass(frozen=True)
class AuditRoundRecord:
    """Single lane audit verdict recorded against a commit head SHA."""

    head_sha: str
    lane: str
    p0: int
    p1: int
    p2: int
    ci_passed: bool
    finding_ids: tuple[str, ...] = ()
    timestamp: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.head_sha, str) or not self.head_sha.strip():
            raise ValueError("head_sha must be a non-empty string")
        if not isinstance(self.lane, str) or not self.lane.strip():
            raise ValueError("lane must be a non-empty string")
        for name, val in (("p0", self.p0), ("p1", self.p1), ("p2", self.p2)):
            _check_int(val, name, min_value=0)
        if not isinstance(self.ci_passed, bool):
            raise ValueError("ci_passed must be a bool")
        if not isinstance(self.finding_ids, tuple) or any(not isinstance(f, str) for f in self.finding_ids):
            raise ValueError("finding_ids must be a tuple of strings")
        if not isinstance(self.timestamp, str):
            raise ValueError("timestamp must be a string")


@dataclass(frozen=True)
class P2CapEvaluation:
    """Result of evaluating bounded P2 graduation eligibility on the current head."""

    eligible: bool
    reason: str
    counted_rounds: int
    limit: int | None
    require_owner: bool
    remaining_finding_ids: tuple[str, ...]
    resolved_progress_count: int

    @property
    def owner_decision_required(self) -> bool:
        return self.reason == "owner_decision_required"


@dataclass(frozen=True)
class P2FollowupFinding:
    """Minimal sanitized P2 finding entry for follow-up issue logging."""

    finding_id: str
    file: str = ""
    line: int | None = None
    summary: str = ""
    lane: str = ""


@dataclass(frozen=True)
class _HeadSummary:
    head_sha: str
    lanes: frozenset[str]
    p0: int
    p1: int
    p2: int
    ci_passed: bool
    finding_ids: tuple[str, ...]
    lane_stable_ids: tuple[tuple[str, frozenset[str]], ...]
    has_complete_finding_ids: bool
    has_valid_timestamp: bool
    sort_key: tuple[tuple[int, float], int]


def _aggregate_heads(records: Sequence[AuditRoundRecord], required_lanes_norm: frozenset[str] | None) -> list[_HeadSummary]:
    per_head_lane: dict[str, dict[str, tuple[tuple[int, float], int, AuditRoundRecord]]] = {}
    head_first_seen: dict[str, tuple[tuple[int, float], int]] = {}
    for index, record in enumerate(records):
        sha, lane = record.head_sha.strip().lower(), record.lane.strip().lower()
        if required_lanes_norm is not None and lane not in required_lanes_norm:
            continue
        order_key = (_parse_timestamp(record.timestamp), index)
        prev = head_first_seen.get(sha)
        if prev is None or (order_key[0][0] == prev[0][0] and order_key < prev) or order_key[0][0] > prev[0][0]:
            head_first_seen[sha] = order_key
        lane_map = per_head_lane.setdefault(sha, {})
        existing = lane_map.get(lane)
        if existing is None or order_key >= (existing[0], existing[1]):
            lane_map[lane] = (order_key[0], index, record)
    summaries: list[_HeadSummary] = []
    for sha, lm in per_head_lane.items():
        lane_stable = {lane: frozenset(_normalize_finding_ids(e[2].finding_ids, stable_only=True)) for lane, e in lm.items()}
        summaries.append(
            _HeadSummary(
                sha, frozenset(lm), sum(e[2].p0 for e in lm.values()), sum(e[2].p1 for e in lm.values()),
                sum(e[2].p2 for e in lm.values()), all(e[2].ci_passed for e in lm.values()),
                _normalize_finding_ids(f for e in lm.values() for f in e[2].finding_ids),
                tuple((lane, lane_stable[lane]) for lane in sorted(lane_stable)),
                all(len(lane_stable[lane]) >= e[2].p2 for lane, e in lm.items()),
                all(e[0][0] == 1 for e in lm.values()),
                head_first_seen[sha],
            )
        )
    summaries.sort(key=lambda item: item.sort_key)
    return summaries


def evaluate_p2_cap(
    records: Sequence[AuditRoundRecord],
    *,
    p2_round_limit: int | None = DEFAULT_P2_ROUND_LIMIT,
    require_owner: bool = DEFAULT_P2_LIMIT_REQUIRE_OWNER,
    current_head_sha: str | None = None,
    required_lanes: Iterable[str] | None = None,
    current_ci_passed: bool | None = None,
) -> P2CapEvaluation:
    """Count anti-gaming P2-only rounds and evaluate graduation eligibility."""
    if p2_round_limit is not None:
        _check_int(p2_round_limit, "p2_round_limit", min_value=1)
    if not isinstance(require_owner, bool):
        raise ValueError("require_owner must be a bool")
    if current_ci_passed is not None and not isinstance(current_ci_passed, bool):
        raise ValueError("current_ci_passed must be a bool or None")
    required_lanes_norm: frozenset[str] | None = None
    if required_lanes is not None:
        cleaned = {lane.strip().lower() for lane in required_lanes if lane.strip()}
        if not cleaned:
            raise ValueError("required_lanes must not be empty when specified")
        required_lanes_norm = frozenset(cleaned)

    if current_head_sha is not None and (not isinstance(current_head_sha, str) or not current_head_sha.strip()):
        raise ValueError("current_head_sha must be a non-empty string")
    summaries = _aggregate_heads(records, required_lanes_norm)
    incomplete_head_timestamps = current_head_sha is None and any(not s.has_valid_timestamp for s in summaries)
    target_sha = "" if incomplete_head_timestamps else (
        current_head_sha.strip().lower() if current_head_sha is not None else (summaries[-1].head_sha if summaries else "")
    )
    current_summary: _HeadSummary | None = None
    considered: list[_HeadSummary] = []
    for summary in summaries:
        considered.append(summary)
        if summary.head_sha == target_sha:
            current_summary = summary
            break

    counted_rounds, resolved_progress_count = 0, 0
    prior_by_lane: dict[str, frozenset[str]] | None = None
    credited_resolved: set[tuple[str, str]] = set()
    for summary in considered:
        if not summary.has_valid_timestamp:
            continue
        if required_lanes_norm is not None and not required_lanes_norm.issubset(summary.lanes):
            continue
        effective_ci = summary.ci_passed and current_ci_passed if summary.head_sha == target_sha and current_ci_passed is not None else summary.ci_passed
        if not effective_ci or summary.p0 > 0 or summary.p1 > 0 or summary.p2 <= 0 or not summary.has_complete_finding_ids:
            continue
        current_by_lane = dict(summary.lane_stable_ids)
        if prior_by_lane is None:
            counted_rounds, prior_by_lane = 1, current_by_lane
        else:
            resolved = {
                (lane, fid)
                for lane, curr_ids in current_by_lane.items()
                if lane in prior_by_lane
                for fid in prior_by_lane[lane] - curr_ids
                if (lane, fid) not in credited_resolved
            }
            if resolved:
                counted_rounds += 1
                resolved_progress_count += len(resolved)
                credited_resolved.update(resolved)
            prior_by_lane.update(current_by_lane)

    remaining_ids = current_summary.finding_ids if current_summary is not None else ()

    def _result(eligible: bool, reason: str) -> P2CapEvaluation:
        return P2CapEvaluation(eligible, reason, counted_rounds, p2_round_limit, require_owner, remaining_ids, resolved_progress_count)

    if p2_round_limit is None:
        return _result(False, "p2_round_limit_disabled")
    if incomplete_head_timestamps:
        return _result(False, "current_head_sha_required")
    if current_summary is None:
        return _result(False, "current_head_not_audited")
    if required_lanes_norm is not None and not required_lanes_norm.issubset(current_summary.lanes):
        return _result(False, "missing_required_lanes")
    if current_summary.p0 > 0 or current_summary.p1 > 0:
        return _result(False, "p0_or_p1_present")
    effective_head_ci = current_summary.ci_passed if current_ci_passed is None else (current_summary.ci_passed and current_ci_passed)
    if not effective_head_ci:
        return _result(False, "ci_not_passed")
    if current_summary.p2 <= 0:
        return _result(False, "no_p2_findings")
    if not current_summary.has_complete_finding_ids:
        return _result(False, "incomplete_finding_ids")
    if counted_rounds < p2_round_limit:
        return _result(False, "below_p2_round_limit")
    return _result(False, "owner_decision_required") if require_owner else _result(True, "p2_round_limit_reached")


def format_p2_cap_graduation_marker(
    *, head_sha: str, counted_rounds: int, limit: int, followup_issue: int | str,
    remaining_finding_ids: Iterable[str] = (), pr_number: int | None = None,
) -> str:
    """Format an HTML-comment-safe attested graduation marker for PR comments."""
    sha = _check_sha(head_sha)
    _check_int(counted_rounds, "counted_rounds", min_value=1)
    _check_int(limit, "limit", min_value=1)
    if isinstance(followup_issue, int) and not isinstance(followup_issue, bool):
        issue_ref: int | str = _check_int(followup_issue, "followup_issue", min_value=1)
    elif isinstance(followup_issue, str) and _SAFE_ISSUE_REF_RE.fullmatch(followup_issue.strip()):
        issue_ref = followup_issue.strip()
    else:
        raise ValueError("followup_issue must be a positive integer or '#N' / 'owner/repo#N' reference")
    payload: dict[str, object] = {
        "counted_rounds": counted_rounds, "followup_issue": issue_ref, "head_sha": sha,
        "limit": limit, "remaining_finding_ids": list(_normalize_finding_ids(remaining_finding_ids)),
    }
    if pr_number is not None:
        payload["pr_number"] = _check_int(pr_number, "pr_number", min_value=1)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"{P2_CAP_GRADUATION_MARKER_PREFIX} {encoded} -->"


def format_p2_followup_markdown(
    *, repo_slug: str, pr_number: int, head_sha: str, evaluation: P2CapEvaluation,
    findings: Sequence[P2FollowupFinding] = (),
) -> str:
    """Render a sanitized Markdown audit-trail section for the P2 follow-up issue."""
    if not isinstance(repo_slug, str) or not _SAFE_REPO_SLUG_RE.fullmatch(repo_slug.strip()):
        raise ValueError("repo_slug must be a valid 'owner/repo' slug")
    _check_int(pr_number, "pr_number", min_value=1)
    sha = _check_sha(head_sha)
    limit_text = str(evaluation.limit) if evaluation.limit is not None else "disabled"
    mode = "owner decision required" if evaluation.require_owner else "autonomous graduation"
    lines = [
        f"### PR #{pr_number} — P2 cap graduation (`{sha[:12]}`)", "",
        f"- **Repository:** `{_escape_md_cell(repo_slug)}`", f"- **Pull Request:** #{pr_number}",
        f"- **Head SHA:** `{sha}`",
        f"- **Counted P2 rounds:** {evaluation.counted_rounds}/{limit_text} (resolved across rounds: {evaluation.resolved_progress_count})",
        f"- **Policy mode:** {mode}", "",
    ]
    if findings:
        lines.extend(["| Finding ID | Lane | Location | Summary |", "| --- | --- | --- | --- |"])
        for item in findings:
            fid = _valid_finding_id(item.finding_id) or REDACTED_VALUE
            loc = sanitize_finding_file(item.file) if item.file.strip() else "-"
            if loc not in {"-", REDACTED_PATH} and isinstance(item.line, int) and not isinstance(item.line, bool) and item.line > 0:
                loc = f"{loc}:{item.line}"
            summary = sanitize_finding_title(item.summary) if item.summary.strip() else "-"
            lines.append(f"| `{fid}` | {_escape_md_cell(item.lane) or '-'} | `{_escape_md_cell(loc)}` | {_escape_md_cell(summary)} |")
    elif safe_ids := _normalize_finding_ids(evaluation.remaining_finding_ids):
        lines.append("**Remaining P2 finding IDs:**")
        lines.extend(f"- `{fid}`" for fid in safe_ids)
    else:
        lines.append("_No remaining P2 finding IDs recorded._")
    return "\n".join(lines) + "\n"
