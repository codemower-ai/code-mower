"""Calibration-earned auto-approve policy parser and fail-closed evaluator (#1160)."""
from __future__ import annotations
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math, re  # noqa: E401
from types import MappingProxyType
from typing import Any
from . import calibration_benchmark as cb, calibration_suite, config as cm_config, policy_profiles, vendor_families

DECISION_SCHEMA = "code_mower.autoApproveDecision.v1"
DEFAULT_MAX_DIFF_BYTES, MAX_ALLOWED_DIFF_BYTES = 20_000, 1_500_000
DEFAULT_MAX_CHANGED_FILES, MAX_ALLOWED_CHANGED_FILES = 8, 500
DEFAULT_MIN_RECALL, DEFAULT_MAX_FPR, DEFAULT_MAX_CALIBRATION_AGE_DAYS, MAX_CALIBRATION_AGE_DAYS_LIMIT = 0.80, 0.10, 30, 365
_MAX_FUTURE_SKEW = timedelta(minutes=5)
_POS_INT_RE, _UNIT_FLOAT_RE = re.compile(r"^[1-9][0-9]{0,11}$"), re.compile(r"^(?:0(?:\.[0-9]{1,24})?|1(?:\.0{1,24})?)$")
PERMANENTLY_HUMAN_MANDATORY_PATHS: tuple[str, ...] = tuple(dict.fromkeys((
    *cm_config.DEFAULT_PROTECTED_PATHS, *policy_profiles.DEFAULT_CRITICAL_REGULATED_PREFIXES,
    ".github/", "migration/", "gate/", "src/code_mower/", "tools/",
)))
ALLOWED_POLICY_KEYS: frozenset[str] = frozenset({
    "enabled", "allowed_path_prefixes", "max_diff_bytes", "max_changed_files", "min_recall", "max_fpr",
    "max_calibration_age_days", "require_ci_pass", "forbid_test_deletions", "pinned_models", "pinned_harness_version", "protected_paths",
})
_ALLOWED_PEER_KEYS: frozenset[str] = frozenset({"lane", "vendor_id", "verdict", "p0", "p1", "p2", "p3", "model", "harness_version"})
_DEMOTION_CODES: frozenset[str] = frozenset({
    "missing_calibration_scorecard", "invalid_calibration_scorecard", "calibration_stale", "calibration_drift_detected",
    "calibration_recall_below_bar", "calibration_fpr_above_bar", "uncalibrated_model_or_harness", "demoted_escaped_defect",
})
_INVALIDATION_REASONS: frozenset[str] = frozenset({
    "missing_provenance", "model_changed", "harness_changed", "uncalibrated_model_rollout",
    "uncalibrated_harness_rollout", "model_provenance_missing", "harness_provenance_missing", "uncalibrated_new_vendor",
})
_INT_BOUNDS = (("max_diff_bytes", DEFAULT_MAX_DIFF_BYTES, MAX_ALLOWED_DIFF_BYTES), ("max_changed_files", DEFAULT_MAX_CHANGED_FILES, MAX_ALLOWED_CHANGED_FILES), ("max_calibration_age_days", DEFAULT_MAX_CALIBRATION_AGE_DAYS, MAX_CALIBRATION_AGE_DAYS_LIMIT))

def _is_seq(v: Any) -> bool: return isinstance(v, Sequence) and not isinstance(v, (str, bytes, bytearray, Mapping))
def _is_protected(path: str, patterns: Sequence[str]) -> bool:
    t = path[:-1] if path.endswith("/") else path
    segs = t.casefold().split("/")
    return any(policy_profiles._pattern_matches_path(p, t) or ("/" not in p and p.casefold() in segs) for p in patterns)
def _matches_prefix(path: str, prefix: str) -> bool: return path.startswith(prefix) if prefix.endswith("/") else path == prefix
def _opt(fn: Any, *args: Any, **kw: Any) -> Any:
    try: return fn(*args, **kw)  # noqa: E701
    except (ValueError, OverflowError): return None  # noqa: E701
