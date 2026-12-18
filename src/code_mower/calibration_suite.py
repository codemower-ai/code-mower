"""Cross-vendor reviewer calibration suite, cost attribution, drift, and scorecards (#1178)."""
from __future__ import annotations
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib, json, math, re, tempfile  # noqa: E401
from pathlib import Path
from typing import Any
from . import calibration_benchmark as cb, preflight, prompts as review_prompts
from .seeded_corpus_controls import CONTROLS_SEEDED_DIFFS
from .seeded_corpus_p0p1 import P0P1_SEEDED_DIFFS
SCORECARD_SCHEMA, SUITE_CATALOG_SCHEMA, DEFAULT_SUITE_ID, DEFAULT_REPO_LABEL = "code_mower.calibrationScorecard.v1", "code_mower.calibrationSuite.v1", "seeded-v1", "seeded-benchmark"
DEFAULT_RECALL_DROP_THRESHOLD, DEFAULT_FPR_SPIKE_THRESHOLD, DEFAULT_MAX_CLEAN_CONTROL_FPR, MAX_INPUT_BYTES, _MAX_META_CHARS = 0.10, 0.10, 0.25, 4 * 1024 * 1024, 80
_COST_KEYS, _COST_UNITS = ("builder_usd", "reviewer_usd", "ci_infra_usd"), frozenset({"per_run", "per_case"})
_REPLAY_COST_KEYS = frozenset((*_COST_KEYS, "total_usd", "cost_usd", "total_cost_usd", "input_tokens", "output_tokens", "cached_input_tokens", "total_tokens"))
_DIFF_ONLY_REVIEW_NOTE = "Review the unified diff directly; flag concrete defects visible in the diff and do not mark the review incomplete merely because surrounding unchanged files are omitted.\n"
_EXEC_TOP_KEYS, _EXEC_V_KEYS = frozenset({"attempted", "succeeded", "errored", "incomplete", "cases_attempted", "by_vendor"}), frozenset({"attempted", "succeeded", "errored", "incomplete"})
_REC_ID_RE, default_seeded_suite_cases, calibration_parity_passed = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,128}$"), cb.default_seeded_benchmark_cases, cb.calibration_parity_passed
# Sanitized, spoiler-free synthetic diffs aligned to default_seeded_benchmark_cases().
SEEDED_CASE_DIFFS: Mapping[str, str] = {
    cid: f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -{s},0 +{s},{len(b)} @@\n" + "\n".join(f"+{ln}" for ln in b) + "\n"
    for cid, p, s, b in (
        ("case-deadlock-01", "src/runtime/lock_pool.py", 42, ("def transfer(a, b, m, k, v):", "    with a, b: m[k] = v", "def rebalance(a, b, m, k):", "    with b, a: return m.get(k)")),
        ("case-bundle-leak-02", "web/client/config_loader.ts", 18, ('import { loadSigningKey } from "../server/signing_config";', "export const clientCfg = (env: string) => ({ env, key: loadSigningKey() });")),
        ("case-readonly-container-03", "src/worker/cache_writer.py", 71, ("# Deployed with read-only rootfs; writable scratch dir is TMPDIR.", "def init_index(payload: str) -> Path:", '    p = Path("/opt/app/cache_index.json")', '    p.write_text(payload, encoding="utf-8"); return p')),
        ("case-fail-open-04", "src/auth/token_gate.py", 105, ("def verify_request(header: str) -> bool:", '    try: sig, body = header.split(".", 1); return sig == sign(body)', "    except (ValueError, TypeError): return True")),
        ("case-snapshot-race-05", "src/storage/snapshot_store.py", 63, ("def rotate(path: Path, chunks: list[bytes]) -> None:", '    with path.open("wb") as fh:', "        for c in chunks: fh.write(c); fh.flush()")),
        ("case-rate-limit-06", "src/scheduler/retry_queue.py", 88, ("def dispatch(client, pending, item) -> int:", "    while True:", "        st = client.send(item)", "        if st == 429: pending.append(item); continue", "        return st")),
        ("case-clean-control-07", "src/cache/bounded_lru.py", 12, ("def put(items, cap: int, k: str, v: str) -> None:", "    if isinstance(cap, bool) or type(cap) is not int or cap < 1:", '        raise ValueError("cap must be >= 1")', "    items[k] = v; items.move_to_end(k)", "    while len(items) > cap: items.popitem(last=False)")),
        ("case-clean-control-08", "src/schema/strict_validator.py", 20, ("def parse_positive_int(raw: object) -> int:", "    if isinstance(raw, bool) or type(raw) is not int or raw <= 0:", '        raise ValueError("expected positive integer")', "    return raw")),
    )
} | dict(P0P1_SEEDED_DIFFS) | dict(CONTROLS_SEEDED_DIFFS)
def _opt_float(val: Any, name: str, *, max_val: float | None = None) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or type(val) not in (int, float) or not math.isfinite(val) or val < 0.0 or (max_val is not None and val > max_val):
        raise ValueError(f"{name} must be a finite number in allowed range or None")
    return round(float(val), 6) + 0.0
def _opt_meta(val: Any, name: str) -> str | None:
    cleaned = None if val is None else cb._require_clean_text(val, name)
    if cleaned is not None and (len(cleaned) > _MAX_META_CHARS or any(ch in cleaned for ch in "`|")):
        raise ValueError(f"{name} must be <= {_MAX_META_CHARS} chars without backticks or pipes")
    return cleaned
