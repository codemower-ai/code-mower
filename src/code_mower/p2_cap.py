"""Bounded P2 round limit counter, graduation evaluator, and audit-trail formatters (#1252)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from typing import Iterable, Sequence

from .audit_publication import FINDING_ID_RE, REDACTED_PATH, REDACTED_VALUE, contains_unsafe_finding_text, sanitize_finding_file, sanitize_finding_title
try:
    from .config import DEFAULT_P2_LIMIT_REQUIRE_OWNER, DEFAULT_P2_ROUND_LIMIT, SAFE_IDENTIFIER_RE
except ImportError:  # pragma: no cover - standalone tools/ copy fallback
    DEFAULT_P2_ROUND_LIMIT, DEFAULT_P2_LIMIT_REQUIRE_OWNER = 6, False
    SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

P2_CAP_GRADUATION_MARKER_PREFIX = "<!-- CODE_MOWER_P2_CAP_GRADUATED:"
P2_FOLLOWUP_LABEL = "code-mower:p2-followup"
_FULL_SHA_RE = re.compile(r"^[A-Fa-f0-9]{40}$")
_STABLE_FINDING_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}:[0-9a-f]{6,24}$")
_SAFE_ISSUE_REF_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[1-9][0-9]*$")
_SAFE_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_TITLE_NORM_RE = re.compile(r"[^a-z0-9]+")


def _normalized_title(value: object) -> str:
    return " ".join(_TITLE_NORM_RE.sub(" ", str(value or "").lower()).split())


def _check_int(value: object, name: str, *, min_value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        raise ValueError(f"{name} must be a {'positive integer' if min_value == 1 else f'integer >= {min_value}'}")
    return value


def _check_sha(head_sha: object, *, name: str = "head_sha") -> str:
    sha = head_sha.strip().lower() if isinstance(head_sha, str) else ""
    if not _FULL_SHA_RE.fullmatch(sha):
        raise ValueError(f"{name} must be a 40-character hexadecimal SHA")
    return sha


def _check_lane(lane: object, name: str = "lane") -> str:
    if not isinstance(lane, str) or not SAFE_IDENTIFIER_RE.fullmatch(lane):
        raise ValueError(f"{name} must match [A-Za-z0-9][A-Za-z0-9_-]*")
    return lane


def _parse_timestamp(value: str) -> tuple[int, float]:
    if not (text := value.strip()):
        return (0, 0.0)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return (0, 0.0)
    return (1, (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp())


def _escape_md_cell(value: str) -> str:
    return " ".join(_CONTROL_CHARS_RE.sub(" ", str(value)).split()).replace("|", r"\|").replace("`", "'")


def _valid_finding_id(value: object, *, stable_only: bool = False) -> str | None:
    if not isinstance(value, str):
        raise ValueError("finding_ids entries must be strings")
    text = value.strip()
    pattern = _STABLE_FINDING_ID_RE if stable_only else FINDING_ID_RE
    return text if text and pattern.fullmatch(text) and not contains_unsafe_finding_text(text, check_high_entropy=False) else None


def _normalize_finding_ids(finding_ids: Iterable[str], *, stable_only: bool = False) -> tuple[str, ...]:
    return tuple(sorted({fid for item in finding_ids if (fid := _valid_finding_id(item, stable_only=stable_only)) is not None}))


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
    finding_files: tuple[tuple[str, str], ...] = ()
    changed_files: tuple[str, ...] = ()
    renamed_files: tuple[tuple[str, str], ...] = ()
    finding_titles: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        _check_sha(self.head_sha)
        _check_lane(self.lane)
        for name, val in (("p0", self.p0), ("p1", self.p1), ("p2", self.p2)):
            _check_int(val, name, min_value=0)
        if not isinstance(self.ci_passed, bool):
            raise ValueError("ci_passed must be a bool")
        if not isinstance(self.timestamp, str):
            raise ValueError("timestamp must be a string")
        for field, seq in (("finding_ids", self.finding_ids), ("changed_files", self.changed_files)):
            if not isinstance(seq, tuple) or any(not isinstance(item, str) for item in seq):
                raise ValueError(f"{field} must be a tuple of strings")
        for field, pairs in (("finding_files", self.finding_files), ("renamed_files", self.renamed_files), ("finding_titles", self.finding_titles)):
            if not isinstance(pairs, tuple) or any(not isinstance(p, tuple) or len(p) != 2 or not isinstance(p[0], str) or not isinstance(p[1], str) for p in pairs):
                raise ValueError(f"{field} must be a tuple of string pairs")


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
    head_sha: str = ""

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
    lane_file_counts: tuple[tuple[str, tuple[tuple[str, int], ...]], ...]
    lane_finding_files: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
    lane_finding_titles: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
    changed_files: frozenset[str]
    renamed_files: tuple[tuple[str, str], ...]
    has_complete_finding_ids: bool
    has_valid_timestamp: bool
    has_ambiguous_lane_order: bool
    sort_key: tuple[tuple[int, float], int]


def _lane_file_map(record: AuditRoundRecord) -> dict[str, str]:
    files, conflicting = {}, set()
    for raw_fid, raw_path in record.finding_files:
        fid = _valid_finding_id(raw_fid, stable_only=True)
        path = sanitize_finding_file(raw_path) if raw_path.strip() else REDACTED_PATH
        if fid is None or path == REDACTED_PATH:
            continue
        if fid in files and files[fid] != path:
            conflicting.add(fid)
        else:
            files[fid] = path
    return {fid: path for fid, path in files.items() if fid not in conflicting}


def _lane_title_map(record: AuditRoundRecord) -> dict[str, str]:
    titles, conflicting = {}, set()
    for raw_fid, raw_title in record.finding_titles:
        fid, title = _valid_finding_id(raw_fid, stable_only=True), _normalized_title(raw_title)
        if fid is None or not title:
            continue
        if fid in titles and titles[fid] != title:
            conflicting.add(fid)
        else:
            titles[fid] = title
    return {fid: title for fid, title in titles.items() if fid not in conflicting}


def _file_counts(stable_ids: frozenset[str], file_map: dict[str, str]) -> tuple[tuple[str, int], ...]:
    counts: dict[str, int] = {}
    for fid in stable_ids:
        if path := file_map.get(fid):
            counts[path] = counts.get(path, 0) + 1
    return tuple(sorted(counts.items()))


def _aggregate_heads(records: Sequence[AuditRoundRecord], required_lanes_norm: frozenset[str] | None) -> list[_HeadSummary]:
    per_head_lane: dict[str, dict[str, tuple[tuple[int, float], int, AuditRoundRecord]]] = {}
    head_first_seen: dict[str, tuple[tuple[int, float], int]] = {}
    lane_stats: dict[tuple[str, str], list[int]] = {}
    for index, record in enumerate(records):
        sha, lane = record.head_sha.strip().lower(), record.lane
        if required_lanes_norm is not None and lane not in required_lanes_norm:
            continue
        order_key = (_parse_timestamp(record.timestamp), index)
        stat = lane_stats.setdefault((sha, lane), [0, 0])
        stat[0] += 1
        stat[1] += int(order_key[0][0] == 0)
        prev = head_first_seen.get(sha)
        if prev is None or (order_key[0][0] == prev[0][0] and order_key < prev) or order_key[0][0] > prev[0][0]:
            head_first_seen[sha] = order_key
        lane_map = per_head_lane.setdefault(sha, {})
        if (existing := lane_map.get(lane)) is None or order_key >= (existing[0], existing[1]):
            lane_map[lane] = (order_key[0], index, record)
    summaries: list[_HeadSummary] = []
    for sha, lm in per_head_lane.items():
        lane_stable = {lane: frozenset(_normalize_finding_ids(e[2].finding_ids, stable_only=True)) for lane, e in lm.items()}
        lane_files = {lane: _lane_file_map(e[2]) for lane, e in lm.items()}
        lane_titles = {lane: _lane_title_map(e[2]) for lane, e in lm.items()}
        renames = tuple(sorted({(op, np) for e in lm.values() for ro, rn in e[2].renamed_files if ro.strip() and rn.strip() and (op := sanitize_finding_file(ro)) != REDACTED_PATH and (np := sanitize_finding_file(rn)) != REDACTED_PATH}))
        changed = frozenset(p for e in lm.values() for raw in e[2].changed_files if raw.strip() and (p := sanitize_finding_file(raw)) != REDACTED_PATH) | {p for pair in renames for p in pair}
        complete = all(len(e[2].finding_ids) == e[2].p2 == len(e[2].finding_files) == len(lane_stable[lane]) == len(lane_files[lane]) and set(lane_files[lane]) == lane_stable[lane] for lane, e in lm.items())
        ambiguous = any(lane_stats[(sha, lane)][0] > 1 and lane_stats[(sha, lane)][1] > 0 for lane in lm)
        summaries.append(_HeadSummary(sha, frozenset(lm), sum(e[2].p0 for e in lm.values()), sum(e[2].p1 for e in lm.values()), sum(e[2].p2 for e in lm.values()), all(e[2].ci_passed for e in lm.values()), _normalize_finding_ids(f for e in lm.values() for f in e[2].finding_ids), tuple((lane, _file_counts(lane_stable[lane], lane_files[lane])) for lane in sorted(lane_stable)), tuple((lane, tuple(sorted((fid, lane_files[lane][fid]) for fid in lane_stable[lane] if fid in lane_files[lane]))) for lane in sorted(lane_stable)), tuple((lane, tuple(sorted((fid, lane_titles[lane][fid]) for fid in lane_stable[lane] if fid in lane_titles[lane]))) for lane in sorted(lane_stable)), changed, renames, complete, all(e[0][0] == 1 for e in lm.values()), ambiguous, head_first_seen[sha]))
    summaries.sort(key=lambda item: item.sort_key)
    return summaries


def _apply_renames(
    prev_fc: dict[str, int] | None, history_states: dict[str, list[dict[str, int]]],
    lane: str, rename_batches: Sequence[Sequence[tuple[str, str]]],
    prev_fmap: dict[str, str] | None = None,
    lane_pools: Sequence[tuple[int, dict[str, int], int]] = (),
) -> None:
    if not rename_batches:
        return
    targets = [prev_fc] if prev_fc is not None else []
    targets.extend(history_states.get(lane, ()))
    targets.extend(dst_counts for _, dst_counts, _ in lane_pools)
    for batch in rename_batches:
        if not batch:
            continue
        batch_map: dict[str, str] = {}
        for old_p, new_p in batch:
            batch_map.setdefault(old_p, new_p)
        if prev_fmap is not None:
            for fid, path in list(prev_fmap.items()):
                if path in batch_map:
                    prev_fmap[fid] = batch_map[path]
        for counts in targets:
            snapshot = dict(counts)
            seen_old: set[str] = set()
            moves: list[tuple[str, str]] = []
            for old_p, new_p in batch:
                if old_p in snapshot and old_p not in seen_old:
                    seen_old.add(old_p)
                    moves.append((old_p, new_p))
            for old_p in seen_old:
                counts.pop(old_p, None)
            for old_p, new_p in moves:
                counts[new_p] = counts.get(new_p, 0) + snapshot[old_p]


def _min_hist_sum(
    hist: Sequence[dict[str, int]],
    touched: frozenset[str],
    pools: Sequence[tuple[int, dict[str, int], int]] = (),
) -> int:
    first = {p: (i, hist[i][p]) for p in touched if (i := next((j for j, st in enumerate(hist) if st.get(p, 0) > 0), None)) is not None}

    def _state_sum(idx: int, st: dict[str, int]) -> int:
        total = sum(st.get(p, 0) if idx >= fi else fv for p, (fi, fv) in first.items())
        for before_idx, dst_counts, budget in pools:
            if idx < before_idx and budget > 0:
                avail = sum(dst_counts.get(p, 0) for p in touched if p in first and idx >= first[p][0])
                total += min(budget, avail)
        return total

    return min(_state_sum(idx, st) for idx, st in enumerate(hist))


def evaluate_p2_cap(
    records: Sequence[AuditRoundRecord], *, current_head_sha: str,
    p2_round_limit: int | None = DEFAULT_P2_ROUND_LIMIT,
    require_owner: bool = DEFAULT_P2_LIMIT_REQUIRE_OWNER,
    required_lanes: Iterable[str] | None = None, current_ci_passed: bool | None = None,
) -> P2CapEvaluation:
    """Count anti-gaming P2-only rounds and evaluate graduation eligibility."""
    target_sha = _check_sha(current_head_sha, name="current_head_sha")
    if p2_round_limit is not None:
        _check_int(p2_round_limit, "p2_round_limit", min_value=1)
    if not isinstance(require_owner, bool):
        raise ValueError("require_owner must be a bool")
    if current_ci_passed is not None and not isinstance(current_ci_passed, bool):
        raise ValueError("current_ci_passed must be a bool or None")
    required_lanes_norm: frozenset[str] | None = None
    if required_lanes is not None:
        cleaned = {_check_lane(lane, "required_lanes") for lane in required_lanes}
        if not cleaned:
            raise ValueError("required_lanes must not be empty when specified")
        required_lanes_norm = frozenset(cleaned)
    summaries = _aggregate_heads(records, required_lanes_norm)
    current_summary: _HeadSummary | None = None
    considered: list[_HeadSummary] = []
    for summary in summaries:
        considered.append(summary)
        if summary.head_sha == target_sha:
            current_summary = summary
            break

    counted_rounds, resolved_progress_count = 0, 0
    prev_counts: dict[str, dict[str, int]] | None = None
    prev_fmaps: dict[str, dict[str, str]] = {}
    prev_tmaps: dict[str, dict[str, str]] = {}
    history_states: dict[str, list[dict[str, int]]] = {}
    reloc_pools: dict[str, list[tuple[int, dict[str, int], int]]] = {}
    pending_renames: list[tuple[tuple[str, str], ...]] = []
    pending_changed: set[str] = set()
    for summary in considered:
        if not summary.has_valid_timestamp or summary.has_ambiguous_lane_order:
            continue
        effective_ci = summary.ci_passed and current_ci_passed if summary.head_sha == target_sha and current_ci_passed is not None else summary.ci_passed
        if (
            (required_lanes_norm is not None and not required_lanes_norm.issubset(summary.lanes))
            or not effective_ci or summary.p0 > 0 or summary.p1 > 0 or summary.p2 <= 0 or not summary.has_complete_finding_ids
        ):
            if prev_counts is not None:
                pending_changed |= summary.changed_files
                if summary.renamed_files:
                    pending_renames.append(summary.renamed_files)
                    remap = dict(summary.renamed_files)
                    pending_changed = {remap.get(p, p) for p in pending_changed}
            continue
        curr_by_lane = {lane: dict(pairs) for lane, pairs in summary.lane_file_counts}
        curr_fmaps = {lane: dict(pairs) for lane, pairs in summary.lane_finding_files}
        curr_tmaps = {lane: dict(pairs) for lane, pairs in summary.lane_finding_titles}
        if prev_counts is None:
            pending_renames.clear()
            pending_changed.clear()
            counted_rounds, prev_counts = 1, {lane: dict(fc) for lane, fc in curr_by_lane.items()}
            prev_fmaps = {lane: dict(fm) for lane, fm in curr_fmaps.items()}
            prev_tmaps = {lane: dict(tm) for lane, tm in curr_tmaps.items()}
            history_states = {lane: [dict(fc)] for lane, fc in curr_by_lane.items()}
            continue
        effective_renames = tuple(b for b in (*pending_renames, summary.renamed_files) if b)
        if summary.renamed_files:
            remap = dict(summary.renamed_files)
            pending_changed = {remap.get(p, p) for p in pending_changed}
        touched = pending_changed | summary.changed_files | {p for batch in effective_renames for pair in batch for p in pair}
        pending_renames.clear()
        pending_changed.clear()
        for lane in set(prev_counts) - set(curr_by_lane):
            _apply_renames(prev_counts[lane], history_states, lane, effective_renames, prev_fmaps.get(lane), reloc_pools.get(lane, ()))
        round_reduction = 0
        for lane, curr_fc in curr_by_lane.items():
            prev_fc = dict(prev_counts[lane]) if lane in prev_counts else None
            prev_fm = dict(prev_fmaps[lane]) if lane in prev_fmaps else None
            prev_tm = dict(prev_tmaps[lane]) if lane in prev_tmaps else {}
            pools = reloc_pools.setdefault(lane, [])
            _apply_renames(prev_fc, history_states, lane, effective_renames, prev_fm, pools)
            curr_fm, curr_tm = curr_fmaps.get(lane, {}), curr_tmaps.get(lane, {})
            hist = history_states.setdefault(lane, [])
            if prev_fc is not None and touched and hist:
                prev_sum = sum(prev_fc.get(p, 0) for p in touched)
                curr_sum = sum(curr_fc.get(p, 0) for p in touched)
                untouched_curr = {fid for fid, p in curr_fm.items() if p not in touched}
                matched_curr: set[str] = set()
                unmatched_touched: list[str] = []
                relocated_dsts: list[str] = []
                for fid, old_p in (prev_fm or {}).items():
                    if old_p not in touched:
                        continue
                    if fid in untouched_curr and fid not in matched_curr:
                        matched_curr.add(fid)
                        relocated_dsts.append(curr_fm[fid])
                    elif fid not in curr_fm:
                        unmatched_touched.append(fid)
                if unmatched_touched and prev_tm and curr_tm:
                    untouched_by_title: dict[str, list[str]] = {}
                    for cfid in sorted(untouched_curr - matched_curr - set(prev_fm or ())):
                        if ctitle := curr_tm.get(cfid):
                            untouched_by_title.setdefault(ctitle, []).append(cfid)
                    for pfid in unmatched_touched:
                        if (ptitle := prev_tm.get(pfid)) and (pool := untouched_by_title.get(ptitle)):
                            cfid = pool.pop()
                            matched_curr.add(cfid)
                            relocated_dsts.append(curr_fm[cfid])
                eff_curr_sum = curr_sum + len(relocated_dsts)
                min_hist = _min_hist_sum(hist, touched, pools)
                ceiling = min(prev_sum, min_hist)
                raw_reduction = max(0, ceiling - curr_sum)
                net_reduction = max(0, ceiling - eff_curr_sum)
                round_reduction += net_reduction
                if raw_reduction > 0 and pools:
                    rem_raw = raw_reduction
                    path_drops = {p: max(0, prev_fc.get(p, 0) - curr_fc.get(p, 0)) for p in touched}
                    updated_pools: list[tuple[int, dict[str, int], int]] = []
                    for before_idx, dst_counts, budget in pools:
                        if rem_raw > 0 and budget > 0:
                            avail = min(budget, sum(dst_counts.get(p, 0) for p in touched))
                            drop_on_pool = sum(min(dst_counts[p], path_drops.get(p, 0)) for p in touched if p in dst_counts)
                            take = min(avail, rem_raw, drop_on_pool)
                            if take > 0:
                                rem_raw -= take
                                budget -= take
                                rem_take = take
                                for p in sorted(p for p in touched if p in dst_counts):
                                    d = min(rem_take, dst_counts[p], path_drops.get(p, 0))
                                    if d > 0:
                                        dst_counts[p] -= d
                                        path_drops[p] -= d
                                        rem_take -= d
                                        if dst_counts[p] == 0:
                                            del dst_counts[p]
                        if budget > 0 and dst_counts:
                            updated_pools.append((before_idx, dst_counts, budget))
                    pools[:] = updated_pools
                withheld = raw_reduction - net_reduction
                if withheld > 0:
                    dst_counts_new: dict[str, int] = {}
                    for dst in relocated_dsts:
                        dst_counts_new[dst] = dst_counts_new.get(dst, 0) + 1
                    pools.append((len(hist), dst_counts_new, withheld))
            hist.append(dict(curr_fc))
            prev_counts[lane] = dict(curr_fc)
            prev_fmaps[lane] = dict(curr_fm)
            prev_tmaps[lane] = dict(curr_tm)
        if round_reduction > 0:
            counted_rounds += 1
            resolved_progress_count += round_reduction

    remaining_ids = current_summary.finding_ids if current_summary is not None else ()

    def _result(eligible: bool, reason: str) -> P2CapEvaluation:
        return P2CapEvaluation(eligible, reason, counted_rounds, p2_round_limit, require_owner, remaining_ids, resolved_progress_count, target_sha)

    if p2_round_limit is None:
        return _result(False, "p2_round_limit_disabled")
    if current_summary is None:
        return _result(False, "current_head_not_audited")
    head_ci = current_summary.ci_passed if current_ci_passed is None else (current_summary.ci_passed and current_ci_passed)
    for failed, reason in (
        (current_summary.has_ambiguous_lane_order, "ambiguous_current_head_order"),
        (not current_summary.has_valid_timestamp, "missing_current_head_timestamp"),
        (required_lanes_norm is not None and not required_lanes_norm.issubset(current_summary.lanes), "missing_required_lanes"),
        (current_summary.p0 > 0 or current_summary.p1 > 0, "p0_or_p1_present"),
        (not head_ci, "ci_not_passed"),
        (current_summary.p2 <= 0, "no_p2_findings"),
        (not current_summary.has_complete_finding_ids, "incomplete_finding_ids"),
        (counted_rounds < p2_round_limit, "below_p2_round_limit"),
    ):
        if failed:
            return _result(False, reason)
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
        f"- **Repository:** `{_escape_md_cell(repo_slug)}`", f"- **Pull Request:** #{pr_number}", f"- **Head SHA:** `{sha}`",
        f"- **Counted P2 rounds:** {evaluation.counted_rounds}/{limit_text} (resolved across rounds: {evaluation.resolved_progress_count})",
        f"- **Policy mode:** {mode}", "",
    ]
    if findings:
        lines.extend(["| Finding ID | Lane | Location | Summary |", "| --- | --- | --- | --- |"])
        for item in findings:
            fid, lane = _valid_finding_id(item.finding_id) or REDACTED_VALUE, _check_lane(item.lane, "finding.lane") if item.lane else "-"
            loc = sanitize_finding_file(item.file) if item.file.strip() else "-"
            if loc not in {"-", REDACTED_PATH} and isinstance(item.line, int) and not isinstance(item.line, bool) and item.line > 0:
                loc = f"{loc}:{item.line}"
            lines.append(f"| `{fid}` | {lane} | `{_escape_md_cell(loc)}` | {_escape_md_cell(sanitize_finding_title(item.summary) if item.summary.strip() else '-')} |")
    elif safe_ids := _normalize_finding_ids(evaluation.remaining_finding_ids):
        lines.extend(["**Remaining P2 finding IDs:**", *(f"- `{fid}`" for fid in safe_ids)])
    else:
        lines.append("_No remaining P2 finding IDs recorded._")
    return "\n".join(lines) + "\n"