def _clean_meta(val: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string")
    if allow_empty and val == "":
        return ""
    if not (cleaned := calibration_suite._opt_meta(val, name)):
        raise ValueError(f"{name} must be a non-empty clean string")
    return cleaned
def _parse_int(raw: Any, name: str, *, lo: int, hi: int, allow_str: bool = False) -> int:
    val = raw if type(raw) is int else (int(raw, 10) if allow_str and isinstance(raw, str) and _POS_INT_RE.fullmatch(raw) else None)
    if val is None or not (lo <= val <= hi):
        raise ValueError(f"{name} must be an integer in [{lo}, {hi}]")
    return val
def _parse_ratio(raw: Any, name: str, *, allow_zero: bool, allow_str: bool = False) -> float:
    val = (float(raw) if 0 <= raw <= 1 else None) if type(raw) is int else (raw if type(raw) is float and math.isfinite(raw) else (float(raw) if allow_str and isinstance(raw, str) and _UNIT_FLOAT_RE.fullmatch(raw) else None))
    if val is None or (val < 0.0 if allow_zero else val <= 0.0) or val > 1.0:
        raise ValueError(f"{name} must be a finite number in {'[0, 1]' if allow_zero else '(0, 1]'}")
    return val + 0.0
def _norm_vendor(raw: Any, name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{name} must be a non-empty vendor identifier")
    return cb._require_id(vendor_families.canonicalize_lane_alias(raw), name, vendor=True)
def _parse_extra_protected(extra: Iterable[str] = ()) -> tuple[str, ...]:
    if isinstance(extra, (str, bytes, bytearray, Mapping)) or not isinstance(extra, Iterable):
        raise ValueError("protected_paths must be an iterable of relative POSIX paths")
    items = tuple(extra)
    return cm_config.parse_protected_paths(items, field_name="protected_paths") if items else ()
def _effective_protected(extra: Iterable[str] = ()) -> tuple[str, ...]: return tuple(dict.fromkeys((*PERMANENTLY_HUMAN_MANDATORY_PATHS, *_parse_extra_protected(extra))))
def _validate_prefixes(raw: Any, protected: Sequence[str]) -> tuple[str, ...]:
    if isinstance(raw, (str, bytes, bytearray, Mapping)) or not isinstance(raw, (list, tuple)):
        raise ValueError("allowed_path_prefixes must be a list or tuple of relative POSIX path prefixes")
    out: list[str] = []
    for item in raw:
        pat = policy_profiles._validate_path_pattern(item)
        if (pat.startswith(".") and "/" not in pat) or _is_protected(pat, protected):
            raise ValueError(f"allowed_path_prefixes cannot opt in protected or dot-extension path {pat!r}")
        if pat not in out:
            out.append(pat)
    return tuple(out)
def _validate_models(raw: Any) -> Mapping[str, str]:
    if not isinstance(raw, Mapping):
        raise ValueError("pinned_models must be a mapping of vendor to model identifier")
    out: dict[str, str] = {}
    for k, v in raw.items():
        vid, mdl = _norm_vendor(k, "pinned_models key"), _clean_meta(v, "pinned_models value")
        if vid in out and out[vid] != mdl:
            raise ValueError(f"conflicting pinned_models entries for vendor {vid!r}")
        out[vid] = mdl
    return MappingProxyType(out)
def _parse_utc(raw: Any) -> datetime | None:
    dt = raw if isinstance(raw, datetime) else (_opt(datetime.fromisoformat, f"{t[:-1]}+00:00" if (t := raw.strip()).endswith(("Z", "z")) else t) if isinstance(raw, str) and raw.strip() else None)
    try: return None if (dt is None or dt.tzinfo is None or dt.utcoffset() is None) else dt.astimezone(timezone.utc)  # noqa: E701
    except (ValueError, OverflowError, TypeError): return None  # noqa: E701

@dataclass(frozen=True)
class AutoApprovePolicy:
    """Strict, fail-closed calibration-earned auto-approve policy (OFF by default)."""
    enabled: bool = False; allowed_path_prefixes: tuple[str, ...] = ()  # noqa: E702
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES; max_changed_files: int = DEFAULT_MAX_CHANGED_FILES  # noqa: E702
    min_recall: float = DEFAULT_MIN_RECALL; max_fpr: float = DEFAULT_MAX_FPR  # noqa: E702
    max_calibration_age_days: int = DEFAULT_MAX_CALIBRATION_AGE_DAYS
    require_ci_pass: bool = True; forbid_test_deletions: bool = True  # noqa: E702
    pinned_models: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({})); pinned_harness_version: str = ""; protected_paths: tuple[str, ...] = ()  # noqa: E702
    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or self.require_ci_pass is not True or self.forbid_test_deletions is not True:
            raise ValueError("enabled must be bool; require_ci_pass and forbid_test_deletions must be True")
        extra_prot = _parse_extra_protected(self.protected_paths)
        cb._set(
            self, protected_paths=extra_prot, allowed_path_prefixes=_validate_prefixes(self.allowed_path_prefixes, (*PERMANENTLY_HUMAN_MANDATORY_PATHS, *extra_prot)),
            **{k: _parse_int(getattr(self, k), k, lo=1, hi=hi) for k, _, hi in _INT_BOUNDS},
            min_recall=_parse_ratio(self.min_recall, "min_recall", allow_zero=False), max_fpr=_parse_ratio(self.max_fpr, "max_fpr", allow_zero=True),
            pinned_models=_validate_models(self.pinned_models), pinned_harness_version=_clean_meta(self.pinned_harness_version, "pinned_harness_version", allow_empty=True),
        )
    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "allowed_path_prefixes": list(self.allowed_path_prefixes), "max_diff_bytes": self.max_diff_bytes, "max_changed_files": self.max_changed_files, "min_recall": self.min_recall, "max_fpr": self.max_fpr, "max_calibration_age_days": self.max_calibration_age_days, "require_ci_pass": self.require_ci_pass, "forbid_test_deletions": self.forbid_test_deletions, "pinned_models": dict(self.pinned_models), "pinned_harness_version": self.pinned_harness_version, "protected_paths": list(self.protected_paths)}

