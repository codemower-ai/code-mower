"""Bounded P2 round limit counter, graduation evaluator, and audit-trail formatters (#1252)."""

from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timezone
import difflib
import json
import re
from typing import Callable, Iterable, Sequence

from .audit_publication import FINDING_ID_RE, REDACTED_PATH, REDACTED_TITLE, REDACTED_VALUE, contains_unsafe_finding_text, sanitize_finding_file, sanitize_finding_title
try:
    from .config import DEFAULT_P2_LIMIT_REQUIRE_OWNER, DEFAULT_P2_ROUND_LIMIT, SAFE_IDENTIFIER_RE
except ImportError:  # pragma: no cover - standalone tools/ copy fallback
    DEFAULT_P2_ROUND_LIMIT, DEFAULT_P2_LIMIT_REQUIRE_OWNER = 4, False
    SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

SOLO_SINGLE_LANE_P2_CONVERGENCE_ROUNDS = 2
SINGLE_LANE_P2_CONVERGENCE_ROUNDS = 3


def single_lane_p2_convergence_rounds(policy_profile: str | None = None) -> int:
    """Return the single-lane P2 convergence threshold (`solo`: 2 rounds; `team`/default: 3 rounds)."""
    if isinstance(policy_profile, str) and policy_profile.strip().lower() == "solo":
        return SOLO_SINGLE_LANE_P2_CONVERGENCE_ROUNDS
    return SINGLE_LANE_P2_CONVERGENCE_ROUNDS

P2_CAP_GRADUATION_MARKER_PREFIX = "<!-- CODE_MOWER_P2_CAP_GRADUATED:"
P2_FOLLOWUP_LABEL = "code-mower:p2-followup"
_FULL_SHA_RE = re.compile(r"^[A-Fa-f0-9]{40}$")
_STABLE_FINDING_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}:[0-9a-f]{6,24}$")
_SAFE_ISSUE_REF_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[1-9][0-9]*$")
_SAFE_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_TITLE_NORM_RE = re.compile(r"[^a-z0-9]+")
_REDACTED_TITLE_TOKEN_RE = re.compile(r"\[redacted(?:[^\]\n]*)\]|<redacted(?:[^>\n]*)>", re.IGNORECASE)
_PLACEHOLDER_NORMALIZED_TITLES = frozenset({
    "redacted",
    "redacted finding title",
    "redacted path",
    "redacted literal",
    "placeholder",
    "untitled",
    "unknown",
    "none",
    "n a",
    "na",
    "tbd",
    "todo",
    "finding",
    "issue",
    "bug",
    "error",
    "warning",
    "p2",
    "p2 finding",
})


def _normalized_title(value: object) -> str:
    raw = str(value or "").strip()
    if not raw or _REDACTED_TITLE_TOKEN_RE.search(raw):
        return ""
    raw_cf = raw.casefold()
    if any(tok.casefold() in raw_cf for tok in (REDACTED_VALUE, REDACTED_PATH, REDACTED_TITLE)):
        return ""
    norm = " ".join(_TITLE_NORM_RE.sub(" ", raw.lower()).split())
    return "" if (not norm or norm in _PLACEHOLDER_NORMALIZED_TITLES) else norm


_CHURN_STOPWORDS = frozenset({
    "a", "an", "the", "to", "of", "in", "on", "for", "by", "with", "from", "when", "that", "be", "is", "are", "as", "at", "or", "and", "its", "it", "them", "each", "all",
})


