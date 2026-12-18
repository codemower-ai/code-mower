"""Offline unit tests for calibration suite, cost attribution, drift, and `replay --benchmark` (#1178)."""
from __future__ import annotations
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import ast, json, math, os, re, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock
from code_mower import calibration_benchmark as cb, calibration_suite as cs, cli, preflight, replay
from code_mower.seeded_corpus_controls import CONTROLS_SEEDED_DIFFS
from code_mower.seeded_corpus_p0p1 import P0P1_SEEDED_DIFFS, format_unified_diff
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
def _parse_added_diff_lines(diff_text: str) -> dict[str, set[int]]:
    added: dict[str, set[int]] = {}
    cur_file: str | None = None
    lines = diff_text.splitlines()
    idx = 0
    while idx < len(lines):
        ln = lines[idx]
        if ln.startswith("+++ b/"):
            cur_file = ln[6:]
            added.setdefault(cur_file, set())
            idx += 1
            continue
        m = _HUNK_RE.match(ln)
        if m and cur_file is not None:
            exp_old = int(m.group(2)) if m.group(2) is not None else 1
            exp_new = int(m.group(4)) if m.group(4) is not None else 1
            new_ln, seen_old, seen_new = int(m.group(3)), 0, 0
            idx += 1
            while idx < len(lines) and (seen_old < exp_old or seen_new < exp_new):
                h = lines[idx]
                if h.startswith("+"):
                    added[cur_file].add(new_ln)
                    new_ln += 1
                    seen_new += 1
                elif h.startswith("-"):
                    seen_old += 1
                elif h.startswith(" "):
                    new_ln += 1
                    seen_old += 1
                    seen_new += 1
                else:
                    raise AssertionError(f"unexpected hunk line {h!r} in {cur_file}")
                idx += 1
            if (seen_old, seen_new) != (exp_old, exp_new):
                raise AssertionError(f"hunk line count mismatch for {cur_file}: got {(seen_old, seen_new)}, expected {(exp_old, exp_new)}")
            continue
        idx += 1
    return added