def parse_auto_approve_policy(raw_mapping: Mapping[str, Any] | None, *, protected_paths: Iterable[str] = ()) -> AutoApprovePolicy:
    """Strictly parse an allowlisted auto-approve policy mapping, failing closed on any violation."""
    extra_prot = _parse_extra_protected(protected_paths)
    if raw_mapping is None:
        return AutoApprovePolicy(protected_paths=extra_prot)
    if not isinstance(raw_mapping, Mapping):
        raise ValueError("auto_approve policy must be a mapping")
    if unknown := sorted(str(k) for k in raw_mapping if k not in ALLOWED_POLICY_KEYS):
        raise ValueError(f"auto_approve contains unsupported keys: {', '.join(unknown)}")
    raw_prot = _parse_extra_protected(raw_mapping.get("protected_paths", ()))
    merged_prot = tuple(dict.fromkeys((*extra_prot, *raw_prot)))
    return AutoApprovePolicy(
        enabled=raw_mapping.get("enabled", False), allowed_path_prefixes=raw_mapping.get("allowed_path_prefixes", ()),
        **{k: _parse_int(raw_mapping.get(k, df), k, lo=1, hi=hi, allow_str=True) for k, df, hi in _INT_BOUNDS},
        min_recall=_parse_ratio(raw_mapping.get("min_recall", DEFAULT_MIN_RECALL), "min_recall", allow_zero=False, allow_str=True),
        max_fpr=_parse_ratio(raw_mapping.get("max_fpr", DEFAULT_MAX_FPR), "max_fpr", allow_zero=True, allow_str=True),
        require_ci_pass=raw_mapping.get("require_ci_pass", True), forbid_test_deletions=raw_mapping.get("forbid_test_deletions", True),
        pinned_models=raw_mapping.get("pinned_models", {}), pinned_harness_version=raw_mapping.get("pinned_harness_version", ""), protected_paths=merged_prot,
    )

@dataclass(frozen=True)
class PeerAuditVerdict:
    lane: str; verdict: str; p0: int = 0; p1: int = 0; p2: int = 0; p3: int = 0; model: str | None = None; harness_version: str | None = None  # noqa: E702