def _churn_title(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    cleaned = _REDACTED_TITLE_TOKEN_RE.sub(" ", raw)
    for tok in (REDACTED_VALUE, REDACTED_PATH, REDACTED_TITLE):
        cleaned = re.sub(re.escape(tok), " ", cleaned, flags=re.IGNORECASE)
    norm = " ".join(_TITLE_NORM_RE.sub(" ", cleaned.lower()).split())
    return "" if (not norm or norm in _PLACEHOLDER_NORMALIZED_TITLES or len(norm.split()) < 2) else norm


def _churn_title_tokens(norm_title: str) -> frozenset[str]:
    def _stem(w: str) -> str:
        for suf in ("ing", "ed", "es", "s"):
            if len(w) > len(suf) + 2 and w.endswith(suf) and not (suf == "s" and w.endswith("ss")): return w[: -len(suf)]  # noqa: E701
        return w
    return frozenset(_stem(w) for w in norm_title.split() if w not in _CHURN_STOPWORDS)


def _titles_similar(a: str, b: str) -> bool:
    if a == b: return True  # noqa: E701
    ta, tb = _churn_title_tokens(a), _churn_title_tokens(b)
    return (bool(ta and tb) and (len(ta & tb) / len(ta | tb)) >= 0.75) or (len(a) >= 12 and len(b) >= 12 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.85)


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
    p2_lanes: frozenset[str]
    ci_passed: bool
    finding_ids: tuple[str, ...]
    lane_file_counts: tuple[tuple[str, tuple[tuple[str, int], ...]], ...]
    lane_finding_files: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
    lane_finding_titles: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
    lane_churn_titles: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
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


def _lane_title_map(record: AuditRoundRecord, *, normalizer: Callable[[object], str] = _normalized_title) -> dict[str, str]:
    titles, conflicting = {}, set()
    for raw_fid, raw_title in record.finding_titles:
        fid, title = _valid_finding_id(raw_fid, stable_only=True), normalizer(raw_title)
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
        lane_churn_titles = {lane: _lane_title_map(e[2], normalizer=_churn_title) for lane, e in lm.items()}
        renames = tuple(sorted({(op, np) for e in lm.values() for ro, rn in e[2].renamed_files if ro.strip() and rn.strip() and (op := sanitize_finding_file(ro)) != REDACTED_PATH and (np := sanitize_finding_file(rn)) != REDACTED_PATH}))
        changed = frozenset(p for e in lm.values() for raw in e[2].changed_files if raw.strip() and (p := sanitize_finding_file(raw)) != REDACTED_PATH) | {p for pair in renames for p in pair}
        complete = all(len(e[2].finding_ids) == e[2].p2 == len(e[2].finding_files) == len(lane_stable[lane]) == len(lane_files[lane]) and set(lane_files[lane]) == lane_stable[lane] for lane, e in lm.items())
        ambiguous = any(lane_stats[(sha, lane)][0] > 1 and lane_stats[(sha, lane)][1] > 0 for lane in lm)
        p2_lanes = frozenset(lane for lane, e in lm.items() if e[2].p2 > 0)
        summaries.append(_HeadSummary(sha, frozenset(lm), sum(e[2].p0 for e in lm.values()), sum(e[2].p1 for e in lm.values()), sum(e[2].p2 for e in lm.values()), p2_lanes, all(e[2].ci_passed for e in lm.values()), _normalize_finding_ids(f for e in lm.values() for f in e[2].finding_ids), tuple((lane, _file_counts(lane_stable[lane], lane_files[lane])) for lane in sorted(lane_stable)), tuple((lane, tuple(sorted((fid, lane_files[lane][fid]) for fid in lane_stable[lane] if fid in lane_files[lane]))) for lane in sorted(lane_stable)), tuple((lane, tuple(sorted((fid, lane_titles[lane][fid]) for fid in lane_stable[lane] if fid in lane_titles[lane]))) for lane in sorted(lane_stable)), tuple((lane, tuple(sorted((fid, lane_churn_titles[lane][fid]) for fid in lane_stable[lane] if fid in lane_churn_titles[lane]))) for lane in sorted(lane_stable)), changed, renames, complete, all(e[0][0] == 1 for e in lm.values()), ambiguous, head_first_seen[sha]))
    summaries.sort(key=lambda item: item.sort_key)
    return summaries


@dataclass
class _RelocPool:
    before_idx: int
    dst_counts: dict[str, int]
    pairs_by_idx: list[dict[tuple[str, str], int]]
    budget: int
    fid_origins: dict[str, tuple[str, list[str]]]
    credited_dst: dict[str, int]
    credited_pairs_by_idx: list[dict[tuple[str, str], int]] = dataclass_field(default_factory=list)
    credited_fids: set[str] = dataclass_field(default_factory=set)
    credited_dst_fids: dict[str, set[str]] = dataclass_field(default_factory=dict)


def _apply_renames(
    prev_fc: dict[str, int] | None, history_states: dict[str, list[dict[str, int]]],
    lane: str, rename_batches: Sequence[Sequence[tuple[str, str]]],
    prev_fmap: dict[str, str] | None = None,
    lane_pools: Sequence[_RelocPool] = (),
    path_title_sets: Sequence[set[tuple[str, str]]] = (),
) -> None:
    if not rename_batches:
        return
    targets = [prev_fc] if prev_fc is not None else []
    targets.extend(history_states.get(lane, ()))
    targets.extend(pool.dst_counts for pool in lane_pools)
    targets.extend(pool.credited_dst for pool in lane_pools)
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
        for pt_set in path_title_sets:
            if pt_set:
                remapped_pt = {(batch_map.get(p, p), t) for p, t in pt_set}
                pt_set.clear()
                pt_set.update(remapped_pt)
        for pool in lane_pools:
            for pair_map in (*pool.pairs_by_idx, *pool.credited_pairs_by_idx):
                if not pair_map:
                    continue
                remapped: dict[tuple[str, str], int] = {}
                for (src_p, dst_p), cnt in pair_map.items():
                    key = (batch_map.get(src_p, src_p), batch_map.get(dst_p, dst_p))
                    remapped[key] = remapped.get(key, 0) + cnt
                pair_map.clear()
                pair_map.update(remapped)
            for fid, (dst_p, srcs) in list(pool.fid_origins.items()):
                pool.fid_origins[fid] = (batch_map.get(dst_p, dst_p), [batch_map.get(s, s) for s in srcs])
            if pool.credited_dst_fids:
                remapped_cdf: dict[str, set[str]] = {}
                for dp, fids in pool.credited_dst_fids.items():
                    remapped_cdf.setdefault(batch_map.get(dp, dp), set()).update(fids)
                pool.credited_dst_fids.clear()
                pool.credited_dst_fids.update(remapped_cdf)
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
    pools: Sequence[_RelocPool] = (),
    surv_by_path: dict[str, set[str]] | None = None,
) -> int:
    first = {p: (i, hist[i][p]) for p in touched if (i := next((j for j, st in enumerate(hist) if st.get(p, 0) > 0), None)) is not None}

    def _state_sum(idx: int, st: dict[str, int]) -> int:
        contrib = {p: (st.get(p, 0) if idx >= fi else fv) for p, (fi, fv) in first.items()}
        total = sum(contrib.values())
        src_rem = dict(contrib)
        fv_rem = {p: fv for p, (fi, fv) in first.items() if idx < fi}
        for pool in pools:
            if idx < pool.before_idx:
                pair_map = pool.pairs_by_idx[idx]
                cred_map = pool.credited_pairs_by_idx[idx] if idx < len(pool.credited_pairs_by_idx) else {}
                surv_cred_pair: dict[tuple[str, str], int] = {}
                for cfid in pool.credited_fids:
                    if cfid in pool.fid_origins:
                        dp, srcs = pool.fid_origins[cfid]
                        if surv_by_path and cfid in surv_by_path.get(dp, ()) and idx < len(srcs):
                            if not (dp in first and idx < first[dp][0] < len(srcs) and srcs[first[dp][0]] == dp):
                                k_p = (srcs[idx], dp)
                                surv_cred_pair[k_p] = surv_cred_pair.get(k_p, 0) + 1
                pool_add = 0
                pool_surv_add = 0
                pool_sub = 0
                for (src_p, dst_p), cnt in sorted(pair_map.items()):
                    if dst_p not in first or cnt <= 0:
                        continue
                    if first[dst_p][0] < pool.before_idx:
                        overlap = min(cnt, src_rem.get(src_p, 0)) if src_p in touched else 0
                        if overlap > 0:
                            src_rem[src_p] -= overlap
                        uncounted = cnt - overlap
                        surv_c = surv_cred_pair.get((src_p, dst_p), 0)
                        surv_add = min(uncounted, surv_c)
                        pool_surv_add += surv_add
                        pool_add += uncounted - surv_add
                    else:
                        cred_here = cred_map.get((src_p, dst_p), 0)
                        gone_cred = max(0, cred_here - surv_cred_pair.get((src_p, dst_p), 0))
                        overlap = min(max(0, cnt - gone_cred), src_rem.get(src_p, 0)) if src_p in touched else 0
                        if overlap > 0:
                            src_rem[src_p] -= overlap
                        want_sub = gone_cred + overlap
                        if want_sub > 0:
                            sub = min(want_sub, fv_rem.get(dst_p, 0))
                            if sub > 0:
                                fv_rem[dst_p] -= sub
                                src_rem[dst_p] = max(0, src_rem.get(dst_p, 0) - sub)
                                pool_sub += sub
                for dst_p, ccnt in sorted(pool.credited_dst.items()):
                    if dst_p in first and first[dst_p][0] == pool.before_idx and ccnt > 0:
                        dst_surv = surv_by_path.get(dst_p, ()) if surv_by_path else ()
                        surv_here = sum(1 for cfid in pool.credited_dst_fids.get(dst_p, ()) if cfid in dst_surv)
                        gone_here = max(0, ccnt - surv_here)
                        if gone_here > 0:
                            sub = min(gone_here, fv_rem.get(dst_p, 0))
                            if sub > 0:
                                fv_rem[dst_p] -= sub
                                src_rem[dst_p] = max(0, src_rem.get(dst_p, 0) - sub)
                                pool_sub += sub
                if pool_surv_add > 0:
                    total += pool_surv_add
                if pool.budget > 0 and pool_add > 0:
                    total += min(pool.budget, pool_add)
                if pool_sub > 0:
                    total -= pool_sub
        return total

    return min(_state_sum(idx, st) for idx, st in enumerate(hist))