def _run_replay(argv: list[str], *, runner=None) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        return replay.main(argv, runner=runner), out.getvalue(), err.getvalue()
def _f(file: str, line: int, sev: str, title: str = "Seeded finding") -> dict[str, object]: return {"file": file, "line": line, "severity": sev, "title": title}
class CalibrationSuiteTests(unittest.TestCase):
    def test_seeded_suite_catalog_and_spoiler_free_diffs(self) -> None:
        cases = cs.default_seeded_suite_cases()
        cat = cs.build_suite_catalog(cases)
        self.assertEqual((cat["schema"], cat["cases_total"], cat["defective_cases_total"], cat["clean_control_cases_total"], set(cat["defect_classes"]), all(c["has_seeded_diff"] for c in cat["cases"])), (cs.SUITE_CATALOG_SCHEMA, 51, 36, 15, set(cb.DEFECT_CLASSES), True))
        self.assertEqual(set(cs.SEEDED_CASE_DIFFS), {c.case_id for c in cases})
        self.assertTrue("cap < 1" in cs.SEEDED_CASE_DIFFS["case-clean-control-07"] and "read-only rootfs" in cs.SEEDED_CASE_DIFFS["case-readonly-container-03"])
        spoilers = (*cb.DEFECT_CLASSES, "clean-control", "seeded-defect", "benchmark", "bug:", "todo:", "vulnerable")
        for case in cases:
            diff = cs.SEEDED_CASE_DIFFS[case.case_id]
            self.assertFalse(any(tok in diff.lower() for tok in spoilers), case.case_id)
            valid = preflight.antigravity_cli_audit_pr._reviewed_diff_valid_lines(diff)
            self.assertTrue(all(d.line_start in valid.get(d.file_path, ()) for d in case.defects))

    def test_seeded_case_diffs_align_ground_truth_to_exact_added_lines(self) -> None:
        cases = cs.default_seeded_suite_cases()
        for case in cases:
            diff = cs.SEEDED_CASE_DIFFS[case.case_id]
            added = _parse_added_diff_lines(diff)
            valid = preflight.antigravity_cli_audit_pr._reviewed_diff_valid_lines(diff)
            self.assertTrue(added, case.case_id)
            for defect in case.defects:
                self.assertIn(defect.file_path, added, case.case_id)
                self.assertIn(defect.line_start, added[defect.file_path], case.case_id)
                if case.case_id in P0P1_SEEDED_DIFFS or case.case_id in CONTROLS_SEEDED_DIFFS:
                    for line_no in range(defect.line_start, defect.line_end + 1):
                        self.assertIn(line_no, added[defect.file_path], f"{case.case_id}:{line_no}")
                        self.assertIn(line_no, valid.get(defect.file_path, ()), f"{case.case_id}:{line_no}")
            if case.clean_control:
                src = "\n".join(ln[1:] for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
                ast.parse(src, filename=case.case_id)
        self.assertRaises(ValueError, format_unified_diff, "app/a.py", 1, 1, ())
        self.assertRaises(ValueError, format_unified_diff, "app/a.py", 1, 1, ("no-prefix",))
    def test_4_bucket_cost_attribution_and_unit_consistency(self) -> None:
        empty = cs.summarize_cost_attribution((), expected_records=4)
        self.assertEqual((empty["unit"], empty["records_total"], empty["builder_usd"], empty["reviewer_usd"], empty["ci_infra_usd"], empty["measured_total_usd"], empty["unmeasured_count"], empty["coverage_ratio"]), ("per_run", 4, None, None, None, None, 12, 0.0))
        z, p = cs.summarize_cost_attribution([cs.CostAttributionRecord("pr-1", 0.0, 0.0, 0.0)], unit="per_case"), cs.summarize_cost_attribution([cs.CostAttributionRecord("pr-1", 1.25, 0.40, 0.05), cs.CostAttributionRecord("pr-2", 0.75, None, 0.10)], expected_records=2)
        self.assertEqual((z["unit"], z["measured_total_usd"], z["unmeasured_count"], p["builder_usd"], p["reviewer_usd"], p["ci_infra_usd"], p["unmeasured_count"], p["coverage_ratio"]), ("per_case", 0.0, 0, 2.0, 0.4, 0.15, 1, round(5 / 6, 6)))
        for bad in (-0.01, True, float("nan"), float("inf"), "1.0"):
            self.assertRaises(ValueError, cs.CostAttributionRecord, "pr-bad", bad)
        self.assertRaises(ValueError, cs.summarize_cost_attribution, [cs.CostAttributionRecord("pr-1", 1.0), cs.CostAttributionRecord("pr-1", 2.0)])
    def test_controls_drift_invalidation_suite_digest_and_rendering(self) -> None:
        all_cases = cs.default_seeded_suite_cases()
        cases = (all_cases[0], all_cases[1], all_cases[2], all_cases[6])
        d0, d1, d2 = cases[0].defects[0], cases[1].defects[0], cases[2].defects[0]
        runs = [
            cb.VendorRunInput("claude", cases[0].case_id, "BLOCKED", (_f(d0.file_path, d0.line_start, "P0"),)), cb.VendorRunInput("claude", cases[1].case_id, "BLOCKED", (_f(d1.file_path, d1.line_start, "P0"),)),
            cb.VendorRunInput("claude", cases[2].case_id, "PASS", ()), cb.VendorRunInput("claude", cases[3].case_id, "PASS", ()),
            cb.VendorRunInput("codex", cases[0].case_id, "BLOCKED", (_f(d0.file_path, d0.line_start, "P0"),)), cb.VendorRunInput("codex", cases[1].case_id, "PASS", ()),
            cb.VendorRunInput("codex", cases[2].case_id, "BLOCKED", (_f(d2.file_path, d2.line_start, "P1"),)), cb.VendorRunInput("codex", cases[3].case_id, "PASS", ()),
            cb.VendorRunInput("silent", cases[0].case_id, "PASS", ()), cb.VendorRunInput("silent", cases[3].case_id, "PASS", ()),
            cb.VendorRunInput("noisy", cases[0].case_id, "BLOCKED", (_f(d0.file_path, d0.line_start, "P0"),)), cb.VendorRunInput("noisy", cases[3].case_id, "BLOCKED", (_f("src/clean.py", 12, "P1", "FP"),)),
        ]
        prov = [cs.VendorProvenance("claude", "claude-v2", "1.15.0"), cs.VendorProvenance("codex", "gpt-5.4", "1.15.0"), cs.VendorProvenance("silent", "silent-v1", "1.15.0")]
        base = [cs.VendorBaseline("claude", "claude-v1", "1.15.0", 0.90, 0.0), cs.VendorBaseline("codex", "gpt-5.4", "1.15.0", 0.80, 0.0), cs.VendorBaseline("silent", "silent-v1", "1.15.0", 0.50, 0.0)]
        sc = cs.evaluate_calibration_suite(cases, runs, provenance=prov, baseline=base, repo_label="owner/repo")
        dv = {d["vendor_id"]: d for d in sc.drift["vendors"]}
        self.assertEqual((dv["claude"]["status"], "model_changed" in dv["claude"]["reasons"], "recall_drop" in dv["claude"]["reasons"], dv["codex"]["status"], "recall_drop" in dv["codex"]["reasons"]), ("invalidated", True, True, "drift_detected", True))
        self.assertEqual((dv["silent"]["status"], "partial_suite_coverage" in dv["silent"]["reasons"], dv["silent"]["recall_delta"], "silent_reviewer_control_failed" in dv["silent"]["reasons"], dv["noisy"]["status"], "noisy_reviewer_control_failed" in dv["noisy"]["reasons"]), ("invalidated", True, None, True, "invalidated", True))
        raw = sc.to_json()
        parsed = json.loads(raw)
        self.assertEqual((parsed["schema"], parsed["metadata_only"], parsed["cost_attribution"]["builder_usd"], parsed["cost_attribution"]["records_total"], parsed["parity"]["all_passed"], parsed["parity"]["vendors"]["claude"], parsed["parity"]["vendors"]["noisy"]), (cs.SCORECARD_SCHEMA, True, None, 12, False, False, False))
        md_sc, txt_sc = cs.render_scorecard(sc, markdown=True), cs.render_scorecard(sc)
        self.assertTrue(d0.file_path not in raw and "Seeded finding" not in raw and "unmeasured (0/12)" in md_sc and "$0.0000" not in md_sc and "P0/P1 Recall" in md_sc and "Parity" in md_sc and "Calibration Scorecard [owner/repo]" in txt_sc and "p0_p1_recall=" in txt_sc and "parity=" in txt_sc)
        self.assertRaises(ValueError, cs.parse_baseline_payload, parsed)
        self.assertRaises(ValueError, cs.evaluate_calibration_suite, cases, runs, execution={"attempted": 12, "succeeded": 12, "errored": 0, "incomplete": 0, "cases_attempted": 4, "secret_trace": "leak"})
        no_ctrl = cs.evaluate_calibration_suite((cases[0],), [cb.VendorRunInput("claude", cases[0].case_id, "BLOCKED", (_f(d0.file_path, d0.line_start, "P0"),))], provenance=[cs.VendorProvenance("claude", "m1", "1.15")])
        self.assertEqual((no_ctrl.drift["vendors"][0]["status"], "missing_controls" in no_ctrl.drift["vendors"][0]["reasons"]), ("uncalibrated", True))
        zero_thr = cs.evaluate_calibration_suite((cases[0], cases[3]), [cb.VendorRunInput("claude", cases[0].case_id, "BLOCKED", (_f(d0.file_path, d0.line_start, "P0"),)), cb.VendorRunInput("claude", cases[3].case_id, "PASS", ())], provenance=[cs.VendorProvenance("claude", "m1", "1.15")], baseline=[cs.VendorBaseline("claude", "m1", "1.15", 1.0, 0.0)], recall_drop_threshold=0.0, fpr_spike_threshold=0.0)
        reloaded, fp = cs.parse_baseline_payload(json.loads(zero_thr.to_json()))
        self.assertRaises(ValueError, cs.parse_baseline_payload, {**json.loads(zero_thr.to_json()), "drift": {"vendors": [{"vendor_id": "claude", "reasons": [["bad"]]}]}})
        alt = (cb.BenchmarkCase(cases[0].case_id, cases[0].title, (cb.DefectGroundTruth(cases[0].case_id, d0.defect_class, d0.file_path, d0.line_start + 1, d0.line_end + 1, d0.expected_severity, d0.spoiler_free_summary),), False), cases[3])
        self.assertEqual(zero_thr.drift["vendors"][0]["status"], "calibrated")
        self.assertRaises(ValueError, cs.evaluate_calibration_suite, alt, [cb.VendorRunInput("claude", cases[0].case_id, "PASS", ()), cb.VendorRunInput("claude", cases[3].case_id, "PASS", ())], provenance=[cs.VendorProvenance("claude", "m1", "1.15")], baseline=reloaded, baseline_fingerprint=fp)
        # Parity fails closed on partial suite coverage and failed/incomplete reviewer lanes.
        partial_sc = cs.evaluate_calibration_suite(cases, [cb.VendorRunInput("claude", cases[0].case_id, "BLOCKED", (_f(d0.file_path, d0.line_start, "P0"),)), cb.VendorRunInput("claude", cases[3].case_id, "PASS", ())])
        self.assertEqual((partial_sc.to_dict()["parity"]["all_passed"], partial_sc.to_dict()["parity"]["vendors"]["claude"], "parity=fail" in cs.render_scorecard(partial_sc)), (False, False, True))
        pair_cases = (cases[0], cases[3])
        failed_lane_sc = cs.evaluate_calibration_suite(
            pair_cases,
            [cb.VendorRunInput("claude", cases[0].case_id, "BLOCKED", (_f(d0.file_path, d0.line_start, "P0"),)), cb.VendorRunInput("claude", cases[3].case_id, "PASS", ())],
            execution={"attempted": 4, "succeeded": 2, "errored": 2, "incomplete": 0, "cases_attempted": 2, "by_vendor": {"claude": {"attempted": 2, "succeeded": 2, "errored": 0, "incomplete": 0}, "codex": {"attempted": 2, "succeeded": 0, "errored": 2, "incomplete": 0}}},
        )
        self.assertEqual(failed_lane_sc.to_dict()["parity"]["vendors"], {"claude": True, "codex": False})
        self.assertFalse(failed_lane_sc.to_dict()["parity"]["all_passed"])
        failed_md, failed_txt = cs.render_scorecard(failed_lane_sc, markdown=True), cs.render_scorecard(failed_lane_sc)
        self.assertIn("| `codex` | `unknown` | n/a | n/a | n/a | n/a | n/a / n/a / n/a | `fail` | `drift_detected` |", failed_md)
        self.assertIn("- codex [drift_detected]: recall=n/a, p0_p1_recall=n/a, precision=n/a, clean_fpr=n/a, parity=fail", failed_txt)
    def test_load_results_formats_replay_artifacts_and_fail_closed_validation(self) -> None:
        cases = cs.default_seeded_suite_cases()
        d0, sha256_id = cases[0].defects[0], "a" * 64
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            single_p, jsonl_p, rep_p = t / "one.jsonl", t / "runs.jsonl", t / "replay.json"
            single_p.write_text(json.dumps({"vendor_id": "claude", "case_id": sha256_id, "verdict": "PASS", "findings": []}), encoding="utf-8")
            self.assertEqual(cs.load_results_file(single_p)["runs"][0].case_id, sha256_id)
            jsonl_p.write_text("\n".join([json.dumps({"vendor_id": "claude", "case_id": cases[0].case_id, "verdict": "BLOCKED", "findings": [_f(d0.file_path, d0.line_start, "P0")], "model": "c-4", "harness_version": "1.15", "cost": {"builder_usd": 1.0, "reviewer_usd": 0.25}}), json.dumps({"vendor_id": "codex", "case_id": cases[0].case_id, "verdict": "PASS", "findings": [], "model": "x-5", "harness_version": "1.15"})]), encoding="utf-8")
            loaded = cs.load_results_file(jsonl_p)
            sc = cs.evaluate_calibration_suite(cases, loaded["runs"], cost_records=loaded["costs"], cost_unit=loaded["cost_unit"], provenance=loaded["provenance"])
            self.assertEqual((sc.cost_attribution["unit"], sc.cost_attribution["records_total"], sc.cost_attribution["unmeasured_count"], sc.cost_attribution["ci_infra_usd"], sc.drift["vendors"][0]["status"]), ("per_run", 2, 4, None, "uncalibrated"))
            rep_p.write_text(json.dumps({"schema": "code_mower.replayReport.v1", "commits": [{"sha": "a" * 40, "case_id": cases[0].case_id, "status": "ok", "lanes": [{"lane": "claude", "status": "ok", "verdict": "blocked", "findings": [{**_f(d0.file_path, d0.line_start, "P0"), "detail": "extra"}]}, {"lane": "codex", "status": "error", "verdict": "pass", "findings": []}]}]}), encoding="utf-8")
            rep_l = cs.load_results_file(rep_p)
            self.assertEqual((len(rep_l["runs"]), rep_l["execution"]["errored"], rep_l["execution"]["by_vendor"]["codex"]["errored"]), (1, 1, 1))
            for name, body in (
                ("conflict.json", {"runs": [{"vendor_id": "claude", "case_id": cases[0].case_id, "verdict": "PASS", "findings": [], "model": "m1"}, {"vendor_id": "claude", "case_id": cases[6].case_id, "verdict": "PASS", "findings": [], "model": "m2"}]}),
                ("missing_f.json", [{"vendor_id": "claude", "case_id": cases[0].case_id, "verdict": "PASS"}]),
                ("bad_key.json", [{"vendor_id": "claude", "case_id": cases[0].case_id, "verdict": "BLOCKED", "findings": [{**_f(d0.file_path, d0.line_start, "P0"), "raw_code": "nope"}]}]),
                ("both_costs.json", {"runs": [{"vendor_id": "claude", "case_id": cases[0].case_id, "verdict": "PASS", "findings": [], "cost": {"builder_usd": 1.0}}], "costs": [{"case_id": cases[0].case_id, "builder_usd": 1.0}]}),
                ("trunc.json", {"schema": "code_mower.replayReport.v1", "commits": [{"sha": "b" * 40, "case_id": cases[0].case_id, "lanes": [{"lane": "claude", "status": "ok", "verdict": "blocked", "findings_truncated": True, "findings": []}]}]}),
                ("empty_rep.json", {"schema": "code_mower.replayReport.v1", "commits": [{"sha": "c" * 40, "status": "planned", "lanes": []}]}),
                ("empty_runs.json", {"runs": []}),
            ):
                (t / name).write_text(json.dumps(body), encoding="utf-8")
                self.assertRaises(ValueError, cs.load_results_file, t / name)
            for bad_c, bad_u in ((cases[6].case_id, "per_case"), (f"claude:{cases[6].case_id}", "per_run")):
                self.assertRaises(ValueError, cs.evaluate_calibration_suite, cases, loaded["runs"], cost_records=[cs.CostAttributionRecord(bad_c, 1.0)], cost_unit=bad_u)
            att_sc = cs.evaluate_calibration_suite(cases, rep_l["runs"], cost_records=[cs.CostAttributionRecord(f"codex:{cases[0].case_id}", 0.5)], execution=rep_l["execution"], attempted_run_ids=rep_l["attempted_run_ids"])
            self.assertEqual((att_sc.cost_attribution["records_total"], att_sc.cost_attribution["builder_usd"], att_sc.cost_attribution["unmeasured_count"]), (2, 0.5, 5))
            for bad_ex, bad_att in (({**rep_l["execution"], "cases_attempted": 8}, None), ({**rep_l["execution"], "by_vendor": {}}, rep_l["attempted_run_ids"]), (None, rep_l["attempted_run_ids"])):
                self.assertRaises(ValueError, cs.evaluate_calibration_suite, cases, rep_l["runs"], execution=bad_ex, attempted_run_ids=bad_att)
            os.symlink(jsonl_p, t / "link.json")
            self.assertRaises(ValueError, cs.load_results_file, t / "link.json")
    def test_replay_cli_benchmark_catalog_offline_live_and_backward_compat(self) -> None:
        cases, d0 = cs.default_seeded_suite_cases(), cs.default_seeded_suite_cases()[0].defects[0]
        rc_cat, out_cat, err_cat = _run_replay(["--benchmark", "--json"])
        out_top = StringIO()
        with redirect_stdout(out_top):
            rc_top = cli.main(["replay", "--benchmark", "--list", "--markdown"])
        self.assertEqual((rc_cat, err_cat, json.loads(out_cat)["schema"], json.loads(out_cat)["cases_total"], rc_top, "case-deadlock-01" in out_top.getvalue()), (0, "", cs.SUITE_CATALOG_SCHEMA, 51, 0, True))
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            res_p, base_p, custom_p, bad_base_p, stub = t / "res.json", t / "base.json", t / "custom.json", t / "bad_base.json", t / "stub.py"
            res_p.write_text(json.dumps({"repo": "owner/demo", "cases": [{"case_id": cases[0].case_id, "title": "T", "defects": [{"defect_class": d0.defect_class, "file_path": d0.file_path, "line_start": d0.line_start, "line_end": d0.line_end, "expected_severity": d0.expected_severity}]}, {"case_id": cases[6].case_id, "title": "C", "defects": [], "clean_control": True}], "runs": [{"vendor_id": "claude", "case_id": cases[0].case_id, "verdict": "BLOCKED", "findings": [_f(d0.file_path, d0.line_start, "P0")], "model": "claude-v1", "harness_version": "1.15.0"}, {"vendor_id": "claude", "case_id": cases[6].case_id, "verdict": "PASS", "findings": [], "model": "claude-v1", "harness_version": "1.15.0"}], "costs": [{"case_id": cases[0].case_id, "builder_usd": 0.5, "reviewer_usd": 0.1, "ci_infra_usd": 0.02}]}), encoding="utf-8")
            base_p.write_text(json.dumps({"vendors": [{"vendor_id": "claude", "model": "claude-v1", "harness_version": "1.15.0", "recall": 1.0, "clean_control_fpr": 0.0}]}), encoding="utf-8")
            custom_p.write_text(json.dumps([{"case_id": cases[0].case_id, "title": "Custom", "defects": [], "clean_control": True}]), encoding="utf-8")
            rc_ev, out_ev, _ = _run_replay(["--benchmark", "--results-file", str(res_p), "--baseline", str(base_p), "--json"])
            sc_data = json.loads(out_ev)
            self.assertEqual((rc_ev, sc_data["schema"], sc_data["repo"], sc_data["vendors"][0]["recall"], sc_data["vendors"][0]["p0_p1_recall"], sc_data["parity"]["all_passed"], sc_data["drift"]["vendors"][0]["status"], sc_data["cost_attribution"]["unit"], sc_data["cost_attribution"]["unmeasured_count"]), (0, cs.SCORECARD_SCHEMA, "owner/demo", 1.0, 1.0, True, "calibrated", "per_case", 3))
            bad_base_p.write_text(out_ev, encoding="utf-8")
            rc_pre, out_pre, _ = _run_replay(["--benchmark", "--live", "--baseline", str(bad_base_p), "--json"], runner=lambda _r: (_ for _ in ()).throw(AssertionError("must not invoke runner")))
            rc_md, out_md, _ = _run_replay(["--benchmark", "--results-file", str(res_p), "--markdown"])
            rc_cl, out_cl, _ = _run_replay(["--benchmark", "--live", "--cases-file", str(custom_p), "--json"], runner=lambda _r: {"verdict": "pass", "findings": []})
            self.assertEqual((rc_pre, json.loads(out_pre)["error_code"], rc_md, "# Calibration Scorecard — `owner/demo`" in out_md, rc_cl, json.loads(out_cl)["error_code"]), (replay.EXIT_ERROR, "INVALID_BENCHMARK_INPUT", 0, True, replay.EXIT_ERROR, "INVALID_BENCHMARK_INPUT"))
            stub.write_text(f"#!{sys.executable}\nimport json, sys\na = sys.argv[1:]\nassert '--model' in a and a[a.index('--model') + 1] == 'claude-v1'\nprint(json.dumps({{'structured_output': {{'schema': 'codeMower.codexAudit.v1', 'verdict': 'pass', 'summary': 'ok', 'findings': []}}}}))\n", encoding="utf-8")
            stub.chmod(0o700)
            with mock.patch.dict(os.environ, {"CLAUDE_CLI_PATH": str(stub)}):
                req = preflight.PreflightLaneRequest("claude", "0" * 40, "0" * 40, "1" * 40, cs.SEEDED_CASE_DIFFS["case-clean-control-07"], {"files": 1, "diff_bytes": 10}, "review", t, 10)
                self.assertEqual(replay.default_replay_lane_runner(req, model="claude-v1")["verdict"], "pass")
            with mock.patch.object(replay, "_run_antigravity_replay_subprocess", return_value={"verdict": "pass", "findings": []}) as agy_m:
                req_a = preflight.PreflightLaneRequest("antigravity", "0" * 40, "0" * 40, "1" * 40, cs.SEEDED_CASE_DIFFS["case-clean-control-07"], {"files": 1, "diff_bytes": 10}, "review", t, 10)
                self.assertEqual((replay.default_replay_lane_runner(req_a, model="gemini-3-pro")["verdict"], agy_m.call_args.kwargs["model_override"]), ("pass", "gemini-3-pro"))
        seen: list[str] = []
        def fake_runner(req: preflight.PreflightLaneRequest) -> dict:
            seen.append(req.prompt)
            if "src/worker/cache_writer.py" in req.diff_text and req.lane == "codex":
                raise RuntimeError("transient lane failure")
            if "src/runtime/lock_pool.py" in req.diff_text and req.lane == "codex":
                return {"verdict": "blocked", "findings": [_f("src/runtime/lock_pool.py", 40, "P0", "Out-of-diff line")]}
            return {"verdict": "blocked", "findings": [_f("src/runtime/lock_pool.py", 42, "P0", "Inverted lock order")] * 2} if ("src/runtime/lock_pool.py" in req.diff_text and req.lane == "claude") else {"verdict": "pass", "findings": []}
        rc_live, out_live, _ = _run_replay(["--benchmark", "--live", "--lanes", "claude,codex", "--model", "claude=claude-v1,codex=gpt-5.4", "--harness-version", "1.15.0", "--json"], runner=fake_runner)
        live = json.loads(out_live)
        live_dv = {d["vendor_id"]: d for d in live["drift"]["vendors"]}
        self.assertEqual((rc_live, len(seen), live["vendors"][0]["true_positives"], live["vendors"][0]["false_positives"], live["vendors"][1]["true_positives"], live["execution"]["errored"], live["cost_attribution"]["records_total"], live_dv["claude"]["model"], live_dv["codex"]["status"], "incomplete_execution" in live_dv["codex"]["reasons"]), (0, 102, 1, 1, 0, 2, 102, "claude-v1", "drift_detected", True))
        self.assertTrue(all("case-deadlock-01" not in p and "bundle_leak" not in p for p in seen) and math.isfinite(live["vendors"][0]["recall"]))
        rc_fail, out_fail, _ = _run_replay(["--benchmark", "--live", "--lanes", "claude", "--json"], runner=lambda _r: (_ for _ in ()).throw(RuntimeError("offline")))
        self.assertEqual((rc_fail, json.loads(out_fail)["vendors"], json.loads(out_fail)["execution"]["errored"]), (replay.EXIT_FAILED, [], 51))
        for bad in (["--benchmark", "--json", "--markdown"], ["--benchmark", "--list", "--live", "--json"], ["--results-file", "x.json", "--json"], ["--markdown", "--json"], ["--benchmark", "--model", "claude=m1", "--json"], ["--benchmark", "--live", "--lanes", "claude", "--model", "codex=m1", "--json"], ["--benchmark", "--live", "--lanes", "claude", "--model", "claude=--bad", "--json"]):
            rc_b, out_b, _ = _run_replay(bad)
            self.assertEqual((rc_b, json.loads(out_b)["error_code"]), (replay.EXIT_ERROR, "INVALID_ARGS"))

    def test_replay_report_and_seeded_benchmark_extract_real_reviewer_usd_and_scope_prompts(self) -> None:
        cases = cs.default_seeded_suite_cases()[:2]
        d0 = cases[0].defects[0]
        with tempfile.TemporaryDirectory() as tmp:
            rep_p = Path(tmp) / "replay_cost.json"
            rep_p.write_text(json.dumps({"schema": "code_mower.replayReport.v1", "commits": [{"sha": "a" * 40, "case_id": cases[0].case_id, "lanes": [{"lane": "claude", "status": "ok", "verdict": "blocked", "findings": [_f(d0.file_path, d0.line_start, "P0")], "usage_metrics": {"reviewer_usd": 0.035, "input_tokens": 500, "output_tokens": 100, "cached_input_tokens": None, "total_tokens": 600}, "cost": {"reviewer_usd": 0.035}}, {"lane": "codex", "status": "ok", "verdict": "pass", "findings": [], "usage_metrics": {"reviewer_usd": None, "input_tokens": 400, "output_tokens": 80, "cached_input_tokens": 100, "total_tokens": 480}}]}]}), encoding="utf-8")
            loaded = cs.load_results_file(rep_p)
            sc = cs.evaluate_calibration_suite(cases, loaded["runs"], cost_records=loaded["costs"], cost_unit=loaded["cost_unit"], execution=loaded["execution"], attempted_run_ids=loaded["attempted_run_ids"])
            self.assertEqual((sc.cost_attribution["reviewer_usd"], sc.cost_attribution["reviewer_measured_count"], sc.cost_attribution["measured_total_usd"], sc.cost_attribution["unmeasured_count"]), (0.035, 1, 0.035, 5))
            bad_p = Path(tmp) / "conflict_cost.json"
            bad_p.write_text(json.dumps({"schema": "code_mower.replayReport.v1", "commits": [{"sha": "a" * 40, "case_id": cases[0].case_id, "lanes": [{"lane": "claude", "status": "ok", "verdict": "pass", "findings": [], "cost": {"reviewer_usd": 0.02}, "usage_metrics": {"reviewer_usd": 0.05}}]}]}), encoding="utf-8")
            self.assertRaises(ValueError, cs.load_results_file, bad_p)
        prompts_by_lane: dict[str, str] = {}
        def cost_runner(req: preflight.PreflightLaneRequest) -> dict:
            prompts_by_lane[req.lane] = req.prompt
            if req.lane == "claude":
                return {"verdict": "pass", "findings": [], "usage_metrics": {"reviewer_usd": 0.025, "input_tokens": 300, "output_tokens": 50, "cached_input_tokens": None, "total_tokens": 350}}
            if req.lane == "codex":
                return {"verdict": "blocked", "summary": "INSUFFICIENT_CONTEXT: missing helper", "findings": [], "usage_metrics": {"reviewer_usd": None, "input_tokens": 200, "output_tokens": 40, "cached_input_tokens": 50, "total_tokens": 240}}
            return {"verdict": "pass", "findings": [], "cost": {"reviewer_usd": 0.0}}
        sc_live, live_stats = cs.run_seeded_benchmark(lanes=("claude", "codex", "antigravity"), runner=cost_runner, cases=cases, diffs_by_case={c.case_id: cs.SEEDED_CASE_DIFFS[c.case_id] for c in cases})
        self.assertIn("INSUFFICIENT_CONTEXT:", prompts_by_lane["antigravity"])
        self.assertNotIn("INSUFFICIENT_CONTEXT:", prompts_by_lane["codex"])
        self.assertNotIn("INSUFFICIENT_CONTEXT:", prompts_by_lane["claude"])
        self.assertEqual((live_stats["incomplete"], sc_live.cost_attribution["reviewer_usd"], sc_live.cost_attribution["reviewer_measured_count"], sc_live.cost_attribution["unmeasured_count"]), (0, 0.05, 4, 14))