@dataclass(frozen=True)
class AutoApproveDecision:
    eligible: bool; demoted: bool; reasons: tuple[str, ...]; summary: str; demotion_reasons: tuple[str, ...] = (); block_reasons: tuple[str, ...] = ()  # noqa: E702
    def __post_init__(self) -> None:
        if type(self.eligible) is not bool or type(self.demoted) is not bool:
            raise ValueError("eligible and demoted must be booleans")
        if self.eligible and (self.demoted or self.reasons or self.demotion_reasons or self.block_reasons):
            raise ValueError("eligible decision cannot be demoted or carry reasons")
        if (not self.eligible and not self.reasons) or self.demoted != bool(self.demotion_reasons) or set(self.reasons) != set(self.demotion_reasons) | set(self.block_reasons) or not set(self.demotion_reasons).isdisjoint(self.block_reasons):
            raise ValueError("decision reasons, demotion_reasons, and block_reasons must be consistent")
    def to_dict(self) -> dict[str, Any]:
        return {"schema": DECISION_SCHEMA, "eligible": self.eligible, "demoted": self.demoted, "reasons": list(self.reasons), "demotion_reasons": list(self.demotion_reasons), "block_reasons": list(self.block_reasons), "summary": self.summary}

def _index_rows(raw_rows: Any) -> dict[str, Mapping[str, Any]] | None:
    if not _is_seq(raw_rows) or not raw_rows:
        return None
    out: dict[str, Mapping[str, Any]] = {}
    for row in raw_rows:
        vid = _opt(_norm_vendor, row.get("vendor_id"), "vendor_id") if isinstance(row, Mapping) else None
        if not vid or vid in out:
            return None
        out[vid] = row
    return out

def _eval_peers(peer_verdicts: Any, builder: str | None, contributors: Sequence[str] | None, min_peers: int, add: Any) -> tuple[tuple[str, ...], dict[str, str], dict[str, str]]:
    raw_auth = ([] if builder is None else [builder]) + (list(contributors) if _is_seq(contributors) else [])
    authors = [s for a in raw_auth if (s := (_opt(cb._check_str, a, "author") or "").strip()) and vendor_families.resolve_vendor(s) is not None]
    bad = builder is None or not _is_seq(contributors) or len(authors) != len(raw_auth) or not authors
    if not _is_seq(peer_verdicts):
        add("missing_independent_pass")
        return (), {}, {}
    seen, passing, families, v_models, v_harnesses, self_ok = set(), [], set(), {}, {}, False
    for item in peer_verdicts:
        if isinstance(item, PeerAuditVerdict):
            lane, alt, verdict, counts, mdl, harn = item.lane, None, item.verdict, (item.p0, item.p1, item.p2, item.p3), item.model, item.harness_version
        elif isinstance(item, Mapping) and not (set(item) - _ALLOWED_PEER_KEYS):
            lane, alt, verdict, counts, mdl, harn = item.get("lane", item.get("vendor_id")), (item.get("vendor_id") if "lane" in item else None), item.get("verdict"), tuple(item.get(k, 0) for k in ("p0", "p1", "p2", "p3")), item.get("model"), item.get("harness_version")
        else:
            bad = True; continue  # noqa: E702
        canon, alt_c = _opt(_norm_vendor, lane, "peer.lane"), (None if alt is None else _opt(_norm_vendor, alt, "peer.vendor_id"))
        fam = None if not canon else vendor_families.resolve_vendor_family(canon)
        if not canon or fam in (None, "human") or (alt is not None and alt_c != canon) or canon in seen or any(type(c) is not int or c < 0 for c in counts):
            bad = True; continue  # noqa: E702
        seen.add(canon)
        if any(vendor_families.same_vendor_family(canon, a) or vendor_families.same_vendor_family(lane, a) for a in authors):
            self_ok = True; continue  # noqa: E702
        if not isinstance(verdict, str) or verdict.strip().upper() != "PASS" or sum(counts[:3]) > 0:
            bad = True; continue  # noqa: E702
        passing.append(canon); families.add(fam)  # noqa: E702
        for store, val, nm in ((v_models, mdl, "peer.model"), (v_harnesses, harn, "peer.harness_version")):
            if val is not None:
                if (cleaned := _opt(_clean_meta, val, nm)) is None:
                    add("uncalibrated_model_or_harness")
                else:
                    store[canon] = cleaned
    if self_ok:
        add("self_approval_forbidden")
    if bad or len(passing) < min_peers or len(families) < min_peers:
        add("missing_independent_pass")
    return tuple(passing), v_models, v_harnesses