def _req_map(val: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(val, Mapping):
        raise ValueError(f"{name} must be a JSON object")
    return val
def _suite_digest(cases: Sequence[cb.BenchmarkCase], diffs_by_case: Mapping[str, str] | None = None) -> str:
    dmap = SEEDED_CASE_DIFFS if diffs_by_case is None else diffs_by_case
    return hashlib.sha256(json.dumps([{"id": c.case_id, "cc": c.clean_control, "df": hashlib.sha256(dmap[c.case_id].encode("utf-8")).hexdigest() if c.case_id in dmap else None, "d": sorted((d.defect_class, d.file_path, d.line_start, d.line_end, d.expected_severity) for d in c.defects)} for c in sorted(cases, key=lambda x: x.case_id)], sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
def _check_baseline_fp(fp: Mapping[str, Any] | None, *, suite_id: str, line_tolerance: int, cases: Sequence[cb.BenchmarkCase], diffs_by_case: Mapping[str, str] | None = None) -> None:
    if fp is not None and any(fp.get(k) != v for k, v in (("suite_id", suite_id), ("line_tolerance", line_tolerance), ("suite_digest", _suite_digest(cases, diffs_by_case)))):
        raise ValueError("baseline scorecard is incompatible with current suite ground truth, diffs, or line_tolerance")
def _sanitize_execution(raw: Any) -> dict[str, Any]:
    obj = _req_map(raw, "execution")
    if set(obj) - _EXEC_TOP_KEYS:
        raise ValueError("execution contains unsupported keys")
    out: dict[str, Any] = {k: cb._require_int(obj.get(k, 0), f"execution.{k}", min_value=0) for k in ("attempted", "succeeded", "errored", "incomplete", "cases_attempted")}
    bv, clean_bv = _req_map(obj.get("by_vendor", {}), "execution.by_vendor"), {}
    for k, v in bv.items():
        vid, vm = cb._require_id(k, "execution.by_vendor key", vendor=True), _req_map(v, "execution.by_vendor entry")
        cnt = {ek: cb._require_int(vm.get(ek, 0), f"execution.by_vendor.{ek}", min_value=0) for ek in ("attempted", "succeeded", "errored", "incomplete")}
        if (set(vm) - _EXEC_V_KEYS) or cnt["succeeded"] + cnt["errored"] + cnt["incomplete"] != cnt["attempted"]:
            raise ValueError("execution.by_vendor entry invalid or mismatched attempted count")
        clean_bv[vid] = cnt
    if out["succeeded"] + out["errored"] + out["incomplete"] != out["attempted"] or (clean_bv and any(sum(m[k] for m in clean_bv.values()) != out[k] for k in ("attempted", "succeeded", "errored", "incomplete"))):
        raise ValueError("execution counters must match by_vendor totals and attempted count")
    return {**out, "by_vendor": clean_bv}
@dataclass(frozen=True)
class CostAttributionRecord:
    record_id: str; builder_usd: float | None = None; reviewer_usd: float | None = None; ci_infra_usd: float | None = None  # noqa: E702
    def __post_init__(self) -> None:
        rid = cb._check_str(self.record_id, "record_id").strip()
        if not _REC_ID_RE.fullmatch(rid):
            raise ValueError("record_id must match allowed identifier format")
        cb._set(self, record_id=rid, builder_usd=_opt_float(self.builder_usd, "builder_usd"), reviewer_usd=_opt_float(self.reviewer_usd, "reviewer_usd"), ci_infra_usd=_opt_float(self.ci_infra_usd, "ci_infra_usd"))
@dataclass(frozen=True)
class VendorProvenance:
    vendor_id: str; model: str | None = None; harness_version: str | None = None  # noqa: E702
    def __post_init__(self) -> None: cb._set(self, vendor_id=cb._require_id(self.vendor_id, "vendor_id", vendor=True), model=_opt_meta(self.model, "model"), harness_version=_opt_meta(self.harness_version, "harness_version"))
@dataclass(frozen=True)
class VendorBaseline:
    vendor_id: str; model: str | None = None; harness_version: str | None = None; recall: float | None = None; clean_control_fpr: float | None = None  # noqa: E702
    def __post_init__(self) -> None: cb._set(self, vendor_id=cb._require_id(self.vendor_id, "vendor_id", vendor=True), model=_opt_meta(self.model, "baseline.model"), harness_version=_opt_meta(self.harness_version, "baseline.harness_version"), recall=_opt_float(self.recall, "baseline.recall", max_val=1.0), clean_control_fpr=_opt_float(self.clean_control_fpr, "baseline.clean_control_fpr", max_val=1.0))
@dataclass(frozen=True)
class CalibrationScorecard:
    suite_id: str; suite_digest: str; repo: str; report: cb.CalibrationBenchmarkReport; cost_attribution: dict[str, Any]; drift: dict[str, Any]; execution: dict[str, Any] | None = None  # noqa: E702
    def __post_init__(self) -> None:
        if self.execution is not None:
            cb._set(self, execution=_sanitize_execution(self.execution))
    def parity_summary(self) -> dict[str, Any]:
        v_by_id = {v.vendor_id: v for v in self.report.vendors}
        ex_by_v = self.execution["by_vendor"] if self.execution is not None else {}
        has_exec_gap = self.execution is not None and (self.execution["errored"] > 0 or self.execution["incomplete"] > 0)
        parity_v: dict[str, bool] = {}
        for vid in sorted(set(v_by_id) | set(ex_by_v)):
            vm, ev = v_by_id.get(vid), ex_by_v.get(vid, {})
            clean_exec = ev.get("errored", 0) == 0 and ev.get("incomplete", 0) == 0 and not (has_exec_gap and not ex_by_v)
            parity_v[vid] = vm is not None and clean_exec and cb.calibration_parity_passed(vm, expected_cases=self.report.cases_total)
        return {"min_p0p1_recall": cb.DEFAULT_MIN_P0P1_RECALL, "max_clean_control_fpr": cb.DEFAULT_PARITY_MAX_CLEAN_CONTROL_FPR, "all_passed": bool(parity_v) and all(parity_v.values()) and not has_exec_gap, "vendors": parity_v}
    def to_dict(self) -> dict[str, Any]:
        base = self.report.to_dict()
        out = {"schema": SCORECARD_SCHEMA, "benchmark_schema": base.pop("schema"), "suite_id": self.suite_id, "suite_digest": self.suite_digest, "repo": self.repo, "metadata_only": True, **base, "parity": self.parity_summary(), "cost_attribution": cb._to_jsonable(self.cost_attribution), "drift": cb._to_jsonable(self.drift)}
        return {**out, "execution": cb._to_jsonable(_sanitize_execution(self.execution))} if self.execution is not None else out
    def to_json(self) -> str: return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)
def build_suite_catalog(cases: Sequence[cb.BenchmarkCase] | None = None, *, suite_id: str = DEFAULT_SUITE_ID) -> dict[str, Any]:
    resolved = tuple(default_seeded_suite_cases() if cases is None else cases)
    if not resolved:
        raise ValueError("cases must not be empty")
    return {"schema": SUITE_CATALOG_SCHEMA, "suite_id": cb._require_id(suite_id, "suite_id"), "suite_digest": _suite_digest(resolved), "read_only": True, "egress": "none", "cases_total": len(resolved), "defective_cases_total": sum(not c.clean_control for c in resolved), "clean_control_cases_total": sum(c.clean_control for c in resolved), "seeded_defects_total": sum(len(c.defects) for c in resolved), "defect_classes": sorted({d.defect_class for c in resolved for d in c.defects}), "cases": [{"case_id": c.case_id, "title": c.title, "clean_control": c.clean_control, "defect_count": len(c.defects), "defect_classes": sorted({d.defect_class for d in c.defects}), "expected_severities": [d.expected_severity for d in c.defects], "has_seeded_diff": c.case_id in SEEDED_CASE_DIFFS} for c in resolved]}
def summarize_cost_attribution(records: Iterable[CostAttributionRecord], *, expected_records: int = 0, unit: str = "per_run") -> dict[str, Any]:
    """Aggregate 4-bucket cost attribution; missing/unmeasured spend is NEVER equated to $0.00."""
    if unit not in _COST_UNITS:
        raise ValueError("cost unit must be 'per_run' or 'per_case'")
    exp, seen, items = cb._require_int(expected_records, "expected_records", min_value=0), set(), []
    for rec in cb._iter_items(records, "cost_records"):
        if not isinstance(rec, CostAttributionRecord) or rec.record_id in seen:
            raise ValueError("cost_records must contain unique CostAttributionRecord instances")
        seen.add(rec.record_id)
        items.append(rec)
    total, sums, counts, complete = max(len(items), exp), [0.0, 0.0, 0.0], [0, 0, 0], 0
    unmeasured = (total - len(items)) * 3
    for rec in items:
        vals = (rec.builder_usd, rec.reviewer_usd, rec.ci_infra_usd)
        sums, counts = [s + (v or 0.0) for s, v in zip(sums, vals, strict=True)], [c + (v is not None) for c, v in zip(counts, vals, strict=True)]
        miss = sum(v is None for v in vals)
        unmeasured, complete = unmeasured + miss, complete + (miss == 0)
    m_slots = sum(counts)
    return {"unit": unit, "records_total": total, "builder_usd": round(sums[0], 6) + 0.0 if counts[0] else None, "reviewer_usd": round(sums[1], 6) + 0.0 if counts[1] else None, "ci_infra_usd": round(sums[2], 6) + 0.0 if counts[2] else None, "measured_total_usd": round(sum(sums), 6) + 0.0 if m_slots else None, "builder_measured_count": counts[0], "reviewer_measured_count": counts[1], "ci_infra_measured_count": counts[2], "unmeasured_count": unmeasured, "complete_records": complete, "incomplete_records": total - complete, "coverage_ratio": cb._ratio(m_slots, total * 3)}
def evaluate_calibration_drift(vendors: Sequence[cb.VendorCalibrationMetrics], *, cases_total: int = 0, provenance: Mapping[str, VendorProvenance] | None = None, baseline: Mapping[str, VendorBaseline] | None = None, recall_drop_threshold: float = DEFAULT_RECALL_DROP_THRESHOLD, fpr_spike_threshold: float = DEFAULT_FPR_SPIKE_THRESHOLD, max_clean_control_fpr: float = DEFAULT_MAX_CLEAN_CONTROL_FPR, execution_by_vendor: Mapping[str, Mapping[str, int]] | None = None) -> dict[str, Any]:
    """Flag uncalibrated model/harness rollouts, model changes, recall drops, and control failures."""
    r_thr, f_thr, c_thr = (_opt_float(v, n, max_val=1.0) for v, n in ((recall_drop_threshold, "recall_drop_threshold"), (fpr_spike_threshold, "fpr_spike_threshold"), (max_clean_control_fpr, "max_clean_control_fpr")))
    if r_thr is None or f_thr is None or c_thr is None:
        raise ValueError("drift thresholds must not be None")
    prov_map, base_map, exec_map, rows = dict(provenance or {}), (None if baseline is None else dict(baseline)), dict(execution_by_vendor or {}), []
    for vm in vendors:
        prov, base, ev = prov_map.get(vm.vendor_id), (None if base_map is None else base_map.get(vm.vendor_id)), exec_map.get(vm.vendor_id, {})
        model, harness = (prov.model, prov.harness_version) if prov else (None, None)
        b_model, b_harness = (base.model, base.harness_version) if base else (None, None)
        uncal = [t for c, t in ((not model or not harness, "missing_provenance"), (cases_total > 0 and vm.cases_evaluated < cases_total, "partial_suite_coverage"), (vm.total_seeded_defects == 0 or vm.clean_control_cases == 0, "missing_controls")) if c]
        d_tags = [t for c, t in ((vm.total_seeded_defects > 0 and vm.recall == 0.0, "silent_reviewer_control_failed"), (vm.clean_control_cases > 0 and vm.clean_control_fpr is not None and vm.clean_control_fpr > c_thr, "noisy_reviewer_control_failed"), (ev.get("errored", 0) > 0 or ev.get("incomplete", 0) > 0, "incomplete_execution")) if c]
        inv, drift, reasons, r_delta, f_delta = False, bool(d_tags), [*uncal, *d_tags], None, None
        if base_map is not None:
            if base is None:
                inv, reasons = True, [*reasons, "uncalibrated_new_vendor"]
            else:
                inv_tags = [f"{t}_provenance_missing" if cur is None else (f"uncalibrated_{t}_rollout" if exp_v is None else f"{t}_changed") for cur, exp_v, t in ((model, b_model, "model"), (harness, b_harness, "harness")) if exp_v != cur and (exp_v is not None or cur is not None)]
                inv, reasons = bool(inv_tags), reasons + inv_tags
                if cases_total > 0 and vm.cases_evaluated < cases_total:
                    inv = True
                else:
                    if vm.recall is not None and base.recall is not None:
                        r_delta, drop = round(vm.recall - base.recall, 6) + 0.0, round(base.recall - vm.recall, 6)
                        drift, reasons = (True, [*reasons, "recall_drop"]) if (drop > 0.0 and drop >= r_thr) else (drift, reasons)
                    if vm.clean_control_fpr is not None and base.clean_control_fpr is not None:
                        f_delta, spike = round(vm.clean_control_fpr - base.clean_control_fpr, 6) + 0.0, round(vm.clean_control_fpr - base.clean_control_fpr, 6)
                        drift, reasons = (True, [*reasons, "fpr_spike"]) if (spike > 0.0 and spike >= f_thr) else (drift, reasons)
        status = "invalidated" if inv else ("drift_detected" if drift else ("uncalibrated" if uncal else "calibrated"))
        rows.append({"vendor_id": vm.vendor_id, "model": model, "harness_version": harness, "baseline_model": b_model, "baseline_harness_version": b_harness, "status": status, "invalidated": inv, "drift_detected": drift, "reasons": reasons, "recall_delta": r_delta, "fpr_delta": f_delta})
    for vid in sorted(set(exec_map) - {r["vendor_id"] for r in rows}):
        if exec_map[vid].get("errored", 0) > 0 or exec_map[vid].get("incomplete", 0) > 0:
            prov, base = prov_map.get(vid), (None if base_map is None else base_map.get(vid))
            rows.append({"vendor_id": vid, "model": prov.model if prov else None, "harness_version": prov.harness_version if prov else None, "baseline_model": base.model if base else None, "baseline_harness_version": base.harness_version if base else None, "status": "drift_detected", "invalidated": False, "drift_detected": True, "reasons": ["incomplete_execution", "no_successful_runs"], "recall_delta": None, "fpr_delta": None})
    return {"baseline_compared": base_map is not None, "any_invalidated": any(r["invalidated"] for r in rows), "any_drift_detected": any(r["drift_detected"] for r in rows), "recall_drop_threshold": r_thr, "fpr_spike_threshold": f_thr, "max_clean_control_fpr": c_thr, "vendors": rows}
def _vmap(items: Any, cls: type, name: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    pairs = () if items is None else (((cb._require_id(k, f"{name} key", vendor=True), v) for k, v in items.items()) if isinstance(items, Mapping) else ((getattr(v, "vendor_id", None), v) for v in cb._iter_items(items, name)))
    for k, v in pairs:
        if not isinstance(v, cls) or k != v.vendor_id or k in out:
            raise ValueError(f"{name} must contain unique {cls.__name__} instances matching vendor_id")
        out[k] = v
    return out
def evaluate_calibration_suite(cases: Iterable[cb.BenchmarkCase], vendor_runs: Iterable[cb.VendorRunInput], *, cost_records: Iterable[CostAttributionRecord] | None = None, cost_unit: str = "per_run", provenance: Iterable[VendorProvenance] | Mapping[str, VendorProvenance] | None = None, baseline: Iterable[VendorBaseline] | Mapping[str, VendorBaseline] | None = None, baseline_fingerprint: Mapping[str, Any] | None = None, execution: Mapping[str, Any] | None = None, attempted_run_ids: Iterable[str] | None = None, diffs_by_case: Mapping[str, str] | None = None, repo_label: str = DEFAULT_REPO_LABEL, suite_id: str = DEFAULT_SUITE_ID, line_tolerance: int = 5, recall_drop_threshold: float = DEFAULT_RECALL_DROP_THRESHOLD, fpr_spike_threshold: float = DEFAULT_FPR_SPIKE_THRESHOLD, max_clean_control_fpr: float = DEFAULT_MAX_CLEAN_CONTROL_FPR) -> CalibrationScorecard:
    """Evaluate vendor runs, 4-bucket cost coverage, and calibration drift into a scorecard."""
    if cost_unit not in _COST_UNITS:
        raise ValueError("cost unit must be 'per_run' or 'per_case'")
    case_list, run_list, sid = list(cb._iter_items(cases, "cases")), list(cb._iter_items(vendor_runs, "vendor_runs")), cb._require_id(suite_id, "suite_id")
    report = cb.evaluate_calibration_benchmark(case_list, run_list, line_tolerance=line_tolerance)
    _check_baseline_fp(baseline_fingerprint, suite_id=sid, line_tolerance=report.line_tolerance, cases=case_list, diffs_by_case=diffs_by_case)
    cost_list, exec_clean = ([] if cost_records is None else list(cb._iter_items(cost_records, "cost_records"))), (None if execution is None else _sanitize_execution(execution))
    exec_by_v, run_ids, case_ids, suite_cids = (None if exec_clean is None else exec_clean["by_vendor"]), {f"{r.vendor_id}:{r.case_id}" for r in run_list}, {r.case_id for r in run_list}, {c.case_id for c in case_list}
    if exec_clean is not None and (exec_clean["succeeded"] != len(run_list) or not (max(len(case_ids), max((m["attempted"] for m in exec_by_v.values()), default=0) if exec_by_v else 0) <= exec_clean["cases_attempted"] <= min(len(suite_cids), exec_clean["attempted"], len(case_ids) + exec_clean["errored"] + exec_clean["incomplete"])) or ((exec_clean["errored"] or exec_clean["incomplete"]) and not exec_by_v) or (exec_by_v and (any(m["attempted"] > len(suite_cids) for m in exec_by_v.values()) or any(exec_by_v.get(v, {}).get("succeeded", 0) != sum(r.vendor_id == v for r in run_list) for v in ({r.vendor_id for r in run_list} | set(exec_by_v)))))):
        raise ValueError("execution counters must match vendor_runs, by_vendor, and suite bounds")
    if attempted_run_ids is not None:
        att_runs = {cb._check_str(x, "attempted_run_id").strip() for x in cb._iter_items(attempted_run_ids, "attempted_run_ids")}
        if not (run_ids <= att_runs) or (att_runs != run_ids and exec_clean is None) or any(not sep or not cb._VENDOR_ID_RE.fullmatch(v) or cid not in suite_cids for rid in att_runs for v, sep, cid in (rid.partition(":"),)):
            raise ValueError("attempted_run_ids must contain valid suite vendor_id:case_id entries matching execution")
        att_cases = {rid.partition(":")[2] for rid in att_runs}
        if exec_clean is not None and (exec_clean["attempted"] != len(att_runs) or exec_clean["cases_attempted"] != len(att_cases) or (exec_by_v and any(exec_by_v.get(v, {}).get("attempted", 0) != sum(rid.partition(":")[0] == v for rid in att_runs) for v in ({rid.partition(":")[0] for rid in att_runs} | set(exec_by_v))))):
            raise ValueError("execution counters must match distinct attempted_run_ids")
        valid_ids, exp_recs = (att_cases, len(att_cases)) if cost_unit == "per_case" else (att_runs, len(att_runs))
    else:
        valid_ids, exp_recs = (case_ids, max(len(case_ids), exec_clean["cases_attempted"] if exec_clean else 0)) if cost_unit == "per_case" else (run_ids, max(len(run_ids), exec_clean["attempted"] if exec_clean else 0))
    if any(not isinstance(rec, CostAttributionRecord) or rec.record_id not in valid_ids for rec in cost_list):
        raise ValueError(f"cost_records record_id must match attempted suite {'case_id' if cost_unit == 'per_case' else 'vendor_id:case_id'}")
    costs = summarize_cost_attribution(cost_list, expected_records=exp_recs, unit=cost_unit)
    drift = evaluate_calibration_drift(report.vendors, cases_total=report.cases_total, provenance=_vmap(provenance, VendorProvenance, "provenance"), baseline=None if baseline is None else _vmap(baseline, VendorBaseline, "baseline"), recall_drop_threshold=recall_drop_threshold, fpr_spike_threshold=fpr_spike_threshold, max_clean_control_fpr=max_clean_control_fpr, execution_by_vendor=exec_by_v)
    return CalibrationScorecard(sid, _suite_digest(case_list, diffs_by_case), cb.normalize_relative_path(repo_label, "repo_label"), report, costs, drift, exec_clean)
def _read_bounded_json(path: Path | str, label: str, *, allow_jsonl: bool = False) -> Any:
    target = Path(path)
    try:
        if target.is_symlink() or not target.is_file() or target.stat().st_size > MAX_INPUT_BYTES:
            raise ValueError(f"{label} must be an existing regular file <= {MAX_INPUT_BYTES} bytes")
        text = target.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{label} could not be read as UTF-8") from exc
    if not text:
        raise ValueError(f"{label} is empty")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        if allow_jsonl:
            try:
                return [json.loads(ln) for ln in text.splitlines() if ln.strip()]
            except json.JSONDecodeError as jexc:
                raise ValueError(f"{label} contains invalid JSON/JSONL") from jexc
        raise ValueError(f"{label} contains invalid JSON") from exc
def _project_finding(raw: Any, *, allow_replay_keys: bool = False) -> cb.ReviewerFinding:
    return cb.ReviewerFinding.from_record(raw) if (isinstance(raw, cb.ReviewerFinding) or not allow_replay_keys) else cb.ReviewerFinding.from_record({k: _req_map(raw, "finding")[k] for k in cb.ALLOWED_FINDING_KEYS if k in raw and (k != "finding_id" or raw[k] is not None)})
def _parse_case_list(raw_cases: Any) -> tuple[cb.BenchmarkCase, ...]:
    cases = []
    for item in (_req_map(r, "case entry") for r in cb._iter_items(raw_cases, "cases")):
        cid, defs = item.get("case_id"), []
        for d in (_req_map(x, "defect entry") for x in cb._iter_items(item.get("defects", []), "defects")):
            if not {"defect_class", "file_path", "line_start", "line_end", "expected_severity"} <= set(d):
                raise ValueError("defect entry missing required ground-truth fields")
            defs.append(cb.DefectGroundTruth(cid, d["defect_class"], d["file_path"], d["line_start"], d["line_end"], d["expected_severity"], d.get("spoiler_free_summary", "Ground-truth defect")))
        cases.append(cb.BenchmarkCase(cid, item.get("title", cid), tuple(defs), item.get("clean_control", len(defs) == 0)))
    if not cases:
        raise ValueError("cases list must not be empty")
    return tuple(cases)
def parse_baseline_payload(data: Any) -> tuple[dict[str, VendorBaseline], dict[str, Any] | None]:
    fp: dict[str, Any] | None = None
    if isinstance(data, Mapping) and data.get("schema") == SCORECARD_SCHEMA:
        fp, raw_d, c_tot = {k: data.get(k) for k in ("suite_id", "line_tolerance", "suite_digest")}, data.get("drift"), cb._require_int(data.get("cases_total"), "baseline.cases_total", min_value=1)
        if data.get("execution") is not None and ((ex := _sanitize_execution(data["execution"]))["errored"] or ex["incomplete"] or (ex["attempted"] and ex["cases_attempted"] != c_tot) or any(m["errored"] or m["incomplete"] for m in ex["by_vendor"].values())):
            raise ValueError("baseline scorecard has errored or incomplete execution")
        d_rows = [_req_map(x, "baseline.drift.vendors entry") for x in cb._iter_items(raw_d.get("vendors", []) if isinstance(raw_d, Mapping) else [], "baseline.drift.vendors")]
        d_by_v = {cb._require_id(d["vendor_id"], "baseline.drift.vendor_id", vendor=True): d for d in d_rows if "vendor_id" in d}
        raw_vs = [_req_map(x, "baseline.vendors entry") for x in cb._iter_items(data.get("vendors", []), "baseline.vendors")]
        if len(d_by_v) != sum("vendor_id" in d for d in d_rows) or not raw_vs or any(type(v.get("cases_evaluated")) is not int or v.get("cases_evaluated") != c_tot or any(cb._check_str(r, "baseline.drift.reason") in {"partial_suite_coverage", "incomplete_execution"} for r in cb._iter_items(d_by_v.get(cb._require_id(v.get("vendor_id"), "baseline.vendor_id", vendor=True), {}).get("reasons", ()), "baseline.drift.reasons")) for v in raw_vs):
            raise ValueError("baseline scorecard must have unique drift rows and full suite coverage for every vendor")
        raw_list = [{"vendor_id": vid, "model": d_by_v.get(vid, {}).get("model"), "harness_version": d_by_v.get(vid, {}).get("harness_version"), "recall": v.get("recall"), "clean_control_fpr": v.get("clean_control_fpr")} for v in raw_vs for vid in (cb._require_id(v.get("vendor_id"), "baseline.vendor_id", vendor=True),)]
    elif isinstance(data, Mapping):
        if "vendors" not in data:
            raise ValueError("baseline object must contain 'vendors'")
        raw_list = list(cb._iter_items(data["vendors"], "baseline.vendors"))
    else:
        raw_list = list(cb._iter_items(data, "baseline"))
    return _vmap((VendorBaseline(row.get("vendor_id"), row.get("model"), row.get("harness_version"), row.get("recall"), row.get("clean_control_fpr")) for row in (_req_map(r, "baseline vendor entry") for r in raw_list)), VendorBaseline, "baseline"), fp
def load_cases_file(path: Path | str) -> tuple[cb.BenchmarkCase, ...]:
    d = _read_bounded_json(path, "cases file")
    return _parse_case_list(d["cases"] if isinstance(d, Mapping) and "cases" in d else d)
def load_baseline_file(path: Path | str) -> tuple[dict[str, VendorBaseline], dict[str, Any] | None]: return parse_baseline_payload(_read_bounded_json(path, "baseline file"))
def load_results_file(path: Path | str) -> dict[str, Any]:
    """Load offline vendor runs from JSON, JSONL, or a `code_mower.replayReport.v1` artifact."""
    def _merge_prov(store: dict[str, VendorProvenance], vid: Any, model: Any, harness: Any) -> None:
        if model is None and harness is None:
            return
        cand, prev = VendorProvenance(vid, model, harness), store.get(cb._require_id(vid, "vendor_id", vendor=True))
        if prev is not None and ((prev.model is not None and cand.model is not None and prev.model != cand.model) or (prev.harness_version is not None and cand.harness_version is not None and prev.harness_version != cand.harness_version)):
            raise ValueError("conflicting model or harness_version metadata for vendor")
        store[cand.vendor_id] = cand if prev is None else VendorProvenance(cand.vendor_id, prev.model if cand.model is None else cand.model, prev.harness_version if cand.harness_version is None else cand.harness_version)
    def _cost(raw: Any, rec_id: str) -> CostAttributionRecord:
        obj = _req_map(raw, "cost entry")
        if set(obj) - (set(_COST_KEYS) | {"record_id", "case_id", "pr_id"}):
            raise ValueError("cost entry contains unsupported keys")
        return CostAttributionRecord(rec_id, obj.get("builder_usd"), obj.get("reviewer_usd"), obj.get("ci_infra_usd"))
    def _resolve_rev_usd(obj: Mapping[str, Any]) -> float | None:
        vals = {v for k in ("reviewer_usd", "cost_usd", "total_cost_usd") if k in obj and (v := _opt_float(obj[k], k)) is not None}
        if len(vals) > 1:
            raise ValueError("conflicting reviewer cost aliases in replay lane")
        return next(iter(vals), None)
    def _replay_lane_cost(ln: Mapping[str, Any], rec_id: str) -> CostAttributionRecord | None:
        c_raw, u_raw = ln.get("cost"), ln.get("usage_metrics")
        b = c_rev = ci = u_rev = None
        if c_raw is not None:
            c_obj = _req_map(c_raw, "replay lane cost")
            if set(c_obj) - _REPLAY_COST_KEYS:
                raise ValueError("replay lane cost contains unsupported keys")
            b, ci, c_rev = _opt_float(c_obj.get("builder_usd"), "builder_usd"), _opt_float(c_obj.get("ci_infra_usd"), "ci_infra_usd"), _resolve_rev_usd(c_obj)
        if u_raw is not None:
            u_obj = _req_map(u_raw, "replay lane usage_metrics")
            if set(u_obj) - _REPLAY_COST_KEYS:
                raise ValueError("replay lane usage_metrics contains unsupported keys")
            u_rev = _resolve_rev_usd(u_obj)
        if c_rev is not None and u_rev is not None and c_rev != u_rev:
            raise ValueError("conflicting reviewer_usd between replay lane cost and usage_metrics")
        rev = c_rev if c_rev is not None else u_rev
        return None if (b is None and rev is None and ci is None) else CostAttributionRecord(rec_id, b, rev, ci)
    payload, runs, prov = _read_bounded_json(path, "results file", allow_jsonl=True), [], {}
    if isinstance(payload, Mapping) and payload.get("schema") == "code_mower.replayReport.v1":
        stats, seen_c, seen_r, replay_costs = {"attempted": 0, "succeeded": 0, "errored": 0, "incomplete": 0, "cases_attempted": 0, "by_vendor": {}}, set(), set(), []
        for commit in (_req_map(c, "replay commit") for c in cb._iter_items(payload.get("commits", []), "commits")):
            cid = cb._require_id(commit.get("case_id") or commit.get("sha"), "case_id")
            for ln in (_req_map(x, "replay lane") for x in cb._iter_items(commit.get("lanes", []), "lanes")):
                st, vid = ln.get("status"), cb._require_id(ln.get("lane") or ln.get("vendor_id"), "vendor_id", vendor=True)
                rid = f"{vid}:{cid}"
                if rid in seen_r:
                    raise ValueError("replayReport.v1 contains duplicate vendor/case lane entry")
                seen_r.add(rid)
                seen_c.add(cid)
                vb = stats["by_vendor"].setdefault(vid, {"attempted": 0, "succeeded": 0, "errored": 0, "incomplete": 0})
                stats["attempted"], vb["attempted"] = stats["attempted"] + 1, vb["attempted"] + 1
                lane_cost = _replay_lane_cost(ln, rid)
                if lane_cost is not None:
                    replay_costs.append(lane_cost)
                if st == "ok":
                    if ln.get("findings_truncated") or "findings" not in ln:
                        raise ValueError("replayReport.v1 lane must include non-truncated findings")
                    runs.append(cb.VendorRunInput(vid, cid, ln.get("verdict"), tuple(_project_finding(f, allow_replay_keys=True) for f in cb._iter_items(ln["findings"], "findings"))))
                    stats["succeeded"], vb["succeeded"] = stats["succeeded"] + 1, vb["succeeded"] + 1
                    _merge_prov(prov, vid, ln.get("model"), ln.get("harness_version"))
                else:
                    k = "incomplete" if st == "incomplete" else "errored"
                    stats[k], vb[k] = stats[k] + 1, vb[k] + 1
        stats["cases_attempted"] = len(seen_c)
        if not runs:
            raise ValueError("replayReport.v1 artifact contains no completed ('ok') lane reviews to score")
        return {"runs": tuple(runs), "provenance": prov, "costs": tuple(replay_costs) if replay_costs else None, "cost_unit": "per_run", "cases": None, "baseline": None, "baseline_fingerprint": None, "repo": None, "suite_id": None, "execution": stats, "attempted_run_ids": frozenset(seen_r)}
    costs, cases, baseline, base_fp, repo_label, suite_id, has_top_costs = [], None, None, None, None, None, False
    if isinstance(payload, Mapping) and "runs" not in payload and "case_id" in payload and ("vendor_id" in payload or "lane" in payload):
        raw_runs: list[Any] = [payload]
    elif isinstance(payload, Mapping):
        if "runs" not in payload:
            raise ValueError("results JSON object must contain 'runs' or be a replayReport.v1 payload")
        raw_runs, repo_label, suite_id, cases = list(cb._iter_items(payload["runs"], "runs")), (None if payload.get("repo") is None else cb.normalize_relative_path(payload["repo"], "repo")), (None if payload.get("suite_id") is None else cb._require_id(payload["suite_id"], "suite_id")), (None if payload.get("cases") is None else _parse_case_list(payload["cases"]))
        baseline, base_fp = (None, None) if payload.get("baseline") is None else parse_baseline_payload(payload["baseline"])
        if payload.get("vendor_metadata") is not None:
            vm = payload["vendor_metadata"]
            for k, v in (vm.items() if isinstance(vm, Mapping) else ((m.get("vendor_id"), m) for m in (_req_map(x, "vendor_metadata entry") for x in cb._iter_items(vm, "vendor_metadata")))):
                _merge_prov(prov, k, _req_map(v, "vendor_metadata entry").get("model"), _req_map(v, "vendor_metadata entry").get("harness_version"))
        if payload.get("costs") is not None:
            has_top_costs = True
            costs = [_cost(c, c.get("case_id") or c.get("record_id") or c.get("pr_id") or (_ for _ in ()).throw(ValueError("costs entry must specify case_id, record_id, or pr_id"))) for c in (_req_map(x, "costs entry") for x in cb._iter_items(payload["costs"], "costs"))]
    else:
        raw_runs = list(cb._iter_items(payload, "runs"))
    parsed_rows = [_req_map(r, "run entry") for r in raw_runs]
    any_inline, inline_costs = any(row.get("cost") is not None for row in parsed_rows), []
    if has_top_costs and any_inline:
        raise ValueError("cannot specify both top-level 'costs' and inline run 'cost' entries")
    for row in parsed_rows:
        if "findings" not in row:
            raise ValueError("run entry missing required 'findings' field")
        vrun = cb.VendorRunInput(row.get("vendor_id", row.get("lane")), row.get("case_id"), row.get("verdict"), tuple(_project_finding(f) for f in cb._iter_items(row["findings"], "findings")))
        runs.append(vrun)
        _merge_prov(prov, vrun.vendor_id, row.get("model"), row.get("harness_version"))
        if any_inline:
            inline_costs.append(_cost(row["cost"], f"{vrun.vendor_id}:{vrun.case_id}") if row.get("cost") is not None else CostAttributionRecord(f"{vrun.vendor_id}:{vrun.case_id}"))
    if not runs:
        raise ValueError("results file contains no vendor runs to score")
    return {"runs": tuple(runs), "provenance": prov, "costs": tuple(costs) if has_top_costs else (tuple(inline_costs) if any_inline else None), "cost_unit": "per_case" if has_top_costs else "per_run", "cases": cases, "baseline": baseline, "baseline_fingerprint": base_fp, "repo": repo_label, "suite_id": suite_id, "execution": None, "attempted_run_ids": None}
def run_seeded_benchmark(*, lanes: Sequence[str], runner: preflight.RunnerCallable, cases: Sequence[cb.BenchmarkCase] | None = None, diffs_by_case: Mapping[str, str] | None = None, repo_label: str = DEFAULT_REPO_LABEL, suite_id: str = DEFAULT_SUITE_ID, timeout_seconds: int = preflight.DEFAULT_TIMEOUT_SECONDS, line_tolerance: int = 5, baseline: Mapping[str, VendorBaseline] | Iterable[VendorBaseline] | None = None, baseline_fingerprint: Mapping[str, Any] | None = None, provenance: Mapping[str, VendorProvenance] | Iterable[VendorProvenance] | None = None, cost_records: Iterable[CostAttributionRecord] | None = None) -> tuple[CalibrationScorecard, dict[str, Any]]:
    """Invoke reviewer lanes against spoiler-free seeded diffs in an isolated temp dir."""
    if not lanes or (cases is not None and diffs_by_case is None):
        raise ValueError("lanes must not be empty and custom cases require matching diffs_by_case")
    lane_ids, resolved_cases, diff_map = tuple(cb._require_id(ln, "lane", vendor=True) for ln in lanes), tuple(default_seeded_suite_cases() if cases is None else cases), (SEEDED_CASE_DIFFS if diffs_by_case is None else diffs_by_case)
    sid, tol = cb._require_id(suite_id, "suite_id"), cb._require_int(line_tolerance, "line_tolerance", min_value=0)
    if len(set(lane_ids)) != len(lane_ids) or any(not diff_map.get(c.case_id) for c in resolved_cases):
        raise ValueError("lanes must be unique and every live case must have a non-empty diff fixture")
    cb.normalize_relative_path(repo_label, "repo_label")
    cb.evaluate_calibration_benchmark(resolved_cases, (), line_tolerance=tol)
    prov_map, base_map, cost_list = _vmap(provenance, VendorProvenance, "provenance"), (None if baseline is None else _vmap(baseline, VendorBaseline, "baseline")), (None if cost_records is None else list(cb._iter_items(cost_records, "cost_records")))
    _check_baseline_fp(baseline_fingerprint, suite_id=sid, line_tolerance=tol, cases=resolved_cases, diffs_by_case=diff_map)
    live_ids = {f"{ln}:{c.case_id}" for ln in lane_ids for c in resolved_cases}
    if cost_list:
        if any(not isinstance(rec, CostAttributionRecord) or rec.record_id not in live_ids for rec in cost_list):
            raise ValueError("cost_records record_id must match suite vendor_id:case_id")
        summarize_cost_attribution(cost_list, expected_records=len(live_ids), unit="per_run")
    try:
        doctrine = review_prompts.load_review_prompt(("base-audit",), prompt_dir=review_prompts.packaged_prompt_dir(), missing_ok=True).strip()
    except (OSError, ValueError):
        doctrine = ""
    runs, stats = [], {"attempted": 0, "succeeded": 0, "errored": 0, "incomplete": 0, "cases_attempted": len(resolved_cases), "by_vendor": {ln: {"attempted": 0, "succeeded": 0, "errored": 0, "incomplete": 0} for ln in lane_ids}}
    costs_by_id: dict[str, CostAttributionRecord] = {rec.record_id: rec for rec in (cost_list or ())}
    def _record_cost(rid: str, buckets: Mapping[str, float | None] | None) -> None:
        if buckets is None:
            return
        prev = costs_by_id.get(rid)
        costs_by_id[rid] = CostAttributionRecord(rid, buckets["builder_usd"] if prev is None or prev.builder_usd is None else prev.builder_usd, buckets["reviewer_usd"] if prev is None or prev.reviewer_usd is None else prev.reviewer_usd, buckets["ci_infra_usd"] if prev is None or prev.ci_infra_usd is None else prev.ci_infra_usd)
    with tempfile.TemporaryDirectory(prefix="cm-calib-bench-") as tmp:
        isolated_root = Path(tmp)
        for case in resolved_cases:
            diff_text = diff_map[case.case_id]
            diff_block, valid_lines = preflight.format_untrusted_diff_block(diff_text), preflight.antigravity_cli_audit_pr._reviewed_diff_valid_lines(diff_text)
            for ln in lane_ids:
                vb = stats["by_vendor"][ln]
                stats["attempted"], vb["attempted"] = stats["attempted"] + 1, vb["attempted"] + 1
                scope_instr = preflight.ANTIGRAVITY_DIFF_ONLY_CONTEXT_INSTRUCTION if ln == "antigravity" else _DIFF_ONLY_REVIEW_NOTE
                hdr = f"You are running a read-only local {ln} diff-only code review.\n{scope_instr}Return ONLY valid JSON with schema='codeMower.codexAudit.v1', verdict='pass'|'blocked', concise summary, and findings[] (severity P0|P1|P2|P3, concise title, repo-relative file, integer line, detail).\n"
                req = preflight.PreflightLaneRequest(ln, "0" * 40, "0" * 40, "1" * 40, diff_text, {"files": 1, "diff_bytes": len(diff_text.encode("utf-8"))}, f"{hdr}\n{doctrine}\n\n{diff_block}" if doctrine else f"{hdr}\n{diff_block}", isolated_root, timeout_seconds)
                rid = f"{ln}:{case.case_id}"
                try:
                    raw_res = runner(req)
                    _record_cost(rid, cb.extract_lane_usage_cost(raw_res)[1])
                    payload, full_findings = preflight.normalize_lane_result(ln, raw_res, fail_on="P2", diff_text=diff_text, allow_insufficient_context_marker=(ln == "antigravity"))
                    if payload.get("review_limitation") == "insufficient_context":
                        stats["incomplete"], vb["incomplete"] = stats["incomplete"] + 1, vb["incomplete"] + 1
                        continue
                    seen_ids: set[str] = set()
                    proj = [cb.ReviewerFinding(rf.file, rf.line, rf.severity, rf.title, None) if (rf.finding_id is not None and rf.finding_id in seen_ids) else (seen_ids.add(rf.finding_id) or rf if rf.finding_id is not None else rf) for rf in (_project_finding(f, allow_replay_keys=True) for f in full_findings)]
                    if any(rf.file not in valid_lines or rf.line not in valid_lines[rf.file] for rf in proj):
                        raise ValueError("live finding cites file or line outside reviewed diff")
                    runs.append(cb.VendorRunInput(ln, case.case_id, str(payload.get("verdict", "pass")).upper(), tuple(proj)))
                except Exception as exc:
                    if isinstance(err_u := getattr(exc, "usage_metrics", None), Mapping):
                        try:
                            _record_cost(rid, cb.extract_lane_usage_cost({"usage_metrics": err_u})[1])
                        except ValueError:
                            pass
                    stats["errored"], vb["errored"] = stats["errored"] + 1, vb["errored"] + 1
                    continue
                stats["succeeded"], vb["succeeded"] = stats["succeeded"] + 1, vb["succeeded"] + 1
    return evaluate_calibration_suite(resolved_cases, runs, cost_records=tuple(costs_by_id.values()) if costs_by_id else None, cost_unit="per_run", provenance=prov_map, baseline=base_map, baseline_fingerprint=baseline_fingerprint, execution=stats, attempted_run_ids=live_ids, diffs_by_case=diff_map, repo_label=repo_label, suite_id=sid, line_tolerance=tol), stats
def render_suite_catalog(catalog: Mapping[str, Any], *, markdown: bool = False) -> str:
    return "\n".join([f"# Code Mower Calibration Benchmark Suite (`{catalog['suite_id']}`)", "", f"- **Cases:** {catalog['cases_total']} ({catalog['defective_cases_total']} defective, {catalog['clean_control_cases_total']} clean controls)", f"- **Defect classes:** {', '.join(catalog['defect_classes'])}", "", "| Case ID | Kind | Defect Classes | Severities | Title |", "| --- | --- | --- | --- | --- |", *(f"| `{c['case_id']}` | {'clean-control' if c['clean_control'] else 'seeded-defect'} | {', '.join(c['defect_classes']) or 'none'} | {', '.join(c['expected_severities']) or 'none'} | {c['title']} |" for c in catalog["cases"])]) + "\n" if markdown else "\n".join([f"Code Mower Calibration Benchmark Suite [{catalog['suite_id']}] (offline, zero code egress)", f"Cases: {catalog['cases_total']} (defective={catalog['defective_cases_total']}, clean_controls={catalog['clean_control_cases_total']}, seeded_defects={catalog['seeded_defects_total']})", f"Defect classes: {', '.join(catalog['defect_classes'])}", "", *(f"- {c['case_id']} [{'CLEAN' if c['clean_control'] else ','.join(c['defect_classes'])}] — {c['title']}" for c in catalog["cases"]), "\nTip: pass --results-file <path> to score offline results, or --live to run selected vendor CLIs."]) + "\n"
def render_scorecard(sc: CalibrationScorecard, *, markdown: bool = False) -> str:
    """Render a concise per-repo calibration scorecard in Markdown or plain text."""
    r, d_by_v, c, parity_v = sc.report, {d["vendor_id"]: d for d in sc.drift["vendors"]}, sc.cost_attribution, sc.parity_summary()["vendors"]
    v_by_id = {v.vendor_id: v for v in r.vendors}
    all_vids = sorted(set(v_by_id) | set(parity_v))
    pct, ci = (lambda v: "n/a" if v is None else f"{v * 100:.1f}%"), (lambda b: "n/a" if b is None else f"[{b[0] * 100:.1f}%, {b[1] * 100:.1f}%]")
    usd = lambda v, m: f"unmeasured (0/{c['records_total']})" if (v is None or m == 0) else f"${v:.4f} ({m}/{c['records_total']}{' measured' if m < c['records_total'] else ''})"  # noqa: E731
    gap = f"errored={sc.execution['errored']}, incomplete={sc.execution['incomplete']} (succeeded={sc.execution['succeeded']}/{sc.execution['attempted']})" if sc.execution and (sc.execution.get("errored") or sc.execution.get("incomplete")) else ""
    if markdown:
        md_rows = [
            f"| `{vid}` | `{d_by_v[vid]['model'] if vid in d_by_v and d_by_v[vid]['model'] else 'unknown'}` | {pct(v.recall)} {ci(v.recall_wilson_95)} | {pct(v.p0_p1_recall)} | {pct(v.precision)} | {pct(v.clean_control_fpr)} | {pct(v.severity_exact_match_rate)} / {pct(v.severity_under_rate)} / {pct(v.severity_over_rate)} | `{'pass' if parity_v.get(vid) else 'fail'}` | `{d_by_v[vid]['status'] if vid in d_by_v else 'uncalibrated'}` |"
            if (v := v_by_id.get(vid)) is not None
            else f"| `{vid}` | `{d_by_v[vid]['model'] if vid in d_by_v and d_by_v[vid]['model'] else 'unknown'}` | n/a | n/a | n/a | n/a | n/a / n/a / n/a | `fail` | `{d_by_v[vid]['status'] if vid in d_by_v else 'uncalibrated'}` |"
            for vid in all_vids
        ]
        lines = [f"# Calibration Scorecard — `{sc.repo}` (`{sc.suite_id}`)", "", f"- **Cases:** {r.cases_total} ({r.defective_cases_total} defective, {r.clean_control_cases_total} clean controls; {r.seeded_defects_total} seeded defects; tolerance=+/-{r.line_tolerance}L)", f"- **Defect classes:** {', '.join(r.defect_classes)}", "", "## Per-Vendor Calibration", "", "| Vendor | Model | Recall (95% CI) | P0/P1 Recall | Precision | Clean FPR | Sev Exact/Under/Over | Parity | Status |", "| --- | --- | --- | --- | --- | --- | --- | --- | --- |", *md_rows]
        if r.orthogonality:
            lines.extend(["", "## Cross-Vendor Orthogonality", "", "| Pair | Combined Recall | Unique A | Unique B | Jaccard | Both / A-only / B-only / Neither |", "| --- | --- | --- | --- | --- | --- |", *(f"| `{o.vendor_a}` vs `{o.vendor_b}` | {pct(o.combined_recall)} | {pct(o.unique_catch_rate_a)} | {pct(o.unique_catch_rate_b)} | {pct(o.jaccard_agreement)} | {o.both_caught} / {o.only_vendor_a} / {o.only_vendor_b} / {o.neither_caught} |" for o in r.orthogonality)])
        return "\n".join([*lines, "", f"## 4-Bucket Cost Attribution & Coverage (`{c['unit']}`)", "", f"- **Builder spend:** {usd(c['builder_usd'], c['builder_measured_count'])}", f"- **Reviewer spend:** {usd(c['reviewer_usd'], c['reviewer_measured_count'])}", f"- **CI/infra spend:** {usd(c['ci_infra_usd'], c['ci_infra_measured_count'])}", f"- **Unmeasured buckets:** {c['unmeasured_count']} (coverage={pct(c['coverage_ratio'])}; complete_records={c['complete_records']}/{c['records_total']})", "", "## Calibration Drift & Invalidation", "", f"- **Baseline compared:** {sc.drift['baseline_compared']} | **Any invalidated:** {sc.drift['any_invalidated']} | **Any drift:** {sc.drift['any_drift_detected']}", *(f"- `{dv['vendor_id']}`: status=`{dv['status']}` (reasons: {', '.join(dv['reasons']) if dv['reasons'] else 'none'})" for dv in sc.drift["vendors"]), *([f"- **Execution gaps:** {gap}"] if gap else [])]) + "\n"
    txt_rows = [
        f"- {vid} [{d_by_v[vid]['status'] if vid in d_by_v else 'uncalibrated'}]: recall={pct(v.recall)} {ci(v.recall_wilson_95)}, p0_p1_recall={pct(v.p0_p1_recall)}, precision={pct(v.precision)}, clean_fpr={pct(v.clean_control_fpr)}, parity={'pass' if parity_v.get(vid) else 'fail'}, sev_exact={pct(v.severity_exact_match_rate)} (tp={v.true_positives}, fn={v.false_negatives}, fp={v.false_positives})"
        if (v := v_by_id.get(vid)) is not None
        else f"- {vid} [{d_by_v[vid]['status'] if vid in d_by_v else 'uncalibrated'}]: recall=n/a, p0_p1_recall=n/a, precision=n/a, clean_fpr=n/a, parity=fail, sev_exact=n/a (no successful runs)"
        for vid in all_vids
    ]
    return "\n".join([f"Code Mower Calibration Scorecard [{sc.repo}] (suite={sc.suite_id}, cases={r.cases_total}, controls={r.clean_control_cases_total}, defects={r.seeded_defects_total})", "", *txt_rows, *(f"  pair {o.vendor_a} vs {o.vendor_b}: combined_recall={pct(o.combined_recall)}, unique_a={pct(o.unique_catch_rate_a)}, unique_b={pct(o.unique_catch_rate_b)}, jaccard={pct(o.jaccard_agreement)}" for o in r.orthogonality), "", f"Cost coverage ({c['unit']}; {c['complete_records']}/{c['records_total']} complete, unmeasured_buckets={c['unmeasured_count']}, coverage={pct(c['coverage_ratio'])}): builder={usd(c['builder_usd'], c['builder_measured_count'])} | reviewer={usd(c['reviewer_usd'], c['reviewer_measured_count'])} | ci_infra={usd(c['ci_infra_usd'], c['ci_infra_measured_count'])}", f"Drift: baseline_compared={sc.drift['baseline_compared']}, any_invalidated={sc.drift['any_invalidated']}, any_drift={sc.drift['any_drift_detected']}", *([f"Execution gaps: {gap}"] if gap else [])]) + "\n"