def evaluate_p2_cap(
    records: Sequence[AuditRoundRecord], *, current_head_sha: str,
    p2_round_limit: int | None = DEFAULT_P2_ROUND_LIMIT,
    require_owner: bool = DEFAULT_P2_LIMIT_REQUIRE_OWNER,
    required_lanes: Iterable[str] | None = None, current_ci_passed: bool | None = None,
    single_lane_convergence_rounds: int = SINGLE_LANE_P2_CONVERGENCE_ROUNDS,
) -> P2CapEvaluation:
    """Count anti-gaming P2-only rounds and evaluate graduation eligibility."""
    target_sha = _check_sha(current_head_sha, name="current_head_sha")
    if p2_round_limit is not None:
        _check_int(p2_round_limit, "p2_round_limit", min_value=1)
    _check_int(single_lane_convergence_rounds, "single_lane_convergence_rounds", min_value=1)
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

    counted_rounds, resolved_progress_count, single_lane_streak = 0, 0, 0
    single_lane_name: str | None = None
    prev_counts: dict[str, dict[str, int]] | None = None
    prev_fmaps: dict[str, dict[str, str]] = {}
    prev_tmaps: dict[str, dict[str, str]] = {}
    prev_ctmaps: dict[str, dict[str, str]] = {}
    seen_fids: dict[str, set[str]] = {}
    seen_titles: dict[str, set[tuple[str, str]]] = {}
    reintro_fids: dict[str, set[str]] = {}
    reintro_titles: dict[str, set[tuple[str, str]]] = {}
    churn_credited_fids: dict[str, set[str]] = {}
    churn_credited_titles: dict[str, set[tuple[str, str]]] = {}
    history_states: dict[str, list[dict[str, int]]] = {}
    reloc_pools: dict[str, list[_RelocPool]] = {}
    pending_renames: list[tuple[tuple[str, str], ...]] = []
    pending_changed: set[str] = set()
    for summary in considered:
        if not summary.has_valid_timestamp or summary.has_ambiguous_lane_order:
            single_lane_name, single_lane_streak = None, 0
            continue
        effective_ci = summary.ci_passed and current_ci_passed if summary.head_sha == target_sha and current_ci_passed is not None else summary.ci_passed
        if (
            (required_lanes_norm is not None and not required_lanes_norm.issubset(summary.lanes))
            or not effective_ci or summary.p0 > 0 or summary.p1 > 0 or summary.p2 <= 0 or not summary.has_complete_finding_ids
        ):
            single_lane_name, single_lane_streak = None, 0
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
        curr_ctmaps = {lane: dict(pairs) for lane, pairs in summary.lane_churn_titles}
        if prev_counts is None:
            pending_renames.clear()
            pending_changed.clear()
            counted_rounds, prev_counts = 1, {lane: dict(fc) for lane, fc in curr_by_lane.items()}
            single_lane_name, single_lane_streak = (next(iter(summary.p2_lanes)), 1) if len(summary.p2_lanes) == 1 else (None, 0)
            prev_fmaps = {lane: dict(fm) for lane, fm in curr_fmaps.items()}
            prev_tmaps = {lane: dict(tm) for lane, tm in curr_tmaps.items()}
            prev_ctmaps = {lane: dict(ctm) for lane, ctm in curr_ctmaps.items()}
            seen_fids = {lane: set(fm) for lane, fm in curr_fmaps.items()}
            seen_titles = {lane: {(curr_fmaps[lane][fid], t) for fid, t in ctm.items() if fid in curr_fmaps[lane]} for lane, ctm in curr_ctmaps.items()}
            reintro_fids = {lane: set() for lane in curr_fmaps}
            reintro_titles = {lane: set() for lane in curr_fmaps}
            churn_credited_fids = {lane: set() for lane in curr_fmaps}
            churn_credited_titles = {lane: set() for lane in curr_fmaps}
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
            _apply_renames(prev_counts[lane], history_states, lane, effective_renames, prev_fmaps.get(lane), reloc_pools.get(lane, ()), (seen_titles.setdefault(lane, set()), reintro_titles.setdefault(lane, set()), churn_credited_titles.setdefault(lane, set())))
        round_reduction = 0
        for lane, curr_fc in curr_by_lane.items():
            prev_fc = dict(prev_counts[lane]) if lane in prev_counts else None
            prev_fm = dict(prev_fmaps[lane]) if lane in prev_fmaps else None
            prev_tm = dict(prev_tmaps[lane]) if lane in prev_tmaps else {}
            prev_ctm = dict(prev_ctmaps[lane]) if lane in prev_ctmaps else {}
            pools = reloc_pools.setdefault(lane, [])
            lane_seen_fids = seen_fids.setdefault(lane, set())
            lane_seen_titles = seen_titles.setdefault(lane, set())
            lane_reintro_fids = reintro_fids.setdefault(lane, set())
            lane_reintro_titles = reintro_titles.setdefault(lane, set())
            lane_churn_fids = churn_credited_fids.setdefault(lane, set())
            lane_churn_titles = churn_credited_titles.setdefault(lane, set())
            _apply_renames(prev_fc, history_states, lane, effective_renames, prev_fm, pools, (lane_seen_titles, lane_reintro_titles, lane_churn_titles))
            curr_fm, curr_tm, curr_ctm = curr_fmaps.get(lane, {}), curr_tmaps.get(lane, {}), curr_ctmaps.get(lane, {})
            hist = history_states.setdefault(lane, [])
            if prev_fc is not None and touched and hist:
                prev_sum = sum(prev_fc.get(p, 0) for p in touched)
                curr_sum = sum(curr_fc.get(p, 0) for p in touched)
                untouched_curr = {fid for fid, p in curr_fm.items() if p not in touched}
                matched_curr: set[str] = set()
                unmatched_touched: list[tuple[str, str]] = []
                relocated_items: list[tuple[str, str, str, str]] = []
                for fid, old_p in sorted((prev_fm or {}).items()):
                    if old_p not in touched:
                        continue
                    if fid in untouched_curr and fid not in matched_curr:
                        matched_curr.add(fid)
                        relocated_items.append((fid, fid, old_p, curr_fm[fid]))
                    elif fid not in curr_fm:
                        unmatched_touched.append((fid, old_p))
                # codex:e83667417022d3a3ceba: Use _normalized_title maps (prev_tm/curr_tm) so redacted/placeholder titles never match across untouched files as relocations.
                if unmatched_touched and prev_tm and curr_tm:
                    prev_touched_title_counts: dict[tuple[str, str], int] = {}
                    prev_untouched_title_counts: dict[tuple[str, str], int] = {}
                    exact_reloc_src_title_counts: dict[tuple[str, str], int] = {}
                    known_arrival_dst_title_counts: dict[tuple[str, str], int] = {}
                    for fid, p in (prev_fm or {}).items():
                        if t := prev_tm.get(fid):
                            if p in touched:
                                prev_touched_title_counts[(p, t)] = prev_touched_title_counts.get((p, t), 0) + 1
                                if fid in matched_curr:
                                    exact_reloc_src_title_counts[(p, t)] = exact_reloc_src_title_counts.get((p, t), 0) + 1
                            else:
                                # codex:fed6211929a9295ec4ff: Exclude confirmed departures (known IDs that moved to another path or changed title) from prev_untouched_title_counts.
                                if not (fid in curr_fm and (curr_fm[fid] != p or curr_tm.get(fid) != t)):
                                    prev_untouched_title_counts[(p, t)] = prev_untouched_title_counts.get((p, t), 0) + 1
                    curr_touched_title_counts: dict[tuple[str, str], int] = {}
                    curr_untouched_title_counts: dict[tuple[str, str], int] = {}
                    for fid, p in curr_fm.items():
                        if t := curr_tm.get(fid):
                            if p in touched:
                                curr_touched_title_counts[(p, t)] = curr_touched_title_counts.get((p, t), 0) + 1
                            else:
                                curr_untouched_title_counts[(p, t)] = curr_untouched_title_counts.get((p, t), 0) + 1
                                if prev_fm and fid in prev_fm and (prev_fm[fid] != p or prev_tm.get(fid) != t):
                                    known_arrival_dst_title_counts[(p, t)] = known_arrival_dst_title_counts.get((p, t), 0) + 1
                    avail_src_title_drops: dict[tuple[str, str], int] = {
                        key: max(0, cnt - curr_touched_title_counts.get(key, 0) - exact_reloc_src_title_counts.get(key, 0))
                        for key, cnt in prev_touched_title_counts.items()
                    }
                    avail_dst_title_gains: dict[tuple[str, str], int] = {
                        key: max(0, cnt - prev_untouched_title_counts.get(key, 0) - known_arrival_dst_title_counts.get(key, 0))
                        for key, cnt in curr_untouched_title_counts.items()
                    }
                    untouched_by_title: dict[str, list[str]] = {}
                    for cfid in sorted(untouched_curr - matched_curr - set(prev_fm or ())):
                        dst_p = curr_fm[cfid]
                        if (ctitle := curr_tm.get(cfid)) and avail_dst_title_gains.get((dst_p, ctitle), 0) > 0:
                            avail_dst_title_gains[(dst_p, ctitle)] -= 1
                            untouched_by_title.setdefault(ctitle, []).append(cfid)
                    rem_unmatched: list[tuple[str, str]] = []
                    for pfid, old_p in unmatched_touched:
                        if (
                            (ptitle := prev_tm.get(pfid))
                            and avail_src_title_drops.get((old_p, ptitle), 0) > 0
                            and (cand_pool := untouched_by_title.get(ptitle))
                        ):
                            cfid = cand_pool.pop(0)
                            avail_src_title_drops[(old_p, ptitle)] -= 1
                            matched_curr.add(cfid)
                            relocated_items.append((pfid, cfid, old_p, curr_fm[cfid]))
                        else:
                            rem_unmatched.append((pfid, old_p))
                    for pfid, old_p in rem_unmatched:
                        ptitle = prev_tm.get(pfid, "")
                        if len(ptitle.split()) < 2 or avail_src_title_drops.get((old_p, ptitle), 0) <= 0: continue  # noqa: E701
                        sim_match = next(((ct, cpool) for ct, cpool in sorted(untouched_by_title.items()) if cpool and len(ct.split()) >= 2 and _titles_similar(ptitle, ct)), None)
                        if sim_match is not None:
                            cfid = sim_match[1].pop(0)
                            avail_src_title_drops[(old_p, ptitle)] -= 1
                            matched_curr.add(cfid)
                            relocated_items.append((pfid, cfid, old_p, curr_fm[cfid]))
                prev_touched_fids = {fid for fid, p in (prev_fm or {}).items() if p in touched}
                consumed_fid_origins: dict[str, tuple[int, list[str]]] = {}
                reloc_src_fids = {src_fid for src_fid, _dfid, _sp, _dp in relocated_items}
                resolved_now = {fid for fid in prev_touched_fids if fid not in curr_fm and fid not in reloc_src_fids}
                raw_already_churn = {fid for fid in resolved_now if fid in lane_churn_fids or (fid in prev_ctm and any(cp == (prev_fm or {}).get(fid) and _titles_similar(prev_ctm[fid], crt) for cp, crt in lane_churn_titles))}
                carry_churn_fids: set[str] = set()
                carry_churn_titles: set[tuple[str, str]] = set()
                touched_moves: list[tuple[str, str, str, str, bool]] = []
                for fid, old_p in (prev_fm or {}).items():
                    if fid in curr_fm and curr_fm[fid] != old_p:
                        new_p = curr_fm[fid]
                        is_cred = fid in lane_churn_fids or (fid in prev_ctm and any(cp == old_p and _titles_similar(prev_ctm[fid], crt) for cp, crt in lane_churn_titles))
                        if is_cred:
                            carry_churn_fids.add(fid)
                            if fid in curr_ctm: carry_churn_titles.add((new_p, curr_ctm[fid]))  # noqa: E701
                        if fid not in reloc_src_fids and (is_cred or any(fid in pool.fid_origins and pool.fid_origins[fid][0] == old_p for pool in pools)):
                            touched_moves.append((fid, fid, old_p, new_p, is_cred))
                rehashed_prev_fids: set[str] = set()
                rehashed_curr_fids: set[str] = set()
                rehash_groups = [(sorted((fid for fid in resolved_now if (prev_fm or {}).get(fid) == p), key=lambda f: (1 if f in raw_already_churn else 0, f)), sorted(nfid for nfid, fp in curr_fm.items() if fp == p and nfid not in (prev_fm or ()))) for p in sorted(touched)]
                rehash_groups.append((sorted(resolved_now, key=lambda f: (1 if f in raw_already_churn else 0, f)), sorted(nfid for nfid, fp in curr_fm.items() if fp in touched and nfid not in (prev_fm or ()))))
                for exact_only in (True, False):
                    for p_fids, c_fids in rehash_groups:
                        for pfid in p_fids:
                            if pfid in rehashed_prev_fids: continue  # noqa: E701
                            pt_c, pt_n = prev_ctm.get(pfid), prev_tm.get(pfid)
                            for nfid in c_fids:
                                if nfid in rehashed_curr_fids: continue  # noqa: E701
                                matched = (bool(pt_n) and pt_n == curr_tm.get(nfid)) if exact_only else (bool(pt_c) and nfid in curr_ctm and _titles_similar(pt_c, curr_ctm[nfid]))
                                if matched:
                                    rehashed_prev_fids.add(pfid); rehashed_curr_fids.add(nfid)  # noqa: E702
                                    old_dp, new_dp = (prev_fm or {}).get(pfid, ""), curr_fm[nfid]
                                    is_cred = pfid in raw_already_churn
                                    if is_cred:
                                        carry_churn_fids.add(nfid)
                                        if nfid in curr_ctm: carry_churn_titles.add((new_dp, curr_ctm[nfid]))  # noqa: E701
                                    if new_dp == old_dp:
                                        for pool in pools:
                                            if pfid in pool.fid_origins:
                                                pool.fid_origins[nfid] = pool.fid_origins.pop(pfid)
                                                if pfid in pool.credited_fids:
                                                    pool.credited_fids.discard(pfid)
                                                    pool.credited_fids.add(nfid)
                                            for fset in pool.credited_dst_fids.values():
                                                if pfid in fset:
                                                    fset.discard(pfid); fset.add(nfid)  # noqa: E702
                                    elif is_cred or any(pfid in pool.fid_origins and pool.fid_origins[pfid][0] == old_dp for pool in pools):
                                        touched_moves.append((pfid, nfid, old_dp, new_dp, is_cred))
                                    break
                eff_curr_sum = curr_sum + len(relocated_items)
                surv_by_path: dict[str, set[str]] = {}
                for fid, fp in curr_fm.items():
                    if fp in touched: surv_by_path.setdefault(fp, set()).add(fid)  # noqa: E701
                for sf, _df, sp, _dp in relocated_items: surv_by_path.setdefault(sp, set()).add(sf)  # noqa: E701
                for sf, df, sp, dp, _ic in touched_moves:
                    if not any((df in pool.credited_fids and pool.fid_origins.get(df, ("", []))[0] == dp) or df in pool.credited_dst_fids.get(dp, ()) for pool in pools):
                        surv_by_path.setdefault(sp, set()).add(sf)
                min_hist = _min_hist_sum(hist, touched, pools, surv_by_path)
                ceiling = min(prev_sum, min_hist)
                raw_reduction = max(0, ceiling - curr_sum)
                net_reduction = max(0, ceiling - eff_curr_sum)
                effective_resolved = resolved_now - rehashed_prev_fids
                already_churn_fids = raw_already_churn & effective_resolved
                already_churn = len(already_churn_fids)
                fresh_by_p: dict[str, int] = {}
                prev_gone_by_p: dict[str, int] = {}
                for fid in effective_resolved:
                    fp = (prev_fm or {}).get(fid)
                    if fp is not None:
                        prev_gone_by_p[fp] = prev_gone_by_p.get(fp, 0) + 1
                        if fid not in already_churn_fids: fresh_by_p[fp] = fresh_by_p.get(fp, 0) + 1  # noqa: E701
                curr_new_by_p: dict[str, int] = {}
                for fid, fp in curr_fm.items():
                    if fp in touched and fid not in (prev_fm or ()) and fid not in rehashed_curr_fids: curr_new_by_p[fp] = curr_new_by_p.get(fp, 0) + 1  # noqa: E701
                strict_fresh = sum(min(max(0, prev_gone_by_p.get(p, 0) - curr_new_by_p.get(p, 0)), fresh_by_p.get(p, 0)) for p in touched) if prev_fm else net_reduction
                eff_net_reduction = min(net_reduction, strict_fresh)
                round_reduction += eff_net_reduction
                if eff_net_reduction > 0 and prev_fm:
                    rem_strict = eff_net_reduction
                    for p in sorted(touched):
                        if rem_strict <= 0: break  # noqa: E701
                        p_cap = min(rem_strict, max(0, prev_gone_by_p.get(p, 0) - curr_new_by_p.get(p, 0)), fresh_by_p.get(p, 0))
                        if p_cap <= 0: continue  # noqa: E701
                        p_fresh = sorted(fid for fid in (effective_resolved - already_churn_fids) if prev_fm.get(fid) == p)
                        for fid in p_fresh[:p_cap]:
                            carry_churn_fids.add(fid)
                            if fid in prev_ctm and not any(curr_fm.get(sf) == p and sf in curr_ctm and _titles_similar(prev_ctm[fid], curr_ctm[sf]) for sf in curr_fm):
                                carry_churn_titles.add((p, prev_ctm[fid]))
                        rem_strict -= min(p_cap, len(p_fresh))
                withheld = raw_reduction - net_reduction
                spend_raw = eff_net_reduction + withheld
                if spend_raw > 0 and pools:
                    rem_raw = spend_raw
                    path_drops = {p: max(0, prev_fc.get(p, 0) - curr_fc.get(p, 0)) for p in touched}
                    updated_pools: list[_RelocPool] = []
                    for pool in pools:
                        if rem_raw > 0 and pool.budget > 0:
                            avail = min(pool.budget, sum(pool.dst_counts.get(p, 0) for p in touched))
                            drop_on_pool = sum(min(pool.dst_counts[p], path_drops.get(p, 0)) for p in touched if p in pool.dst_counts)
                            take = min(avail, rem_raw, drop_on_pool)
                            if take > 0:
                                rem_raw -= take
                                pool.budget -= take
                                rem_take = take
                                for p in sorted(p for p in touched if p in pool.dst_counts):
                                    d = min(rem_take, pool.dst_counts[p], path_drops.get(p, 0))
                                    if d > 0:
                                        pool.dst_counts[p] -= d
                                        path_drops[p] -= d
                                        rem_take -= d
                                        if pool.dst_counts[p] == 0:
                                            del pool.dst_counts[p]
                                        # Prefer consuming fid_origins entries that actually relocated or disappeared from p.
                                        cand_fids = sorted(
                                            (fid for fid, (dp, _srcs) in pool.fid_origins.items() if dp == p),
                                            key=lambda f: (0 if f in reloc_src_fids else (1 if curr_fm.get(f) != p else 2), f),
                                        )
                                        taken_by_fid = 0
                                        for cfid in cand_fids[:d]:
                                            _dp, srcs = pool.fid_origins.pop(cfid)
                                            was_cred = cfid in pool.credited_fids
                                            pool.credited_fids.discard(cfid)
                                            taken_by_fid += 1
                                            for idx_k, sp in enumerate(srcs):
                                                pm = pool.pairs_by_idx[idx_k]
                                                if pm.get((sp, p), 0) > 0:
                                                    pm[(sp, p)] -= 1
                                                    if pm[(sp, p)] == 0:
                                                        del pm[(sp, p)]
                                                if was_cred and idx_k < len(pool.credited_pairs_by_idx):
                                                    cm = pool.credited_pairs_by_idx[idx_k]
                                                    if cm.get((sp, p), 0) > 0:
                                                        cm[(sp, p)] -= 1
                                                        if cm[(sp, p)] == 0: del cm[(sp, p)]  # noqa: E701
                                            consumed_fid_origins[cfid] = (pool.before_idx, srcs)
                                        rem_pair_d = d - taken_by_fid
                                        if rem_pair_d > 0:
                                            for pm in pool.pairs_by_idx:
                                                rem_d = rem_pair_d
                                                for sp, dp in sorted(k for k in pm if k[1] == p):
                                                    if rem_d <= 0:
                                                        break
                                                    take_pair = min(rem_d, pm[(sp, dp)])
                                                    pm[(sp, dp)] -= take_pair
                                                    if pm[(sp, dp)] == 0:
                                                        del pm[(sp, dp)]
                                                    rem_d -= take_pair
                        if pool.budget > 0 or any(pool.pairs_by_idx) or any(pool.credited_dst.values()):
                            updated_pools.append(pool)
                    pools[:] = updated_pools
                all_moves: list[tuple[str, str, str, str, bool, bool]] = [
                    *(
                        (
                            sf, df, sp, dp,
                            sf in lane_churn_fids or (sf in prev_ctm and any(cp == sp and _titles_similar(prev_ctm[sf], crt) for cp, crt in lane_churn_titles)),
                            True,
                        )
                        for sf, df, sp, dp in relocated_items
                    ),
                    *((sf, df, sp, dp, is_cred, False) for sf, df, sp, dp, is_cred in touched_moves),
                ]
                if all_moves:
                    # codex:bb3f32eafbcf766cd616, codex:01d1c3bcb3bc795cade7, codex:e51383466e5f05c279e4:
                    # Inherit provenance keyed strictly by moving finding_id and always remove stale relocation credit from the previous destination.
                    transferred_budget = 0
                    for src_fid, dst_fid, src_p, _dst_p, _is_cred, _is_reloc in all_moves:
                        if src_fid != dst_fid:
                            for pool in pools:
                                for fset in pool.credited_dst_fids.values():
                                    if src_fid in fset:
                                        fset.discard(src_fid); fset.add(dst_fid)  # noqa: E702
                        if src_fid in consumed_fid_origins:
                            continue
                        kept_pools: list[_RelocPool] = []
                        found_prov = False
                        for pool in pools:
                            if not found_prov and src_fid in pool.fid_origins and pool.fid_origins[src_fid][0] == src_p:
                                found_prov = True
                                _dp, srcs = pool.fid_origins.pop(src_fid)
                                was_cred = src_fid in pool.credited_fids
                                pool.credited_fids.discard(src_fid)
                                if pool.dst_counts.get(src_p, 0) > 0:
                                    pool.dst_counts[src_p] -= 1
                                    if pool.dst_counts[src_p] == 0:
                                        del pool.dst_counts[src_p]
                                if was_cred and srcs:
                                    pool.credited_dst[src_p] = pool.credited_dst.get(src_p, 0) + 1
                                    pool.credited_dst_fids.setdefault(src_p, set()).add(dst_fid)
                                for idx_k, sp in enumerate(srcs):
                                    pm = pool.pairs_by_idx[idx_k]
                                    if pm.get((sp, src_p), 0) > 0:
                                        pm[(sp, src_p)] -= 1
                                        if pm[(sp, src_p)] == 0:
                                            del pm[(sp, src_p)]
                                    if was_cred and idx_k < len(pool.credited_pairs_by_idx):
                                        cm = pool.credited_pairs_by_idx[idx_k]
                                        if cm.get((sp, src_p), 0) > 0:
                                            cm[(sp, src_p)] -= 1
                                            if cm[(sp, src_p)] == 0: del cm[(sp, src_p)]  # noqa: E701
                                remaining_dst = sum(pool.dst_counts.values())
                                if pool.budget > remaining_dst:
                                    transferred_budget += pool.budget - remaining_dst
                                    pool.budget = remaining_dst
                                consumed_fid_origins[src_fid] = (len(srcs), srcs)
                            if pool.budget > 0 or any(pool.pairs_by_idx) or any(pool.credited_dst.values()):
                                kept_pools.append(pool)
                        pools[:] = kept_pools
                    dst_counts_new: dict[str, int] = {}
                    hist_len = len(hist)
                    pairs_by_idx_new: list[dict[tuple[str, str], int]] = [{} for _ in range(hist_len)]
                    cred_pairs_by_idx_new: list[dict[tuple[str, str], int]] = [{} for _ in range(hist_len)]
                    fid_origins_new: dict[str, tuple[str, list[str]]] = {}
                    cred_fids_new: set[str] = set()
                    uncredited_reloc = 0
                    uncredited_total = 0
                    for src_fid, dst_fid, src_p, dst_p, is_cred, is_reloc in all_moves:
                        if is_cred:
                            carry_churn_fids.add(dst_fid)
                            cred_fids_new.add(dst_fid)
                            if dst_fid in curr_ctm: carry_churn_titles.add((dst_p, curr_ctm[dst_fid]))  # noqa: E701
                        else:
                            uncredited_total += 1
                            if is_reloc: uncredited_reloc += 1  # noqa: E701
                        dst_counts_new[dst_p] = dst_counts_new.get(dst_p, 0) + 1
                        chain_entry = consumed_fid_origins.get(src_fid)
                        orig_srcs: list[str] = []
                        for idx in range(hist_len):
                            orig_src = chain_entry[1][idx] if (chain_entry is not None and idx < chain_entry[0]) else src_p
                            orig_srcs.append(orig_src)
                            pm = pairs_by_idx_new[idx]
                            pm[(orig_src, dst_p)] = pm.get((orig_src, dst_p), 0) + 1
                            if is_cred:
                                cm = cred_pairs_by_idx_new[idx]
                                cm[(orig_src, dst_p)] = cm.get((orig_src, dst_p), 0) + 1
                        fid_origins_new[dst_fid] = (dst_p, orig_srcs)
                    new_budget = min(uncredited_total, min(uncredited_reloc, withheld) + transferred_budget)
                    pools.append(_RelocPool(hist_len, dst_counts_new, pairs_by_idx_new, new_budget, fid_origins_new, {}, cred_pairs_by_idx_new, cred_fids_new))
                curr_new_fids = set(curr_fm) - set(prev_fm or ())
                moved_dst_fids = {df for _sf, df, _sp, _dp, _ic, _ir in all_moves}
                cred_reappear_dst: dict[str, int] = {}
                cred_reappear_origins: dict[str, tuple[str, list[str]]] = {}
                cred_reappear_fids: set[str] = set()
                cred_reappear_dst_fids: dict[str, set[str]] = {}
                for fid in curr_new_fids - moved_dst_fids:
                    if fid in lane_churn_fids or (fid in curr_ctm and any(cp == curr_fm[fid] and _titles_similar(curr_ctm[fid], crt) for cp, crt in lane_churn_titles)):
                        dp = curr_fm[fid]
                        cred_reappear_dst[dp] = cred_reappear_dst.get(dp, 0) + 1
                        cred_reappear_origins[fid] = (dp, [])
                        cred_reappear_fids.add(fid)
                        cred_reappear_dst_fids.setdefault(dp, set()).add(fid)
                if cred_reappear_dst:
                    pools.append(_RelocPool(len(hist), {}, [{} for _ in range(len(hist))], 0, cred_reappear_origins, cred_reappear_dst, [], cred_reappear_fids, cred_reappear_dst_fids))
                untouched_new_fids = {fid for fid in curr_new_fids if curr_fm[fid] not in touched}
                if all(fid in curr_tm and fid in curr_ctm for fid in untouched_new_fids) and untouched_new_fids.isdisjoint(lane_churn_fids):
                    new_pt = {(curr_fm[fid], curr_ctm[fid]) for fid in curr_new_fids if fid in curr_ctm}
                    churn_fids: set[str] = set()
                    for p in sorted(touched):
                        pf_prev = {fid for fid, fp in (prev_fm or {}).items() if fp == p}
                        pf_curr = {fid for fid, fp in curr_fm.items() if fp == p}
                        p_min = _min_hist_sum(hist, frozenset({p}), pools, {p: pf_curr})
                        if not pf_prev or not pf_curr or p_min <= 0 or len(pf_curr) < p_min: continue  # noqa: E701
                        if not pf_prev.isdisjoint(curr_fm) or not pf_prev.isdisjoint(reloc_src_fids) or not pf_prev.isdisjoint(lane_churn_fids) or not pf_prev.isdisjoint(lane_reintro_fids): continue  # noqa: E701
                        if not pf_curr.isdisjoint(lane_seen_fids) or not all(fid in prev_ctm for fid in pf_prev) or not all(fid in curr_ctm for fid in pf_curr): continue  # noqa: E701
                        p_prev_pt = {(p, prev_ctm[fid]) for fid in pf_prev}
                        p_curr_pt = {(p, curr_ctm[fid]) for fid in pf_curr}
                        if any(sp == p and _titles_similar(ct, st) for _, ct in p_curr_pt for sp, st in lane_seen_titles) or any(_titles_similar(pt, nt) for _, pt in p_prev_pt for _, nt in new_pt) or any(_titles_similar(pt, ct) for _, pt in p_prev_pt for _, ct in p_curr_pt) or any(cp == p and _titles_similar(pt, crt) for _, pt in p_prev_pt for cp, crt in (lane_churn_titles | lane_reintro_titles)): continue  # noqa: E701
                        churn_fids |= pf_prev
                    churn_add = min(len(churn_fids), max(0, len(effective_resolved) - already_churn - eff_net_reduction)) if churn_fids else 0
                    round_reduction += churn_add
                    non_churn_fresh = len((effective_resolved - already_churn_fids) - churn_fids)
                    churn_credit_cnt = min(len(churn_fids), max(churn_add, eff_net_reduction + churn_add - non_churn_fresh)) if churn_fids else 0
                    if churn_credit_cnt > 0:
                        credited_churn = set(sorted(churn_fids)[:churn_credit_cnt])
                        lane_churn_fids |= credited_churn
                        lane_churn_titles |= {((prev_fm or {})[fid], prev_ctm[fid]) for fid in credited_churn if fid in prev_ctm}
                        for pool in pools:
                            for cfid in sorted(credited_churn):
                                if cfid in pool.fid_origins:
                                    dst_p, srcs = pool.fid_origins.pop(cfid)
                                    was_cred = cfid in pool.credited_fids
                                    pool.credited_fids.discard(cfid)
                                    if pool.dst_counts.get(dst_p, 0) > 1: pool.dst_counts[dst_p] -= 1  # noqa: E701
                                    else: pool.dst_counts.pop(dst_p, None)  # noqa: E701
                                    for idx_k, sp in enumerate(srcs):
                                        pm = pool.pairs_by_idx[idx_k]
                                        if pm.get((sp, dst_p), 0) > 1: pm[(sp, dst_p)] -= 1  # noqa: E701
                                        else: pm.pop((sp, dst_p), None)  # noqa: E701
                                        if was_cred and idx_k < len(pool.credited_pairs_by_idx):
                                            cm = pool.credited_pairs_by_idx[idx_k]
                                            if cm.get((sp, dst_p), 0) > 1: cm[(sp, dst_p)] -= 1  # noqa: E701
                                            else: cm.pop((sp, dst_p), None)  # noqa: E701
                                    pool.budget = min(pool.budget, sum(pool.dst_counts.values()))
                        pools[:] = [pool for pool in pools if pool.budget > 0 or any(pool.pairs_by_idx) or any(pool.credited_dst.values())]
                lane_churn_fids |= carry_churn_fids
                lane_churn_titles |= carry_churn_titles
                for fid in curr_new_fids:
                    if fid in lane_seen_fids:
                        lane_reintro_fids.add(fid)
                    if fid in curr_ctm and any(sp == curr_fm[fid] and _titles_similar(curr_ctm[fid], st) for sp, st in lane_seen_titles):
                        lane_reintro_fids.add(fid)
                        lane_reintro_titles.add((curr_fm[fid], curr_ctm[fid]))
            hist.append(dict(curr_fc))
            prev_counts[lane] = dict(curr_fc)
            prev_fmaps[lane] = dict(curr_fm)
            prev_tmaps[lane] = dict(curr_tm)
            prev_ctmaps[lane] = dict(curr_ctm)
            lane_seen_fids |= set(curr_fm)
            lane_seen_titles |= {(curr_fm[fid], t) for fid, t in curr_ctm.items() if fid in curr_fm}
        if round_reduction > 0:
            counted_rounds += 1
            resolved_progress_count += round_reduction
            if len(summary.p2_lanes) == 1:
                lane_only = next(iter(summary.p2_lanes))
                single_lane_streak = single_lane_streak + 1 if lane_only == single_lane_name else 1
                single_lane_name = lane_only
            else:
                single_lane_name, single_lane_streak = None, 0
        else:
            single_lane_name, single_lane_streak = None, 0

    remaining_ids = current_summary.finding_ids if current_summary is not None else ()

    def _result(eligible: bool, reason: str, *, limit: int | None = p2_round_limit) -> P2CapEvaluation:
        return P2CapEvaluation(eligible, reason, counted_rounds, limit, require_owner, remaining_ids, resolved_progress_count, target_sha)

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
    ):
        if failed:
            return _result(False, reason)
    if counted_rounds >= p2_round_limit:
        return _result(False, "owner_decision_required") if require_owner else _result(True, "p2_round_limit_reached")
    single_lane_limit = min(p2_round_limit, single_lane_convergence_rounds)
    if (
        not require_owner
        and required_lanes_norm is not None
        and len(required_lanes_norm) >= 2
        and len(current_summary.p2_lanes) == 1
        and single_lane_streak >= single_lane_limit
    ):
        return _result(True, "p2_single_lane_convergence_reached", limit=single_lane_limit)
    return _result(False, "below_p2_round_limit")


def format_p2_cap_graduation_marker(
    *, head_sha: str, counted_rounds: int, limit: int, followup_issue: int | str,
    remaining_finding_ids: Iterable[str] = (), pr_number: int | None = None,
    base_ref: str | None = None, base_sha: str | None = None,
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
    if base_ref is not None:
        cleaned_ref = base_ref.strip() if isinstance(base_ref, str) else ""
        if not cleaned_ref or len(cleaned_ref) > 200 or _CONTROL_CHARS_RE.search(cleaned_ref):
            raise ValueError("base_ref must be a clean non-empty branch ref")
        payload["base_ref"] = cleaned_ref
    if base_sha is not None:
        payload["base_sha"] = _check_sha(base_sha, name="base_sha")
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