def _eval_scorecard(policy: AutoApprovePolicy, scorecard: Any, repo: str | None, calibrated_at: datetime | str | None, now: datetime | None, passing: tuple[str, ...], active_models: Mapping[str, str] | None, active_harness: str | None, v_models: Mapping[str, str], v_harnesses: Mapping[str, str], add: Any) -> None:
    if scorecard is None:
        return add("missing_calibration_scorecard")
    sc = scorecard.to_dict() if isinstance(scorecard, calibration_suite.CalibrationScorecard) else scorecard
    drift = sc.get("drift") if isinstance(sc, Mapping) else None
    v_map, d_map = (_index_rows(sc.get("vendors")) if isinstance(sc, Mapping) else None), (_index_rows(drift.get("vendors")) if isinstance(drift, Mapping) else None)
    sc_repo = _opt(cb.normalize_relative_path, sc.get("repo"), "scorecard.repo") if isinstance(sc, Mapping) else None
    exp_repo = calibration_suite.DEFAULT_REPO_LABEL if repo is None else _opt(cb.normalize_relative_path, repo, "repo")
    d_ok = (
        isinstance(drift, Mapping) and d_map is not None
        and type(drift.get("any_invalidated")) is bool and type(drift.get("any_drift_detected")) is bool
        and all(type(r.get("invalidated")) is bool and type(r.get("drift_detected")) is bool for r in d_map.values())
        and drift["any_invalidated"] == any(r["invalidated"] for r in d_map.values())
        and drift["any_drift_detected"] == any(r["drift_detected"] for r in d_map.values())
    )
    if not isinstance(sc, Mapping) or sc.get("schema") != calibration_suite.SCORECARD_SCHEMA or v_map is None or not d_ok or not sc_repo or not exp_repo or sc_repo.casefold() != exp_repo.casefold() or any(type(sc.get(k)) is not int or not (1 <= sc.get(k) <= cb.MAX_LINE) for k in ("cases_total", "defective_cases_total", "seeded_defects_total", "clean_control_cases_total")) or sc["defective_cases_total"] + sc["clean_control_cases_total"] != sc["cases_total"] or sc["seeded_defects_total"] < sc["defective_cases_total"]:
        return add("invalid_calibration_scorecard")
    cases_tot, def_cases_tot, def_tot, ctrl_tot = sc["cases_total"], sc["defective_cases_total"], sc["seeded_defects_total"], sc["clean_control_cases_total"]
    raw_ts = [*(sc[k] for k in ("calibrated_at", "generated_at") if k in sc), *((calibrated_at,) if calibrated_at is not None else ())]
    parsed_ts = [_parse_utc(v) for v in raw_ts]
    ts = parsed_ts[0] if (parsed_ts and all(t is not None for t in parsed_ts) and len(set(parsed_ts)) == 1) else None
    ref_now = datetime.now(timezone.utc) if now is None else _parse_utc(now)
    if ts is None or ref_now is None or (ref_now - ts) > timedelta(days=policy.max_calibration_age_days) or (ref_now - ts) < -_MAX_FUTURE_SKEW:
        add("calibration_stale")
    bv_map: dict[str, Mapping[str, int]] | None = None
    if (ex := sc.get("execution")) is not None:
        ce = _opt(calibration_suite._sanitize_execution, ex)
        if ce is None or ce["errored"] != 0 or ce["incomplete"] != 0 or ce["succeeded"] < cases_tot or ce["cases_attempted"] != cases_tot or not ce["by_vendor"]:
            add("calibration_drift_detected")
        else:
            bv_map = {}
            for raw_k, row in ce["by_vendor"].items():
                if not (vid := _opt(_norm_vendor, raw_k, "execution.by_vendor")) or vid in bv_map:
                    bv_map = None; add("calibration_drift_detected"); break  # noqa: E702
                bv_map[vid] = row
    act_models = _opt(_validate_models, active_models) if active_models is not None else {}
    act_h = None if active_harness is None else _opt(_clean_meta, active_harness, "active_harness_version")
    if (active_models is not None and act_models is None) or (active_harness is not None and act_h is None):
        add("uncalibrated_model_or_harness")
    act_models = dict(act_models or {})
    if not passing:
        for cond, code in ((drift.get("any_invalidated") is True, "uncalibrated_model_or_harness"), (drift.get("any_drift_detected") is True, "calibration_drift_detected")):
            if cond: add(code)  # noqa: E701
        return
    for lane in passing:
        v_row, d_row = v_map.get(lane), d_map.get(lane)
        if v_row is None or d_row is None:
            add("uncalibrated_model_or_harness"); continue  # noqa: E702
        if bv_map is not None and ((bv := bv_map.get(lane)) is None or bv["attempted"] != cases_tot or bv["succeeded"] != cases_tot or bv["errored"] != 0 or bv["incomplete"] != 0):
            add("calibration_drift_detected")
        d_reasons, d_status = (d_row.get("reasons") if _is_seq(d_row.get("reasons")) else None), d_row.get("status")
        sc_m, sc_h = _opt(_clean_meta, d_row.get("model"), "scorecard.model"), _opt(_clean_meta, d_row.get("harness_version"), "scorecard.harness_version")
        am, vm, vh = act_models.get(lane), v_models.get(lane), v_harnesses.get(lane)
        rm, rh = (am if am is not None else vm), (act_h if act_h is not None else vh)
        tp, fn, fp, bfp = (v_row.get(k) for k in ("true_positives", "false_negatives", "false_positives", "blocking_false_positives"))
        rec, fpr = _opt(_parse_ratio, v_row.get("recall"), "recall", allow_zero=True), _opt(_parse_ratio, v_row.get("clean_control_fpr"), "clean_control_fpr", allow_zero=True)
        counts_ok = all(type(x) is int and 0 <= x <= cb.MAX_LINE for x in (tp, fn, fp, bfp)) and tp + fn == def_tot and bfp <= fp and ("precision" not in v_row or (type(v_row["precision"]) is not bool and v_row["precision"] == cb._ratio(tp, tp + fp)))
        has_ccfp = "clean_control_false_positives" in v_row
        raw_ccfp = v_row.get("clean_control_false_positives") if has_ccfp else None
        ccfp_ok = (not has_ccfp) or (type(raw_ccfp) is int and 0 <= raw_ccfp <= ctrl_tot)
        ctrl_fp = raw_ccfp if (has_ccfp and ccfp_ok) else (round(fpr * ctrl_tot) if fpr is not None else -1)
        eff_ctrl_fp = ctrl_fp if has_ccfp else max(ctrl_fp, min(ctrl_tot, bfp) if counts_ok else ctrl_tot)
        d_max_fpr = None if "max_clean_control_fpr" not in drift else _opt(_parse_ratio, drift.get("max_clean_control_fpr"), "drift.max_clean_control_fpr", allow_zero=True)
        ratios_ok = counts_ok and ccfp_ok and rec is not None and fpr is not None and rec == cb._ratio(tp, def_tot) and 0 <= ctrl_fp <= ctrl_tot and fpr == cb._ratio(ctrl_fp, ctrl_tot) and ("max_clean_control_fpr" not in drift or (d_max_fpr is not None and (fpr <= d_max_fpr or d_row["drift_detected"])))
        for cond, code in (
            (any(type(v_row.get(k)) is not int for k in ("cases_evaluated", "defective_cases", "total_seeded_defects", "clean_control_cases")) or v_row["cases_evaluated"] != cases_tot or v_row["defective_cases"] != def_cases_tot or v_row["total_seeded_defects"] != def_tot or v_row["clean_control_cases"] != ctrl_tot, "calibration_drift_detected"),
            (not ratios_ok, "invalid_calibration_scorecard"),
            (d_row.get("invalidated") is True or d_status == "invalidated" or (d_reasons is not None and any(isinstance(r, str) and r in _INVALIDATION_REASONS for r in d_reasons)), "uncalibrated_model_or_harness"),
            (d_row.get("drift_detected") is not False or (d_status != "invalidated" and (d_status != "calibrated" or d_row.get("invalidated") is not False or d_reasons is None or bool(d_reasons))), "calibration_drift_detected"),
            (rec is None or rec < policy.min_recall or (counts_ok and (tp / def_tot) < policy.min_recall), "calibration_recall_below_bar"),
            (fpr is None or fpr > policy.max_fpr or (ratios_ok and (eff_ctrl_fp / ctrl_tot) > policy.max_fpr), "calibration_fpr_above_bar"),
            (not sc_m or not sc_h or (am is not None and vm is not None and am != vm) or (act_h is not None and vh is not None and act_h != vh) or rm != sc_m or rh != sc_h or (policy.pinned_models and policy.pinned_models.get(lane) != rm) or (policy.pinned_harness_version and policy.pinned_harness_version != rh), "uncalibrated_model_or_harness"),
        ):
            if cond: add(code)  # noqa: E701

