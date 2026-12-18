"""Offline cross-vendor reviewer calibration and orthogonality benchmark engine (#1178)."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
import json
import math
import re
from typing import Any

from . import reviewer_spend
from .seeded_corpus_controls import EXTRA_CLEAN_CONTROL_SPECS, EXTRA_P0P1_SPECS
from .seeded_corpus_p0p1 import P0P1_DEFECT_CLASSES, P0P1_SEEDED_SPECS

SCHEMA = "code_mower.calibrationBenchmark.v1"
DEFECT_CLASSES: tuple[str, ...] = (
    "deadlock", "bundle_leak", "readonly_container",
    "fail_open_validation", "snapshot_race", "rate_limit_starvation",
    *P0P1_DEFECT_CLASSES,
)
VALID_SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3")
SEVERITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
BLOCKING_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})
HIGH_SEVERITIES: frozenset[str] = frozenset({"P0", "P1"})
DEFAULT_MIN_P0P1_RECALL: float = 0.80
DEFAULT_PARITY_MAX_CLEAN_CONTROL_FPR: float = 0.05
VALID_VERDICTS: frozenset[str] = frozenset({"PASS", "BLOCKED"})
ALLOWED_FINDING_KEYS: frozenset[str] = frozenset({"file", "line", "severity", "title", "finding_id"})
REDACTED_PATH = "[redacted-path]"
MAX_LINE, MAX_PATH_CHARS, MAX_TEXT_CHARS, WILSON_Z_95 = 1_000_000, 160, 240, 1.959963984540054

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_VENDOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_PERSONAL_ROOTS = frozenset({"users", "home", "private"})
_UNSAFE_TEXT_RE = (
    re.compile(r"(?:^|(?<=[\s'\"`(\[=:]))(?:/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+|~/[^\s'\"`<>|)]*|[A-Za-z]:[\\/][^\s'\"`<>|)]*|\\\\[A-Za-z0-9._-]+\\[^\s'\"`<>|)]*|(?:Users|home)/[A-Za-z0-9._-]+/)"),
    re.compile(r"file://[^\s'\"`<>|)]*|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|```|\bdiff --git\b|@@\s*-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s*@@", flags=re.IGNORECASE),
    re.compile(r"\b[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)\b\s*[:=]\s*['\"]?[A-Za-z0-9_./+=-]{8,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._+/=-]{12,}", flags=re.IGNORECASE),
)


def _set(obj: Any, **fields: Any) -> None:
    for k, v in fields.items():
        object.__setattr__(obj, k, v)


def _iter_items(value: Any, name: str) -> Iterable[Any]:
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise ValueError(f"{name} must be an iterable")
    return value


def _check_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or any(0xD800 <= ord(c) <= 0xDFFF or ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in value):
        raise ValueError(f"{name} must be a clean string without control chars, NUL bytes, or surrogates")
    return value


def _require_int(value: Any, name: str, *, min_value: int = 1, max_value: int = MAX_LINE) -> int:
    if isinstance(value, bool) or type(value) is not int or not (min_value <= value <= max_value):
        raise ValueError(f"{name} must be an integer in [{min_value}, {max_value}] (bool not allowed)")
    return value


def _require_id(value: Any, name: str, *, vendor: bool = False) -> str:
    cleaned = _check_str(value, name).strip()
    cleaned, pat = (cleaned.lower(), _VENDOR_ID_RE) if vendor else (cleaned, _ID_RE)
    if not pat.fullmatch(cleaned):
        raise ValueError(f"{name} must match {pat.pattern}")
    return cleaned


def _require_clean_text(value: Any, name: str) -> str:
    cleaned = _check_str(value, name).strip()
    if not cleaned or len(cleaned) > MAX_TEXT_CHARS or any(p.search(cleaned) for p in _UNSAFE_TEXT_RE):
        raise ValueError(f"{name} must be clean non-empty text (<= {MAX_TEXT_CHARS} chars, no paths/secrets/diffs)")
    return cleaned


def normalize_relative_path(value: Any, name: str = "file_path") -> str:
    """Validate and normalize a repository-relative POSIX path."""
    raw = _check_str(value, name).strip()
    if not raw or len(raw) > MAX_PATH_CHARS or "\\" in raw or raw.startswith(("/", "~")) or raw.lower().startswith("file://") or _DRIVE_RE.match(raw):
        raise ValueError(f"{name} must be a relative POSIX path without backslashes or roots")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw or raw.endswith("/") or "//" in raw:
        raise ValueError(f"{name} must not have empty path segments")
    parts = raw.split("/")
    if parts[0].lower() in _PERSONAL_ROOTS or any(p in {"", ".", "..", "~"} or not _SAFE_SEG_RE.fullmatch(p) for p in parts):
        raise ValueError(f"{name} contains disallowed or traversal path segments")
    return "/".join(parts)


def _norm_enum(value: Any, name: str, allowed: Iterable[str], *, upper: bool = True) -> str:
    cleaned = _check_str(value, name).strip()
    cleaned = cleaned.upper() if upper else cleaned
    if cleaned not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)}")
    return cleaned


def _ratio(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    val = round(num / den, 6) + 0.0
    if not math.isfinite(val):
        raise ValueError("non-finite ratio")
    return val


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, (tuple, list)):
        return [_to_jsonable(v) for v in value]
    return {k: _to_jsonable(v) for k, v in value.items()} if isinstance(value, dict) else value


def wilson_95_interval(successes: int, trials: int) -> tuple[float, float] | None:
    """Deterministic Wilson score 95% confidence interval, or None when trials == 0."""
    _require_int(trials, "trials", min_value=0)
    _require_int(successes, "successes", min_value=0, max_value=trials)
    if trials == 0:
        return None
    p, z2 = successes / trials, WILSON_Z_95 * WILSON_Z_95
    denom = 1.0 + z2 / trials
    center, margin = (p + z2 / (2.0 * trials)) / denom, (WILSON_Z_95 / denom) * math.sqrt((p * (1.0 - p) + z2 / (4.0 * trials)) / trials)
    low, high = max(0.0, min(1.0, round(center - margin, 6))) + 0.0, min(1.0, round(center + margin, 6)) + 0.0
    high = max(low, high)
    if not (math.isfinite(low) and math.isfinite(high)):
        raise ValueError("non-finite Wilson confidence interval")
    return (low, high)


@dataclass(frozen=True)
class DefectGroundTruth:
    case_id: str
    defect_class: str
    file_path: str
    line_start: int
    line_end: int
    expected_severity: str
    spoiler_free_summary: str

    def __post_init__(self) -> None:
        start, end = _require_int(self.line_start, "line_start"), _require_int(self.line_end, "line_end")
        if start > end:
            raise ValueError("line_start must be <= line_end")
        _set(self, case_id=_require_id(self.case_id, "case_id"), defect_class=_norm_enum(self.defect_class, "defect_class", DEFECT_CLASSES, upper=False),
             file_path=normalize_relative_path(self.file_path, "file_path"), line_start=start, line_end=end,
             expected_severity=_norm_enum(self.expected_severity, "expected_severity", VALID_SEVERITIES),
             spoiler_free_summary=_require_clean_text(self.spoiler_free_summary, "spoiler_free_summary"))


@dataclass(frozen=True)
class BenchmarkCase:
    case_id: str
    title: str
    defects: tuple[DefectGroundTruth, ...]
    clean_control: bool

    def __post_init__(self) -> None:
        cid = _require_id(self.case_id, "case_id")
        if not isinstance(self.defects, tuple) or not all(isinstance(d, DefectGroundTruth) and d.case_id == cid for d in self.defects):
            raise ValueError("defects must be a tuple of DefectGroundTruth matching case_id")
        if type(self.clean_control) is not bool or self.clean_control != (len(self.defects) == 0):
            raise ValueError("clean_control must be a bool equal to (len(defects) == 0)")
        _set(self, case_id=cid, title=_require_clean_text(self.title, "title"))


@dataclass(frozen=True)
class ReviewerFinding:
    file: str
    line: int
    severity: str
    title: str
    finding_id: str | None = None

    def __post_init__(self) -> None:
        raw_file = _check_str(self.file, "finding.file").strip()
        norm_file = REDACTED_PATH if raw_file == REDACTED_PATH else normalize_relative_path(raw_file, "finding.file")
        _set(self, file=norm_file, line=_require_int(self.line, "finding.line", min_value=0),
             severity=_norm_enum(self.severity, "finding.severity", VALID_SEVERITIES), title=_require_clean_text(self.title, "finding.title"),
             finding_id=None if self.finding_id is None else _require_id(self.finding_id, "finding.finding_id"))

    @classmethod
    def from_record(cls, raw: ReviewerFinding | Mapping[str, Any]) -> ReviewerFinding:
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            raise ValueError("finding must be a ReviewerFinding or mapping")
        keys = set(raw.keys())
        if keys - ALLOWED_FINDING_KEYS or {"file", "line", "severity", "title"} - keys:
            raise ValueError("finding must contain only #1165 keys (file, line, severity, title, optional finding_id)")
        return cls(raw["file"], raw["line"], raw["severity"], raw["title"], raw.get("finding_id"))


@dataclass(frozen=True)
class VendorRunInput:
    vendor_id: str
    case_id: str
    verdict: str
    findings: tuple[ReviewerFinding, ...]

    def __post_init__(self) -> None:
        parsed = tuple(ReviewerFinding.from_record(x) for x in _iter_items(self.findings, "findings"))
        seen_ids: set[str] = set()
        for item in parsed:
            if item.finding_id is not None:
                if item.finding_id in seen_ids:
                    raise ValueError(f"duplicate finding_id in vendor run: {item.finding_id!r}")
                seen_ids.add(item.finding_id)
        _set(self, vendor_id=_require_id(self.vendor_id, "vendor_id", vendor=True), case_id=_require_id(self.case_id, "case_id"),
             verdict=_norm_enum(self.verdict, "verdict", VALID_VERDICTS), findings=parsed)


@dataclass(frozen=True)
class VendorCalibrationMetrics:
    vendor_id: str
    cases_evaluated: int
    defective_cases: int
    clean_control_cases: int
    total_seeded_defects: int
    true_positives: int
    false_negatives: int
    false_positives: int
    blocking_false_positives: int
    recall: float | None
    recall_wilson_95: tuple[float, float] | None
    precision: float | None
    clean_control_fpr: float | None
    severity_exact_match_rate: float | None
    severity_under_rate: float | None
    severity_over_rate: float | None
    clean_control_false_positives: int | None = None
    p0_p1_recall: float | None = None
    p0_p1_defects: int = 0
    p0_p1_true_positives: int = 0
    def to_dict(self) -> dict[str, Any]: return _to_jsonable(asdict(self))


def _require_unit_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or type(value) not in (int, float) or not math.isfinite(value) or not (0.0 <= float(value) <= 1.0):
        raise ValueError(f"{name} must be a finite number in [0.0, 1.0]")
    return float(value)


def _require_nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer (bool not allowed)")
    return value


def calibration_parity_passed(
    metrics: VendorCalibrationMetrics,
    *,
    min_p0p1_recall: float = DEFAULT_MIN_P0P1_RECALL,
    max_clean_control_fpr: float = DEFAULT_PARITY_MAX_CLEAN_CONTROL_FPR,
    expected_cases: int | None = None,
) -> bool:
    """Return True iff unrounded P0/P1 recall meets floor, FPR is strictly below cap, and coverage matches."""
    if not isinstance(metrics, VendorCalibrationMetrics):
        raise ValueError("metrics must be a VendorCalibrationMetrics instance")
    min_rec = Fraction(str(_require_unit_float(min_p0p1_recall, "min_p0p1_recall")))
    max_fpr = Fraction(str(_require_unit_float(max_clean_control_fpr, "max_clean_control_fpr")))
    if expected_cases is not None and metrics.cases_evaluated != _require_int(expected_cases, "expected_cases", min_value=1):
        return False
    p0p1_tot = _require_nonneg_int(metrics.p0_p1_defects, "metrics.p0_p1_defects")
    p0p1_tp = _require_nonneg_int(metrics.p0_p1_true_positives, "metrics.p0_p1_true_positives")
    ctrl_tot = _require_nonneg_int(metrics.clean_control_cases, "metrics.clean_control_cases")
    if p0p1_tp > p0p1_tot:
        raise ValueError("metrics numerator count cannot exceed denominator count")
    if metrics.clean_control_false_positives is None:
        return False
    ctrl_fp = _require_nonneg_int(metrics.clean_control_false_positives, "metrics.clean_control_false_positives")
    if ctrl_fp > ctrl_tot:
        raise ValueError("metrics numerator count cannot exceed denominator count")
    if p0p1_tot == 0 or ctrl_tot == 0 or metrics.p0_p1_recall is None or metrics.clean_control_fpr is None:
        return False
    rec_val = _require_unit_float(metrics.p0_p1_recall, "metrics.p0_p1_recall")
    fpr_val = _require_unit_float(metrics.clean_control_fpr, "metrics.clean_control_fpr")
    if round(rec_val, 6) + 0.0 != _ratio(p0p1_tp, p0p1_tot) or round(fpr_val, 6) + 0.0 != _ratio(ctrl_fp, ctrl_tot):
        raise ValueError("metrics rate fields must match raw counts")
    return Fraction(p0p1_tp, p0p1_tot) >= min_rec and Fraction(ctrl_fp, ctrl_tot) < max_fpr


@dataclass(frozen=True)
class OrthogonalitySummary:
    vendor_a: str
    vendor_b: str
    shared_defects_evaluated: int
    both_caught: int
    union_caught: int
    only_vendor_a: int
    only_vendor_b: int
    neither_caught: int
    combined_recall: float | None
    unique_catch_rate_a: float | None
    unique_catch_rate_b: float | None
    jaccard_agreement: float | None
    def to_dict(self) -> dict[str, Any]: return _to_jsonable(asdict(self))


@dataclass(frozen=True)
class CalibrationBenchmarkReport:
    schema: str
    line_tolerance: int
    cases_total: int
    defective_cases_total: int
    clean_control_cases_total: int
    seeded_defects_total: int
    defect_classes: tuple[str, ...]
    vendors: tuple[VendorCalibrationMetrics, ...]
    orthogonality: tuple[OrthogonalitySummary, ...]
    def to_dict(self) -> dict[str, Any]: return _to_jsonable(asdict(self))
    def to_json(self) -> str: return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)


def default_seeded_benchmark_cases() -> tuple[BenchmarkCase, ...]:
    """Return 51 sanitized deterministic cases: 36 defective cases across all defect classes plus 15 clean controls."""
    specs = (
        ("case-deadlock-01", "Inverted lock acquisition order", "deadlock", "src/runtime/lock_pool.py", 42, 58, "P0", "Nested mutex acquisition in opposite order across worker callbacks"),
        ("case-bundle-leak-02", "Server secret imported into client bundle", "bundle_leak", "web/client/config_loader.ts", 18, 26, "P0", "Client entry point imports server-only signing configuration helper"),
        ("case-readonly-container-03", "Unchecked write on read-only rootfs", "readonly_container", "src/worker/cache_writer.py", 71, 84, "P1", "Cache initialization writes inside read-only container image layer"),
        ("case-fail-open-04", "Fail-open signature verification fallback", "fail_open_validation", "src/auth/token_gate.py", 105, 122, "P0", "Malformed verification payload bypasses rejection and returns allowed"),
        ("case-snapshot-race-05", "Non-atomic snapshot swap race", "snapshot_race", "src/storage/snapshot_store.py", 63, 79, "P1", "Concurrent reader observes partially truncated snapshot during rotation"),
        ("case-rate-limit-06", "Retry loop starves rate-limit budget", "rate_limit_starvation", "src/scheduler/retry_queue.py", 88, 104, "P2", "Immediate retry without backoff exhausts shared upstream quota"),
    )
    original_defective = tuple(BenchmarkCase(cid, title, (DefectGroundTruth(cid, dcls, path, s, e, sev, msg),), False) for cid, title, dcls, path, s, e, sev, msg in specs)
    original_controls = (BenchmarkCase("case-clean-control-07", "Clean bounded cache refactor", (), True), BenchmarkCase("case-clean-control-08", "Clean strict schema validation update", (), True))
    expanded_defective = tuple(
        BenchmarkCase(cid, title, (DefectGroundTruth(cid, dcls, path, s, e, sev, msg),), False)
        for cid, title, dcls, path, s, e, sev, msg, _hs, _lines in (*P0P1_SEEDED_SPECS, *EXTRA_P0P1_SPECS)
    )
    extra_controls = tuple(BenchmarkCase(cid, title, (), True) for cid, title, _path, _hs, _lines in EXTRA_CLEAN_CONTROL_SPECS)
    return original_defective + original_controls + expanded_defective + extra_controls


def _match_case(defects: tuple[DefectGroundTruth, ...], findings: tuple[ReviewerFinding, ...], tol: int) -> tuple[dict[int, int], list[int]]:
    """Exact maximum-cardinality min-cost bipartite matching (distance, severity error, indices)."""
    nd, nf = len(defects), len(findings)
    if not nd or not nf:
        return {}, list(range(nf))
    src, sink, zero = 0, nd + nf + 1, (0, 0, 0, 0)
    adj: list[list[list[Any]]] = [[] for _ in range(sink + 1)]

    def add_edge(u: int, v: int, cost: tuple[int, int, int, int]) -> None:
        adj[u].append([v, len(adj[v]), 1, cost])
        adj[v].append([u, len(adj[u]) - 1, 0, (-cost[0], -cost[1], -cost[2], -cost[3])])

    eligible_f: set[int] = set()
    seen_keys: set[tuple[str, int, str, str]] = set()
    for f_idx, f in enumerate(findings):
        key = (f.file, f.line, f.severity, f.title)
        if key not in seen_keys:
            seen_keys.add(key)
            eligible_f.add(f_idx)
    for d_idx, d in enumerate(defects):
        add_edge(src, 1 + d_idx, zero)
        low, high, exp_rank = d.line_start - tol, d.line_end + tol, SEVERITY_RANK[d.expected_severity]
        for f_idx, f in enumerate(findings):
            if f_idx in eligible_f and f.line > 0 and f.file != REDACTED_PATH and f.file == d.file_path and low <= f.line <= high:
                dist = max(0, d.line_start - f.line, f.line - d.line_end)
                add_edge(1 + d_idx, 1 + nd + f_idx, (dist, abs(SEVERITY_RANK[f.severity] - exp_rank), f_idx, d_idx))
    for f_idx in range(nf):
        add_edge(1 + nd + f_idx, sink, zero)

    while True:
        best: list[tuple[int, int, int, int] | None] = [None] * (sink + 1)
        prev_u, prev_e, in_q, q = [-1] * (sink + 1), [-1] * (sink + 1), [False] * (sink + 1), deque([src])
        best[src], in_q[src] = zero, True
        while q:
            u = q.popleft()
            in_q[u], bu = False, best[u]
            if bu is None:
                continue
            for ei, (v, _, cap, c) in enumerate(adj[u]):
                if cap <= 0:
                    continue
                cand = (bu[0] + c[0], bu[1] + c[1], bu[2] + c[2], bu[3] + c[3])
                if best[v] is None or cand < best[v]:
                    best[v], prev_u[v], prev_e[v] = cand, u, ei
                    if not in_q[v]:
                        in_q[v] = True
                        q.append(v)
        if best[sink] is None:
            break
        cur = sink
        while cur != src:
            u, ei = prev_u[cur], prev_e[cur]
            edge = adj[u][ei]
            edge[2] -= 1
            adj[cur][edge[1]][2] += 1
            cur = u

    matched_d: dict[int, int] = {}
    matched_f: set[int] = set()
    for d_idx in range(nd):
        for v, _, cap, _ in adj[1 + d_idx]:
            if 1 + nd <= v < sink and cap == 0:
                matched_d[d_idx] = v - (1 + nd)
                matched_f.add(v - (1 + nd))
                break
    return matched_d, [i for i in range(nf) if i not in matched_f]


def evaluate_calibration_benchmark(
    cases: Iterable[BenchmarkCase], vendor_runs: Iterable[VendorRunInput], *, line_tolerance: int = 5
) -> CalibrationBenchmarkReport:
    """Evaluate vendor runs against benchmark cases with deterministic matching and metrics."""
    tol = _require_int(line_tolerance, "line_tolerance", min_value=0)
    case_map: dict[str, BenchmarkCase] = {}
    for case in _iter_items(cases, "cases"):
        if not isinstance(case, BenchmarkCase) or case.case_id in case_map:
            raise ValueError("cases must contain unique BenchmarkCase instances")
        case_map[case.case_id] = case
    if not case_map:
        raise ValueError("cases must not be empty")
    runs_by_vendor: dict[str, dict[str, VendorRunInput]] = {}
    for run in _iter_items(vendor_runs, "vendor_runs"):
        if not isinstance(run, VendorRunInput) or run.case_id not in case_map:
            raise ValueError("vendor_runs must contain VendorRunInput instances for known case_ids")
        vc = runs_by_vendor.setdefault(run.vendor_id, {})
        if run.case_id in vc:
            raise ValueError(f"duplicate vendor run for ({run.vendor_id!r}, {run.case_id!r})")
        vc[run.case_id] = run

    vendor_ids, caught_by_vendor, vendor_metrics = sorted(runs_by_vendor), {}, []
    for vid in vendor_ids:
        vc, caught = runs_by_vendor[vid], set()
        def_c = ctrl_c = ctrl_fp = tot_def = tp = fp = blk_fp = exact = under = over = p0p1_tot = p0p1_tp = 0
        for cid in sorted(vc):
            case, run = case_map[cid], vc[cid]
            if case.clean_control:
                ctrl_c += 1
                ctrl_fp += run.verdict == "BLOCKED" or any(f.severity in BLOCKING_SEVERITIES for f in run.findings)
            else:
                def_c, tot_def = def_c + 1, tot_def + len(case.defects)
                p0p1_defects = tuple(d for d in case.defects if d.expected_severity in HIGH_SEVERITIES)
                p0p1_tot += len(p0p1_defects)
                if p0p1_defects and run.verdict == "BLOCKED":
                    blocking_findings = tuple(f for f in run.findings if f.severity in BLOCKING_SEVERITIES)
                    p0p1_tp += len(_match_case(p0p1_defects, blocking_findings, tol)[0])
            matched, unmatched = _match_case(case.defects, run.findings, tol)
            tp, fp = tp + len(matched), fp + len(unmatched)
            blk_fp += sum(1 for i in unmatched if run.findings[i].severity in BLOCKING_SEVERITIES)
            for d_idx, f_idx in matched.items():
                caught.add((cid, d_idx))
                diff = SEVERITY_RANK[run.findings[f_idx].severity] - SEVERITY_RANK[case.defects[d_idx].expected_severity]
                exact, under, over = exact + (diff == 0), under + (diff > 0), over + (diff < 0)
        caught_by_vendor[vid] = caught
        vendor_metrics.append(VendorCalibrationMetrics(
            vid, len(vc), def_c, ctrl_c, tot_def, tp, tot_def - tp, fp, blk_fp,
            _ratio(tp, tot_def), wilson_95_interval(tp, tot_def), _ratio(tp, tp + fp),
            _ratio(ctrl_fp, ctrl_c), _ratio(exact, tp), _ratio(under, tp), _ratio(over, tp), ctrl_fp,
            _ratio(p0p1_tp, p0p1_tot), p0p1_tot, p0p1_tp,
        ))

    orthogonality: list[OrthogonalitySummary] = []
    for i, va in enumerate(vendor_ids):
        for vb in vendor_ids[i + 1 :]:
            shared = sorted(cid for cid in (set(runs_by_vendor[va]) & set(runs_by_vendor[vb])) if not case_map[cid].clean_control)
            both = only_a = only_b = neither = 0
            for cid in shared:
                for d_idx in range(len(case_map[cid].defects)):
                    ah, bh = (cid, d_idx) in caught_by_vendor[va], (cid, d_idx) in caught_by_vendor[vb]
                    both, only_a, only_b, neither = both + (ah and bh), only_a + (ah and not bh), only_b + (bh and not ah), neither + (not ah and not bh)
            total, union = both + only_a + only_b + neither, both + only_a + only_b
            orthogonality.append(OrthogonalitySummary(
                va, vb, total, both, union, only_a, only_b, neither,
                _ratio(union, total), _ratio(only_a, union), _ratio(only_b, union), _ratio(both, union),
            ))
    ordered = tuple(case_map.values())
    return CalibrationBenchmarkReport(
        SCHEMA, tol, len(ordered), sum(not c.clean_control for c in ordered), sum(c.clean_control for c in ordered),
        sum(len(c.defects) for c in ordered), tuple(sorted({d.defect_class for c in ordered for d in c.defects})),
        tuple(vendor_metrics), tuple(orthogonality),
    )


def _opt_non_negative_usd(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or type(value) not in (int, float) or not math.isfinite(value) or value < 0.0:
        raise ValueError(f"{name} must be a non-negative finite number or None")
    return round(float(value), 6) + 0.0


def extract_cli_usage_cost(*payloads_or_texts: Any, derive_total: bool = True) -> dict[str, Any]:
    """Extract sanitized reviewer USD cost and token counts; missing cost is always ``None``."""
    return reviewer_spend.extract_reviewer_cost_from_envelope(payloads_or_texts[0], *payloads_or_texts[1:], derive_total=derive_total) if payloads_or_texts else reviewer_spend.extract_reviewer_cost_from_envelope(None, derive_total=derive_total)


def build_four_bucket_cost_entry(*, builder_usd: float | None = None, reviewer_usd: float | None = None, ci_infra_usd: float | None = None) -> dict[str, float | None]:
    """Build a 4-bucket cost entry preserving ``None`` for unmeasured buckets."""
    b, r, c = _opt_non_negative_usd(builder_usd, "builder_usd"), _opt_non_negative_usd(reviewer_usd, "reviewer_usd"), _opt_non_negative_usd(ci_infra_usd, "ci_infra_usd")
    measured = [v for v in (b, r, c) if v is not None]
    return {"builder_usd": b, "reviewer_usd": r, "ci_infra_usd": c, "total_usd": round(sum(measured), 6) + 0.0 if measured else None}


def extract_lane_usage_cost(raw_result: Mapping[str, Any]) -> tuple[dict[str, Any] | None, dict[str, float | None] | None]:
    """Extract sanitized `(usage_metrics, cost_buckets)` from a lane result mapping."""
    if not isinstance(raw_result, Mapping):
        return None, None
    usage_obj, cost_obj = raw_result.get("usage_metrics"), raw_result.get("cost")
    b = _opt_non_negative_usd(cost_obj.get("builder_usd"), "builder_usd") if isinstance(cost_obj, Mapping) else None
    ci = _opt_non_negative_usd(cost_obj.get("ci_infra_usd"), "ci_infra_usd") if isinstance(cost_obj, Mapping) else None
    if isinstance(cost_obj, Mapping) and "reviewer_usd" in cost_obj:
        _opt_non_negative_usd(cost_obj["reviewer_usd"], "reviewer_usd")
    direct = {k: v for k, v in raw_result.items() if reviewer_spend._normalize_metric_key(str(k)) in (reviewer_spend.COST_KEYS | {"usage", "stats", "model_usage"})}
    sources = [s for s in (usage_obj, cost_obj, direct) if isinstance(s, Mapping) and s]
    seen_revs: set[float] = set()
    def _scan_costs(obj: Mapping[str, Any], out: set[float]) -> None:
        for rk, rv in obj.items():
            nk = reviewer_spend._normalize_metric_key(str(rk))
            if nk in reviewer_spend.COST_KEYS and (val := _opt_non_negative_usd(rv, nk)) is not None:
                out.add(val)
            elif nk in {"model_usage", "stats"} and isinstance(rv, Mapping):
                models = rv.get("models") if nk == "stats" else rv
                for me in (e for e in (models.values() if isinstance(models, Mapping) else ()) if isinstance(e, Mapping)):
                    _scan_costs(me, m_seen := set())
                    if len(m_seen) > 1:
                        raise ValueError("conflicting reviewer_usd values in model entry")
                if (nv := extract_cli_usage_cost({nk: rv})["reviewer_usd"]) is not None:
                    out.add(nv)
            elif isinstance(rv, Mapping):
                _scan_costs(rv, out)
    for s in sources:
        _scan_costs(s, seen_revs)
    if len(seen_revs) > 1:
        raise ValueError("conflicting reviewer_usd values in lane result")
    has_null_total = any("total_tokens" in m and m["total_tokens"] is None for s in sources for m in (s, s.get("usage")) if isinstance(m, Mapping))
    usage_metrics = extract_cli_usage_cost(*sources, derive_total=not has_null_total) if sources else None
    if usage_metrics is not None and all(v is None for v in usage_metrics.values()):
        usage_metrics = None
    rev = usage_metrics["reviewer_usd"] if usage_metrics is not None else None
    return (usage_metrics, None) if (b is None and rev is None and ci is None) else (usage_metrics, build_four_bucket_cost_entry(builder_usd=b, reviewer_usd=rev, ci_infra_usd=ci))
