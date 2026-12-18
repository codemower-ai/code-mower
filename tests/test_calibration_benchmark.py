"""Unit tests for the offline cross-vendor reviewer calibration benchmark engine (#1178)."""

from __future__ import annotations

import json
import math
import unittest

from code_mower.calibration_benchmark import (
    DEFECT_CLASSES,
    REDACTED_PATH,
    SCHEMA,
    BenchmarkCase,
    DefectGroundTruth,
    ReviewerFinding,
    VendorCalibrationMetrics,
    VendorRunInput,
    build_four_bucket_cost_entry,
    calibration_parity_passed,
    default_seeded_benchmark_cases,
    evaluate_calibration_benchmark,
    extract_cli_usage_cost,
    extract_lane_usage_cost,
    normalize_relative_path,
    wilson_95_interval,
)
from code_mower.seeded_corpus_p0p1 import P0P1_SEEDED_SPECS


def _f(file: str, line: int, severity: str, title: str = "Seeded defect finding", **extra: object) -> dict[str, object]:
    return {"file": file, "line": line, "severity": severity, "title": title, **extra}


class CalibrationBenchmarkTests(unittest.TestCase):
    def test_default_seeded_suite_covers_all_defect_classes_and_clean_controls(self) -> None:
        cases = default_seeded_benchmark_cases()
        self.assertEqual((len(cases), len({c.case_id for c in cases})), (51, 51))
        self.assertEqual(
            [c.case_id for c in cases[:8]],
            [
                "case-deadlock-01",
                "case-bundle-leak-02",
                "case-readonly-container-03",
                "case-fail-open-04",
                "case-snapshot-race-05",
                "case-rate-limit-06",
                "case-clean-control-07",
                "case-clean-control-08",
            ],
        )
        self.assertEqual([c.case_id for c in cases[8:32]], [spec[0] for spec in P0P1_SEEDED_SPECS])
        defective = [c for c in cases if not c.clean_control]
        controls = [c for c in cases if c.clean_control]
        self.assertEqual((len(defective), len(controls)), (36, 15))
        self.assertEqual(sum(1 for c in defective for d in c.defects if d.expected_severity in {"P0", "P1"}), 35)
        self.assertTrue(all(len(c.defects) == 0 for c in controls))
        self.assertTrue(all(d.expected_severity in {"P0", "P1"} for c in cases[8:] if not c.clean_control for d in c.defects))
        self.assertEqual({d.defect_class for c in defective for d in c.defects}, set(DEFECT_CLASSES))

    def test_matching_tolerance_and_duplicate_finding_non_inflation(self) -> None:
        cases = default_seeded_benchmark_cases()[:2]
        d0, d1 = cases[0].defects[0], cases[1].defects[0]
        runs = [
            VendorRunInput("claude", cases[0].case_id, "BLOCKED", [_f(d0.file_path, d0.line_start - 5, "P0", f"Dup {i}") for i in range(10)]),
            VendorRunInput("claude", cases[1].case_id, "BLOCKED", [_f(d1.file_path, d1.line_end + 6, "P0", "Too far"), _f("src/other/file.py", d1.line_start, "P1", "Wrong file")]),
        ]
        vm = evaluate_calibration_benchmark(cases, runs, line_tolerance=5).vendors[0]
        self.assertEqual((vm.total_seeded_defects, vm.true_positives, vm.false_negatives, vm.false_positives, vm.blocking_false_positives), (2, 1, 1, 11, 11))
        self.assertEqual((vm.recall, vm.precision), (0.5, round(1 / 12, 6)))
        boundary = evaluate_calibration_benchmark(
            cases[1:2], [VendorRunInput("codex", cases[1].case_id, "BLOCKED", [_f(f"./{d1.file_path}", d1.line_end + 5, "P0")])], line_tolerance=5
        )
        self.assertEqual(boundary.vendors[0].true_positives, 1)

    def test_max_cardinality_bipartite_matching_and_line_zero_unknown_location(self) -> None:
        # Codex regression 1: max-cardinality bipartite matching matches both defects@10,20 with findings@15,5.
        pair_case = BenchmarkCase("case-bipartite", "Two nearby defects", (
            DefectGroundTruth("case-bipartite", "deadlock", "src/a.py", 10, 10, "P1", "First defect"),
            DefectGroundTruth("case-bipartite", "snapshot_race", "src/a.py", 20, 20, "P1", "Second defect"),
        ), False)
        vm_bi = evaluate_calibration_benchmark(
            (pair_case,), [VendorRunInput("codex", "case-bipartite", "BLOCKED", [_f("src/a.py", 15, "P1", "Mid"), _f("src/a.py", 5, "P1", "Low")])], line_tolerance=5
        ).vendors[0]
        self.assertEqual((vm_bi.true_positives, vm_bi.false_negatives, vm_bi.false_positives), (2, 0, 0))

        # Codex regressions 2 & 3: line=0 and [redacted-path] accepted on ReviewerFinding but never match defects.
        near_top = BenchmarkCase("case-line-zero", "Top and mid defects", (
            DefectGroundTruth("case-line-zero", "bundle_leak", "src/top.py", 2, 2, "P0", "Near top defect"),
            DefectGroundTruth("case-line-zero", "deadlock", "src/top.py", 40, 42, "P1", "Mid file defect"),
        ), False)
        vm_zero = evaluate_calibration_benchmark(
            (near_top,), [VendorRunInput("claude", "case-line-zero", "BLOCKED", [_f("src/top.py", 0, "P0", "Unknown line"), _f(REDACTED_PATH, 2, "P0", "Redacted path"), _f("src/top.py", 41, "P1", "Matched mid")])], line_tolerance=5
        ).vendors[0]
        self.assertEqual((vm_zero.true_positives, vm_zero.false_negatives, vm_zero.false_positives, vm_zero.blocking_false_positives), (1, 1, 2, 2))
        with self.assertRaises(ValueError):
            DefectGroundTruth("c-redacted", "deadlock", REDACTED_PATH, 1, 2, "P0", "Summary")

        # Codex regression 4: duplicate finding_id rejected; identical findings without IDs match at most 1 defect.
        overlap = BenchmarkCase("case-overlap", "Overlapping nearby defects", (
            DefectGroundTruth("case-overlap", "deadlock", "src/x.py", 10, 10, "P1", "Defect one"),
            DefectGroundTruth("case-overlap", "snapshot_race", "src/x.py", 12, 12, "P1", "Defect two"),
        ), False)
        with self.assertRaises(ValueError):
            VendorRunInput("codex", "case-overlap", "BLOCKED", [_f("src/x.py", 11, "P1", "Repeat", finding_id="F1"), _f("src/x.py", 11, "P1", "Repeat", finding_id="F1")])
        vm_dup = evaluate_calibration_benchmark(
            (overlap,), [VendorRunInput("codex", "case-overlap", "BLOCKED", [_f("src/x.py", 11, "P1", "Repeat"), _f("src/x.py", 11, "P1", "Repeat")])], line_tolerance=5
        ).vendors[0]
        self.assertEqual((vm_dup.true_positives, vm_dup.false_negatives, vm_dup.false_positives, vm_dup.blocking_false_positives), (1, 1, 1, 1))

    def test_per_vendor_metrics_severity_calibration_fpr_and_wilson_bounds(self) -> None:
        cases = default_seeded_benchmark_cases()
        d0, d1, d2 = cases[0].defects[0], cases[1].defects[0], cases[2].defects[0]
        runs = [
            VendorRunInput("codex", cases[0].case_id, "BLOCKED", [_f(d0.file_path, d0.line_start, "P0")]),  # exact
            VendorRunInput("codex", cases[1].case_id, "BLOCKED", [_f(d1.file_path, d1.line_end, "P2")]),    # under
            VendorRunInput("codex", cases[2].case_id, "BLOCKED", [_f(d2.file_path, d2.line_start, "P0")]),  # over
            VendorRunInput("codex", cases[5].case_id, "PASS", ()),                                          # miss
            VendorRunInput("codex", cases[6].case_id, "PASS", [_f("src/clean.py", 12, "P3", "Advisory nit")]),
            VendorRunInput("codex", cases[7].case_id, "PASS", [_f("src/clean.py", 15, "P1", "Blocking on clean")]),
        ]
        vm = evaluate_calibration_benchmark(cases, runs, line_tolerance=5).vendors[0]
        self.assertEqual((vm.cases_evaluated, vm.defective_cases, vm.clean_control_cases), (6, 4, 2))
        self.assertEqual((vm.total_seeded_defects, vm.true_positives, vm.false_negatives, vm.false_positives, vm.blocking_false_positives), (4, 3, 1, 2, 1))
        self.assertEqual((vm.recall, vm.p0_p1_recall, vm.p0_p1_defects, vm.p0_p1_true_positives, vm.precision, vm.clean_control_fpr), (0.75, 1.0, 3, 3, 0.6, 0.5))
        self.assertEqual(vm.to_dict()["p0_p1_recall"], 1.0)
        third = round(1 / 3, 6)
        self.assertEqual((vm.severity_exact_match_rate, vm.severity_under_rate, vm.severity_over_rate), (third, third, third))
        self.assertIsNotNone(vm.recall_wilson_95)
        low, high = vm.recall_wilson_95  # type: ignore[misc]
        self.assertTrue(0.0 <= low <= vm.recall <= high <= 1.0 and math.isfinite(low) and math.isfinite(high))
        self.assertEqual((low, high), wilson_95_interval(3, 4))
        self.assertEqual((wilson_95_interval(0, 10)[0], wilson_95_interval(10, 10)[1]), (0.0, 1.0))  # type: ignore[index]
        # Clean control with verdict=BLOCKED and zero findings also increments clean_control_fpr
        blk_ctrl = evaluate_calibration_benchmark(cases, [VendorRunInput("claude", cases[6].case_id, "BLOCKED", ())]).vendors[0]
        self.assertEqual(blk_ctrl.clean_control_fpr, 1.0)

    def test_zero_denominators_return_none_never_zero(self) -> None:
        cases = default_seeded_benchmark_cases()
        vm = evaluate_calibration_benchmark(cases, [VendorRunInput("claude", cases[6].case_id, "PASS", ())]).vendors[0]
        self.assertEqual((vm.recall, vm.p0_p1_recall, vm.recall_wilson_95, vm.precision, vm.clean_control_fpr), (None, None, None, None, 0.0))
        p2_only = evaluate_calibration_benchmark(cases, [VendorRunInput("claude", cases[5].case_id, "PASS", ())]).vendors[0]
        self.assertEqual((p2_only.recall, p2_only.p0_p1_recall, p2_only.p0_p1_defects), (0.0, None, 0))
        self.assertEqual((vm.severity_exact_match_rate, vm.severity_under_rate, vm.severity_over_rate), (None, None, None))
        self.assertIsNone(wilson_95_interval(0, 0))
        miss = evaluate_calibration_benchmark(cases, [VendorRunInput("claude", cases[0].case_id, "PASS", ()), VendorRunInput("codex", cases[0].case_id, "PASS", ())])
        self.assertIsNone(miss.vendors[0].clean_control_fpr)
        o_miss = miss.orthogonality[0]
        self.assertEqual((o_miss.combined_recall, o_miss.unique_catch_rate_a, o_miss.unique_catch_rate_b, o_miss.jaccard_agreement), (0.0, None, None, None))
        disjoint = evaluate_calibration_benchmark(cases, [VendorRunInput("claude", cases[0].case_id, "PASS", ()), VendorRunInput("codex", cases[1].case_id, "PASS", ())])
        self.assertEqual((disjoint.orthogonality[0].shared_defects_evaluated, disjoint.orthogonality[0].combined_recall), (0, None))

    def test_cross_vendor_orthogonality_and_deterministic_metadata_only_json(self) -> None:
        cases = default_seeded_benchmark_cases()[:4]
        d0, d1, d2 = cases[0].defects[0], cases[1].defects[0], cases[2].defects[0]
        runs = [
            VendorRunInput("codex", cases[0].case_id, "BLOCKED", [_f(d0.file_path, d0.line_start, "P0", "Shared catch")]),
            VendorRunInput("codex", cases[1].case_id, "PASS", ()),
            VendorRunInput("codex", cases[2].case_id, "BLOCKED", [_f(d2.file_path, d2.line_start, "P1", "Unique codex catch")]),
            VendorRunInput("codex", cases[3].case_id, "PASS", ()),
            VendorRunInput("claude", cases[0].case_id, "BLOCKED", [_f(d0.file_path, d0.line_start, "P0", "Shared catch")]),
            VendorRunInput("claude", cases[1].case_id, "BLOCKED", [_f(d1.file_path, d1.line_start, "P0", "Unique claude catch")]),
            VendorRunInput("claude", cases[2].case_id, "PASS", ()),
            VendorRunInput("claude", cases[3].case_id, "PASS", ()),
        ]
        rep_a = evaluate_calibration_benchmark(cases, runs)
        rep_b = evaluate_calibration_benchmark(cases, list(reversed(runs)))
        self.assertEqual(rep_a.to_json(), rep_b.to_json())
        o = rep_a.orthogonality[0]
        self.assertEqual((o.vendor_a, o.vendor_b, o.shared_defects_evaluated, o.both_caught, o.union_caught), ("claude", "codex", 4, 1, 3))
        self.assertEqual((o.only_vendor_a, o.only_vendor_b, o.neither_caught, o.combined_recall), (1, 1, 1, 0.75))
        self.assertGreater(o.combined_recall, max(v.recall for v in rep_a.vendors if v.recall is not None))
        third = round(1 / 3, 6)
        self.assertEqual((o.unique_catch_rate_a, o.unique_catch_rate_b, o.jaccard_agreement), (third, third, third))
        raw = rep_a.to_json()
        self.assertEqual(json.loads(raw)["schema"], SCHEMA)
        self.assertNotIn("Unique claude catch", raw)
        self.assertNotIn(d0.file_path, raw)

    def test_strict_validation_rejects_duplicates_bad_paths_bools_and_secrets(self) -> None:
        cases = default_seeded_benchmark_cases()
        d0 = cases[0].defects[0]
        with self.assertRaises(ValueError):
            evaluate_calibration_benchmark(cases, [VendorRunInput("Claude", cases[0].case_id, "PASS", ()), VendorRunInput("claude", cases[0].case_id, "PASS", ())])
        with self.assertRaises(ValueError):
            evaluate_calibration_benchmark(cases, [VendorRunInput("claude", "case-unknown", "PASS", ())])
        for bad_tol in (True, False, -1, 1.5):
            with self.assertRaises(ValueError):
                evaluate_calibration_benchmark(cases, [], line_tolerance=bad_tol)  # type: ignore[arg-type]
        for bad_w in ((True, 2), (1, False), (3, 2), (-1, 2)):
            with self.assertRaises(ValueError):
                wilson_95_interval(*bad_w)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            BenchmarkCase("c-bad", "Mismatch", (DefectGroundTruth("c-bad", "deadlock", "src/a.py", 1, 2, "P0", "Summary"),), True)
        with self.assertRaises(ValueError):
            BenchmarkCase("c-empty", "Mismatch", (), False)
        personal_rel = "Users" + "/alice/repo/a.py"
        for bad_path in ("/etc/passwd", "../x.py", "src/../a.py", "src\\a.py", "C:/a.py", "~/a.py", personal_rel, "src/a\x00.py", "src/\ud800.py"):
            with self.subTest(bad_path=bad_path), self.assertRaises(ValueError):
                normalize_relative_path(bad_path)
        for bad_gt in (
            ("c1", "deadlock", "src/a.py", True, 5, "P0", "Summary"),
            ("c1", "deadlock", "src/a.py", 10, 5, "P0", "Summary"),
            ("c1", "unknown_cls", "src/a.py", 1, 5, "P0", "Summary"),
            ("c1", "deadlock", "src/a.py", 1, 5, "P0", "Bearer abcdefghijklmnop"),
        ):
            with self.assertRaises(ValueError):
                DefectGroundTruth(*bad_gt)  # type: ignore[arg-type]
        for bad_f in ((d0.file_path, False, "P0", "Bool"), (d0.file_path, -3, "P0", "Neg"), (d0.file_path, 10, "P9", "Bad")):
            with self.assertRaises(ValueError):
                ReviewerFinding(*bad_f)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            VendorRunInput("claude", cases[0].case_id, "MAYBE", ())
        with self.assertRaises(ValueError):
            VendorRunInput("claude", cases[0].case_id, "BLOCKED", [_f(d0.file_path, 45, "P0", raw_code="secret")])

    def test_cli_usage_cost_and_four_bucket_helpers_preserve_unmeasured_none(self) -> None:
        self.assertEqual(extract_cli_usage_cost(), {"reviewer_usd": None, "input_tokens": None, "output_tokens": None, "cached_input_tokens": None, "total_tokens": None})
        self.assertEqual(build_four_bucket_cost_entry(), {"builder_usd": None, "reviewer_usd": None, "ci_infra_usd": None, "total_usd": None})
        self.assertEqual(build_four_bucket_cost_entry(reviewer_usd=0.0), {"builder_usd": None, "reviewer_usd": 0.0, "ci_infra_usd": None, "total_usd": 0.0})
        self.assertEqual(build_four_bucket_cost_entry(builder_usd=1.25, reviewer_usd=0.05), {"builder_usd": 1.25, "reviewer_usd": 0.05, "ci_infra_usd": None, "total_usd": 1.3})
        usage, buckets = extract_lane_usage_cost({"verdict": "pass", "usage_metrics": {"reviewer_usd": None, "input_tokens": 50, "output_tokens": 10, "cached_input_tokens": None, "total_tokens": None}})
        self.assertEqual((usage["input_tokens"], usage["total_tokens"], usage["reviewer_usd"], buckets), (50, None, None, None))  # type: ignore[index]
        self.assertEqual((extract_lane_usage_cost({"verdict": "pass", "usage": {"input_tokens": 100, "output_tokens": 50}})[0]["total_tokens"], extract_lane_usage_cost({"verdict": "pass", "modelUsage": {"m1": {"inputTokens": 40, "outputTokens": 10, "costUSD": 0.01}}})[0]["reviewer_usd"]), (150, 0.01))  # type: ignore[index]
        usage2, buckets2 = extract_lane_usage_cost({"verdict": "pass", "cost": {"builder_usd": 0.5, "reviewer_usd": 0.03}})
        self.assertEqual((usage2["reviewer_usd"], buckets2), (0.03, {"builder_usd": 0.5, "reviewer_usd": 0.03, "ci_infra_usd": None, "total_usd": 0.53}))  # type: ignore[index]
        for bad_res in ({"verdict": "pass", "cost": {"reviewer_usd": -0.01}}, {"verdict": "pass", "usage_metrics": {"reviewer_usd": 0.02}, "cost": {"reviewer_usd": 0.05}}, {"verdict": "pass", "cost": {"reviewer_usd": 0.02, "cost_usd": 0.05}}, {"verdict": "pass", "cost_usd": 0.02, "usage": {"nested": {"cost_usd": 0.05}}}):
            with self.assertRaises(ValueError):
                extract_lane_usage_cost(bad_res)

    def test_p0_p1_recall_and_calibration_parity_gate_boundaries(self) -> None:
        def _vm(p0_tp: int, p0_tot: int, ctrl_fp: int, ctrl_tot: int, *, p0_rec: float | None = None, ctrl_fpr: float | None = None) -> VendorCalibrationMetrics:
            rec = (round(p0_tp / p0_tot, 6) if p0_tot else None) if p0_rec is None else p0_rec
            fpr = (round(ctrl_fp / ctrl_tot, 6) if ctrl_tot else None) if ctrl_fpr is None else ctrl_fpr
            return VendorCalibrationMetrics("claude", 51, 36, ctrl_tot, 36, p0_tp, max(0, 36 - p0_tp), ctrl_fp, ctrl_fp, rec, (0.62, 0.88), 1.0, fpr, 1.0, 0.0, 0.0, ctrl_fp, rec, p0_tot, p0_tp)

        self.assertTrue(calibration_parity_passed(_vm(80, 100, 49, 1000)))
        self.assertTrue(calibration_parity_passed(_vm(80, 100, 0, 15)))
        self.assertFalse(calibration_parity_passed(_vm(79, 100, 0, 15)))
        self.assertFalse(calibration_parity_passed(_vm(80, 100, 5, 100)))
        self.assertFalse(calibration_parity_passed(_vm(100, 100, 5, 100)))
        self.assertFalse(calibration_parity_passed(_vm(0, 0, 0, 15)))
        self.assertFalse(calibration_parity_passed(_vm(100, 100, 0, 0)))
        # Unrounded Fraction comparison avoids rounding-boundary errors (round(3999998/5000000,6)==0.8; round(999999/20000000,6)==0.05).
        self.assertFalse(calibration_parity_passed(_vm(3_999_998, 5_000_000, 0, 15)))
        self.assertTrue(calibration_parity_passed(_vm(80, 100, 999_999, 20_000_000)))
        self.assertFalse(calibration_parity_passed(_vm(80, 100, 1_000_001, 20_000_000)))
        self.assertFalse(calibration_parity_passed(_vm(0, 0, 0, 15, p0_rec=0.90)))
        omitted_ctrl_fp = VendorCalibrationMetrics("claude", 30, 10, 20, 10, 9, 1, 0, 0, 0.9, (0.6, 0.98), 1.0, 0.10, 1.0, 0.0, 0.0, p0_p1_recall=0.9, p0_p1_defects=10, p0_p1_true_positives=9)
        self.assertFalse(calibration_parity_passed(omitted_ctrl_fp))
        with self.assertRaises(ValueError):
            calibration_parity_passed(_vm(9, 10, 0, 20, ctrl_fpr=0.10))
        with self.assertRaises(ValueError):
            calibration_parity_passed(_vm(9, 10, 0, 20, p0_rec=0.50))
        self.assertTrue(calibration_parity_passed(_vm(79, 100, 5, 100), min_p0p1_recall=0.75, max_clean_control_fpr=0.10))
        self.assertTrue(calibration_parity_passed(_vm(80, 100, 0, 15), expected_cases=51))
        self.assertFalse(calibration_parity_passed(_vm(80, 100, 0, 15), expected_cases=52))
        for bad_kw in ({"min_p0p1_recall": True}, {"min_p0p1_recall": -0.1}, {"min_p0p1_recall": 1.1}, {"min_p0p1_recall": float("nan")}, {"max_clean_control_fpr": False}, {"max_clean_control_fpr": float("inf")}, {"expected_cases": 0}, {"expected_cases": True}):
            with self.assertRaises(ValueError):
                calibration_parity_passed(_vm(85, 100, 0, 15), **bad_kw)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            calibration_parity_passed({"p0_p1_recall": 1.0, "clean_control_fpr": 0.0})  # type: ignore[arg-type]

        cases = default_seeded_benchmark_cases()
        p0p1_cases = [c for c in cases if not c.clean_control and c.defects[0].expected_severity in {"P0", "P1"}]
        other_cases = [c for c in cases if c not in p0p1_cases]
        runs_pass = [
            *(VendorRunInput("codex", c.case_id, "BLOCKED", [_f(c.defects[0].file_path, c.defects[0].line_start, c.defects[0].expected_severity)]) for c in p0p1_cases[:28]),
            *(VendorRunInput("codex", c.case_id, "PASS", ()) for c in (*p0p1_cases[28:], *other_cases)),
        ]
        vm_pass = evaluate_calibration_benchmark(cases, runs_pass).vendors[0]
        self.assertEqual((vm_pass.p0_p1_defects, vm_pass.p0_p1_true_positives, vm_pass.p0_p1_recall, vm_pass.clean_control_fpr), (35, 28, 0.8, 0.0))
        self.assertTrue(calibration_parity_passed(vm_pass))
        runs_low_rec = [
            *(VendorRunInput("codex", c.case_id, "BLOCKED", [_f(c.defects[0].file_path, c.defects[0].line_start, c.defects[0].expected_severity)]) for c in p0p1_cases[:27]),
            *(VendorRunInput("codex", c.case_id, "PASS", ()) for c in (*p0p1_cases[27:], *other_cases)),
        ]
        self.assertFalse(calibration_parity_passed(evaluate_calibration_benchmark(cases, runs_low_rec).vendors[0]))
        runs_high_fpr = [
            *(VendorRunInput("codex", c.case_id, "BLOCKED", [_f(c.defects[0].file_path, c.defects[0].line_start, c.defects[0].expected_severity)]) for c in p0p1_cases),
            *(VendorRunInput("codex", c.case_id, "BLOCKED" if c.case_id == "case-clean-control-07" else "PASS", ()) for c in other_cases),
        ]
        self.assertFalse(calibration_parity_passed(evaluate_calibration_benchmark(cases, runs_high_fpr).vendors[0]))
        pair = (cases[0], cases[6])
        d0 = cases[0].defects[0]
        advisory_p3 = evaluate_calibration_benchmark(pair, [VendorRunInput("codex", cases[0].case_id, "BLOCKED", [_f(d0.file_path, d0.line_start, "P3", "Advisory only")]), VendorRunInput("codex", cases[6].case_id, "PASS", ())]).vendors[0]
        pass_verdict = evaluate_calibration_benchmark(pair, [VendorRunInput("codex", cases[0].case_id, "PASS", [_f(d0.file_path, d0.line_start, "P0", "Non-blocking verdict")]), VendorRunInput("codex", cases[6].case_id, "PASS", ())]).vendors[0]
        self.assertEqual((advisory_p3.p0_p1_true_positives, advisory_p3.p0_p1_recall, calibration_parity_passed(advisory_p3)), (0, 0.0, False))
        self.assertEqual((pass_verdict.p0_p1_true_positives, pass_verdict.p0_p1_recall, calibration_parity_passed(pass_verdict)), (0, 0.0, False))
        # Closer advisory P3 must not displace a nearby blocking finding on the same P0/P1 defect.
        co_located = evaluate_calibration_benchmark(
            pair,
            [VendorRunInput("codex", cases[0].case_id, "BLOCKED", [_f(d0.file_path, d0.line_start, "P3", "Advisory nit"), _f(d0.file_path, d0.line_end + 1, "P1", "Blocking catch")]), VendorRunInput("codex", cases[6].case_id, "PASS", ())],
        ).vendors[0]
        self.assertEqual((co_located.p0_p1_true_positives, co_located.p0_p1_recall, calibration_parity_passed(co_located)), (1, 1.0, True))


if __name__ == "__main__":
    unittest.main()