def evaluate_auto_approve_eligibility(
    policy: AutoApprovePolicy, *, changed_paths: Sequence[str] | None, diff_bytes: int | None, ci_passed: bool,
    peer_verdicts: Sequence[PeerAuditVerdict | Mapping[str, Any]], scorecard: calibration_suite.CalibrationScorecard | Mapping[str, Any] | None,
    repo: str | None = None, builder: str | None = None, contributors: Sequence[str] = (), test_deletions_detected: bool = False,
    deleted_paths: Sequence[str] = (), calibrated_at: datetime | str | None = None, now: datetime | None = None,
    active_models: Mapping[str, str] | None = None, active_harness_version: str | None = None, escaped_defects_since_calibration: int = 0,
    repo_protected_paths: Iterable[str] = (), min_independent_peers: int = 1,
) -> AutoApproveDecision:
    """Evaluate calibration-earned auto-approve eligibility; always fails closed to human-mandatory."""
    if not isinstance(policy, AutoApprovePolicy):
        raise TypeError("policy must be an AutoApprovePolicy")
    if type(min_independent_peers) is not int or min_independent_peers < 1:
        raise ValueError("min_independent_peers must be a positive integer")
    if not policy.enabled:
        return AutoApproveDecision(False, False, ("disabled_by_default",), "Auto-approve is disabled by default; human review required.", block_reasons=("disabled_by_default",))
    reasons, all_valid, protected = [], set(), _effective_protected((*policy.protected_paths, *_parse_extra_protected(repo_protected_paths)))
    def add(code: str) -> None:
        if code not in reasons:
            reasons.append(code)
    def check_paths(items: Sequence[Any]) -> None:
        for raw in items:
            if (np := policy_profiles._normalize_changed_path(raw)) is None:
                add("protected_path_human_mandatory"); continue  # noqa: E702
            all_valid.add(np)
            for cond, code in ((_is_protected(np, protected), "protected_path_human_mandatory"), (not policy.allowed_path_prefixes or not any(_matches_prefix(np, pref) for pref in policy.allowed_path_prefixes), "path_not_opted_in")):
                if cond: add(code)  # noqa: E701
    if any(_is_protected(p, protected) for p in policy.allowed_path_prefixes):
        add("protected_path_human_mandatory")
    check_paths(changed_paths) if (_is_seq(changed_paths) and changed_paths) else add("path_not_opted_in")
    if test_deletions_detected is not False or not _is_seq(deleted_paths) or bool(deleted_paths):
        add("test_deletions_detected")
    if _is_seq(deleted_paths):
        check_paths(deleted_paths)
    for cond, code in (
        (max(len(changed_paths) if _is_seq(changed_paths) else 0, len(all_valid)) > policy.max_changed_files, "too_many_files"),
        (type(diff_bytes) is not int or diff_bytes < 0 or diff_bytes > policy.max_diff_bytes, "diff_too_large"),
        (ci_passed is not True, "ci_not_passing"),
        (type(escaped_defects_since_calibration) is not int or escaped_defects_since_calibration != 0, "demoted_escaped_defect"),
    ):
        if cond: add(code)  # noqa: E701
    passing, v_models, v_harnesses = _eval_peers(peer_verdicts, builder, contributors, min_independent_peers, add)
    _eval_scorecard(policy, scorecard, repo, calibrated_at, now, passing, active_models, active_harness_version, v_models, v_harnesses, add)
    if not reasons:
        return AutoApproveDecision(True, False, (), f"Auto-approve eligible: {len(passing)} calibrated independent peer(s) passed.")
    rt = tuple(reasons)
    dem, blk = tuple(r for r in rt if r in _DEMOTION_CODES), tuple(r for r in rt if r not in _DEMOTION_CODES)
    return AutoApproveDecision(False, bool(dem), rt, f"{'Demoted to human-mandatory review' if dem else 'Auto-approve blocked (human review required)'}: {', '.join(rt)}", demotion_reasons=dem, block_reasons=blk)
