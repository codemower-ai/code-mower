"""Offline unit tests for calibration-earned auto-approve policy & evaluator (#1160)."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import unittest
from code_mower import auto_approve as aa, calibration_benchmark as cb, calibration_suite as cs

NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
FRESH = NOW - timedelta(days=5)

def _calibrated_scorecard(*, lanes: tuple[str, ...] = ("codex", "claude"), models: dict[str, str] | None = None, harness: str = "1.17.0", miss_defects: dict[str, int] | None = None, fp_controls: dict[str, int] | None = None, baseline: list[cs.VendorBaseline] | None = None, execution: dict[str, object] | None = None, repo_label: str = cs.DEFAULT_REPO_LABEL) -> cs.CalibrationScorecard:
    cases, md, fp, m_map, runs, prov = cs.default_seeded_suite_cases()[:8], miss_defects or {}, fp_controls or {}, models or {"codex": "gpt-5.4", "claude": "claude-sonnet-4"}, [], []
    for lane in lanes:
        m_left, f_left = md.get(lane, 0), fp.get(lane, 0)
        prov.append(cs.VendorProvenance(lane, m_map.get(lane), harness))
        for case in cases:
            if case.clean_control:
                f_left -= (hit := f_left > 0)
                runs.append(cb.VendorRunInput(lane, case.case_id, "BLOCKED" if hit else "PASS", ({"file": "src/clean.py", "line": 12, "severity": "P1", "title": "FP"},) if hit else ()))
            elif m_left > 0:
                m_left -= 1
                runs.append(cb.VendorRunInput(lane, case.case_id, "PASS", ()))
            else:
                d = case.defects[0]
                runs.append(cb.VendorRunInput(lane, case.case_id, "BLOCKED", ({"file": d.file_path, "line": d.line_start, "severity": d.expected_severity, "title": "Defect"},)))
    return cs.evaluate_calibration_suite(cases, runs, provenance=prov, baseline=baseline, execution=execution, repo_label=repo_label)

def _base_policy(**overrides: object) -> aa.AutoApprovePolicy:
    return aa.parse_auto_approve_policy({"enabled": True, "allowed_path_prefixes": ["docs/", "src/utils/"], "pinned_models": {"codex": "gpt-5.4", "claude_audit": "claude-sonnet-4"}, "pinned_harness_version": "1.17.0", **overrides})

def _eval(policy: aa.AutoApprovePolicy | None = None, **overrides: object) -> aa.AutoApproveDecision:
    return aa.evaluate_auto_approve_eligibility(_base_policy() if policy is None else policy, **{"changed_paths": ["docs/guide.md"], "diff_bytes": 1_200, "ci_passed": True, "builder": "antigravity", "peer_verdicts": [aa.PeerAuditVerdict("codex", "PASS", p3=2, model="gpt-5.4", harness_version="1.17.0")], "scorecard": _calibrated_scorecard(), "calibrated_at": FRESH, "now": NOW, **overrides})

class AutoApproveTests(unittest.TestCase):
    def test_defaults_parsing_and_protected_path_rejection(self) -> None:
        default = aa.parse_auto_approve_policy(None)
        self.assertEqual((default.enabled, default.allowed_path_prefixes, default.max_diff_bytes, default.max_changed_files, default.min_recall, default.max_fpr, default.max_calibration_age_days, default.require_ci_pass, default.forbid_test_deletions), (False, (), 20_000, 8, 0.80, 0.10, 30, True, True))
        self.assertEqual(default.to_dict()["enabled"], False)
        parsed = aa.parse_auto_approve_policy({"enabled": True, "allowed_path_prefixes": ["docs/", "docs/", "README.md"], "max_diff_bytes": "5000", "max_changed_files": "4", "min_recall": "0.8000004", "max_fpr": "0.0", "max_calibration_age_days": "14", "pinned_models": {"claude_audit": "claude-sonnet-4"}, "pinned_harness_version": "1.17.0"}, protected_paths=("docs/secret/",))
        self.assertEqual(aa.parse_auto_approve_policy(parsed.to_dict()), parsed)
        self.assertEqual((parsed.allowed_path_prefixes, parsed.max_diff_bytes, parsed.max_changed_files, parsed.min_recall, parsed.max_fpr, parsed.max_calibration_age_days, dict(parsed.pinned_models), parsed.protected_paths), (("docs/", "README.md"), 5000, 4, 0.8000004, 0.0, 14, {"claude": "claude-sonnet-4"}, ("docs/secret/",)))
        for bad in (
            "not-a-map", {"unknown": True}, {"enabled": "true"}, {"require_ci_pass": False}, {"forbid_test_deletions": False},
            {"max_diff_bytes": 0}, {"max_diff_bytes": True}, {"max_diff_bytes": aa.MAX_ALLOWED_DIFF_BYTES + 1},
            {"max_changed_files": 0}, {"max_calibration_age_days": 366}, {"min_recall": 0.0}, {"min_recall": 1.1}, {"min_recall": 10**400},
            {"min_recall": float("nan")}, {"max_fpr": -0.01}, {"allowed_path_prefixes": "docs/"}, {"allowed_path_prefixes": None},
            {"pinned_models": None}, {"pinned_models": {"claude": "m1", "claude_audit": "m2"}}, {"pinned_harness_version": None},
        ):
            self.assertRaises(ValueError, aa.parse_auto_approve_policy, bad)
        for forbidden in (".github/", ".github/workflows/", "code-mower.yml", "CODEOWNERS", "docs/CODEOWNERS", ".code-mower/", "auth/", "src/auth/", "security/", "migrations/", "migration/", "gate/", "src/code_mower/", "src/code_mower/auto_approve.py", "src/code_mower/audit_publication.py", "src/code_mower/templates/workflows/", "tools/", "tools/decisions.py", ".py", "../docs/"):
            self.assertRaises(ValueError, aa.parse_auto_approve_policy, {"enabled": True, "allowed_path_prefixes": [forbidden]})
        self.assertRaises(ValueError, aa.parse_auto_approve_policy, {"enabled": True, "allowed_path_prefixes": ["custom/secret/"]}, protected_paths=("custom/secret/",))
        self.assertRaises(ValueError, aa.parse_auto_approve_policy, {"enabled": True, "allowed_path_prefixes": ["docs/secrets/"]}, protected_paths=("secrets",))
        self.assertRaises(ValueError, aa.parse_auto_approve_policy, {}, protected_paths="custom/")

    def test_eligible_happy_paths_and_decision_invariants(self) -> None:
        dec = _eval()
        self.assertEqual((dec.eligible, dec.demoted, dec.reasons, dec.demotion_reasons, dec.block_reasons, dec.to_dict()["schema"]), (True, False, (), (), (), aa.DECISION_SCHEMA))
        sc_dict = {**_calibrated_scorecard(repo_label="owner/demo").to_dict(), "calibrated_at": FRESH.isoformat().replace("+00:00", "Z")}
        self.assertTrue(_eval(policy=_base_policy(allowed_path_prefixes=["docs/guide.md"]), changed_paths=["docs/guide.md"], repo="owner/demo", peer_verdicts=[{"lane": "codex", "vendor_id": "codex", "verdict": "PASS"}, {"lane": "claude_audit", "verdict": "PASS"}], scorecard=sc_dict, calibrated_at=None, active_models={"codex": "gpt-5.4", "claude": "claude-sonnet-4"}, active_harness_version="1.17.0", min_independent_peers=2).eligible)
        for bad_kw in ({"eligible": True, "demoted": True, "reasons": (), "summary": "x"}, {"eligible": True, "demoted": False, "reasons": ("a",), "summary": "x"}, {"eligible": False, "demoted": False, "reasons": (), "summary": "x"}, {"eligible": False, "demoted": True, "reasons": ("a",), "summary": "x", "block_reasons": ("a",)}, {"eligible": "yes", "demoted": False, "reasons": (), "summary": "x"}):
            self.assertRaises(ValueError, aa.AutoApproveDecision, **bad_kw)

    def test_default_off_paths_caps_ci_and_deletion_blocks(self) -> None:
        off = _eval(policy=aa.AutoApprovePolicy())
        self.assertEqual((off.eligible, off.demoted, off.reasons, off.block_reasons), (False, False, ("disabled_by_default",), ("disabled_by_default",)))
        self.assertRaises(TypeError, aa.evaluate_auto_approve_eligibility, {}, changed_paths=["docs/a.md"], diff_bytes=10, ci_passed=True, peer_verdicts=[], scorecard=None)
        self.assertRaises(ValueError, _eval, min_independent_peers=0)
        self.assertRaises(ValueError, _eval, min_independent_peers=True)
        broad = _base_policy(allowed_path_prefixes=["docs/", "src/"])
        for path in ("docs/CODEOWNERS", "src/code_mower/auto_approve.py", "src/code_mower/audit_publication.py", "src/code_mower/templates/workflows/code-mower-gate.yml.j2", "tools/audit_publication.py", "src/auth/login.py", "src/db/migrations/001.sql", "../escape.md"):
            d = _eval(policy=broad, changed_paths=[path])
            self.assertIn("protected_path_human_mandatory", d.block_reasons, path)
            self.assertFalse(d.eligible or d.demoted)
        persisted = aa.parse_auto_approve_policy({"enabled": True, "allowed_path_prefixes": ["docs/"], "pinned_models": {"codex": "gpt-5.4"}, "pinned_harness_version": "1.17.0"}, protected_paths=("docs/internal/", "secrets"))
        for p in ("docs/internal/a.md", "docs/secrets/token.md"):
            self.assertIn("protected_path_human_mandatory", _eval(policy=persisted, changed_paths=[p]).block_reasons)
        self.assertIn("protected_path_human_mandatory", _eval(policy=_base_policy(allowed_path_prefixes=["docs/internal/"]), changed_paths=["docs/internal/a.md"], repo_protected_paths=("docs/internal/",)).block_reasons)
        for bad_paths in (["docs_extra/guide.md"], ["DOCS/guide.md"], [], None, "docs/guide.md"):
            self.assertIn("path_not_opted_in", _eval(changed_paths=bad_paths).block_reasons)
        self.assertIn("path_not_opted_in", _eval(policy=aa.AutoApprovePolicy(enabled=True), changed_paths=["docs/guide.md"]).block_reasons)
        both = _eval(test_deletions_detected=True, deleted_paths=[".github/workflows/ci.yml"])
        self.assertTrue({"test_deletions_detected", "protected_path_human_mandatory"} <= set(both.block_reasons))
        # Fail closed on ANY deleted file (avoids brittle filename-heuristic bypasses like TestBar.java, *.cy.ts, t/01.t).
        for del_p in (["docs/tests/x.py"], ["docs/TestUser.java"], ["docs/login.cy.ts"], ["docs/t/01.t"], ["docs/latest.md"], ["../bad.py"], "docs/a.md"):
            self.assertIn("test_deletions_detected", _eval(deleted_paths=del_p).block_reasons, str(del_p))
        self.assertIn("too_many_files", _eval(policy=_base_policy(max_changed_files=2), changed_paths=["docs/1.md", "docs/2.md"], deleted_paths=["docs/3.md"]).block_reasons)
        for bad_bytes in (20_001, -1, True, None):
            self.assertIn("diff_too_large", _eval(diff_bytes=bad_bytes).block_reasons)
        for bad_ci in (False, "yes", None):
            self.assertIn("ci_not_passing", _eval(ci_passed=bad_ci).block_reasons)

    def test_peer_independence_self_approval_and_blocking_verdicts(self) -> None:
        self_d = _eval(builder="antigravity", peer_verdicts=[aa.PeerAuditVerdict("gemini", "PASS", model="g-3", harness_version="1.17.0")])
        self.assertTrue({"self_approval_forbidden", "missing_independent_pass"} <= set(self_d.block_reasons))
        self.assertIn("self_approval_forbidden", _eval(builder="cursor", peer_verdicts=[aa.PeerAuditVerdict("grok-build", "PASS", model="g", harness_version="1.17.0")]).block_reasons)
        self.assertIn("self_approval_forbidden", _eval(builder="antigravity", contributors=("claude",), peer_verdicts=[aa.PeerAuditVerdict("claude_audit", "PASS", model="claude-sonnet-4", harness_version="1.17.0")]).block_reasons)
        for bad_auth in ({"builder": None, "contributors": ()}, {"builder": None, "contributors": ("antigravity",)}, {"contributors": None}, {"builder": "claude[bot]"}, {"builder": "builder:codex"}, {"builder": "unknown-bot"}, {"builder": "antigravity", "contributors": ("mystery-bot",)}):
            self.assertIn("missing_independent_pass", _eval(**bad_auth).block_reasons)
        self.assertIn("missing_independent_pass", _eval(builder="codex", peer_verdicts=[aa.PeerAuditVerdict("antigravity", "PASS", model="g", harness_version="1.17.0"), aa.PeerAuditVerdict("gemini", "PASS", model="g", harness_version="1.17.0")], min_independent_peers=2).block_reasons)
        for bad_pv in (
            [], "codex", [123], [aa.PeerAuditVerdict("unknown-lane", "PASS", model="m", harness_version="1.17.0")], [aa.PeerAuditVerdict("human", "PASS", model="m", harness_version="1.17.0")],
            [aa.PeerAuditVerdict("codex", "BLOCKED", model="gpt-5.4", harness_version="1.17.0")], [aa.PeerAuditVerdict("codex", "PASS", p2=1, model="gpt-5.4", harness_version="1.17.0")],
            [aa.PeerAuditVerdict("codex", "PASS", p0=True, model="gpt-5.4", harness_version="1.17.0")], [{"lane": "codex", "vendor_id": "claude", "verdict": "PASS"}],
            [{"lane": "codex", "verdict": "PASS", "P1": 1, "model": "gpt-5.4", "harness_version": "1.17.0"}], [{"lane": "codex", "verdict": "PASS", "findings": [{"severity": "P1"}], "model": "gpt-5.4", "harness_version": "1.17.0"}],
            [aa.PeerAuditVerdict("claude", "PASS", model="claude-sonnet-4", harness_version="1.17.0"), aa.PeerAuditVerdict("claude_audit", "PASS", model="claude-sonnet-4", harness_version="1.17.0")],
            [aa.PeerAuditVerdict("codex", "PASS", model="gpt-5.4", harness_version="1.17.0"), aa.PeerAuditVerdict("claude", "BLOCKED", p1=1, model="claude-sonnet-4", harness_version="1.17.0")],
        ):
            self.assertIn("missing_independent_pass", _eval(peer_verdicts=bad_pv).block_reasons)

    def test_calibration_scorecard_drift_pins_repo_and_auto_demotion(self) -> None:
        self.assertEqual((_eval(scorecard=None).demoted, _eval(scorecard=None).demotion_reasons), (True, ("missing_calibration_scorecard",)))
        sc_huge = {**_calibrated_scorecard().to_dict(), "cases_total": 10**400, "defective_cases_total": 10**400 - 1, "seeded_defects_total": 10**400, "clean_control_cases_total": 1}
        sc_bad_drift = _calibrated_scorecard().to_dict()
        sc_bad_drift["drift"]["any_drift_detected"] = True
        for bad_sc in ({"schema": "wrong"}, {**_calibrated_scorecard().to_dict(), "cases_total": 0}, {**_calibrated_scorecard().to_dict(), "cases_total": 9}, {**_calibrated_scorecard().to_dict(), "vendors": []}, {**_calibrated_scorecard().to_dict(), "repo": ""}, sc_huge, sc_bad_drift):
            self.assertIn("invalid_calibration_scorecard", _eval(scorecard=bad_sc).demotion_reasons)
        for repo_kw in ({"repo": "owner/other", "scorecard": _calibrated_scorecard(repo_label="owner/demo")}, {"repo": "owner/demo"}, {"scorecard": _calibrated_scorecard(repo_label="owner/demo")}):
            self.assertIn("invalid_calibration_scorecard", _eval(**repo_kw).demotion_reasons)
        for ts_kw in (
            {"scorecard": {**_calibrated_scorecard().to_dict(), "calibrated_at": (NOW - timedelta(days=45)).isoformat()}, "calibrated_at": FRESH},
            {"scorecard": {**_calibrated_scorecard().to_dict(), "calibrated_at": None, "generated_at": (NOW - timedelta(days=45)).isoformat()}, "calibrated_at": FRESH},
            {"scorecard": {**_calibrated_scorecard().to_dict(), "calibrated_at": FRESH.isoformat(), "generated_at": (NOW - timedelta(days=45)).isoformat()}, "calibrated_at": None},
        ):
            self.assertIn("calibration_stale", _eval(**ts_kw).demotion_reasons)
        for bad_ts in (None, "not-a-date", datetime(2026, 6, 10, 12, 0, 0), NOW - timedelta(days=31), NOW + timedelta(minutes=10), "9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00"):
            self.assertIn("calibration_stale", _eval(calibrated_at=bad_ts).demotion_reasons)
        self.assertIn("calibration_stale", _eval(now=datetime(2026, 6, 15, 12, 0, 0)).demotion_reasons)
        self.assertIn("calibration_recall_below_bar", _eval(scorecard=_calibrated_scorecard(miss_defects={"codex": 2})).demotion_reasons)
        self.assertIn("calibration_fpr_above_bar", _eval(scorecard=_calibrated_scorecard(fp_controls={"codex": 1})).demotion_reasons)
        for mutate, expected in ((lambda r: r.update({"true_positives": 0, "false_negatives": 6, "recall": 1.0}), "invalid_calibration_scorecard"), (lambda r: r.update({"precision": True}), "invalid_calibration_scorecard"), (lambda r: r.update({"recall": 10**400}), "calibration_recall_below_bar"), (lambda r: r.update({"recall": 0.7999996}), "calibration_recall_below_bar"), (lambda r: r.update({"clean_control_fpr": 0.1000004}), "calibration_fpr_above_bar"), (lambda r: r.pop("clean_control_false_positives"), "invalid_calibration_scorecard"), (lambda r: r.update({"clean_control_false_positives": 1, "clean_control_fpr": 0.0}), "invalid_calibration_scorecard")):
            sc_m = _calibrated_scorecard().to_dict()
            mutate(next(r for r in sc_m["vendors"] if r["vendor_id"] == "codex"))
            self.assertIn(expected, _eval(scorecard=sc_m).demotion_reasons)
        # Exact rational ratios govern valid scorecards so 6-decimal rounding never wrongly rejects passing thresholds.
        self.assertTrue(_eval(policy=_base_policy(min_recall=0.8333333), scorecard=_calibrated_scorecard(miss_defects={"codex": 1})).eligible)
        sc_exact_fpr = _calibrated_scorecard().to_dict()
        sc_exact_fpr.update({"cases_total": 12, "clean_control_cases_total": 6})
        next(r for r in sc_exact_fpr["vendors"] if r["vendor_id"] == "codex").update({"cases_evaluated": 12, "clean_control_cases": 6, "clean_control_false_positives": 1, "clean_control_fpr": cb._ratio(1, 6)})
        self.assertTrue(_eval(policy=_base_policy(max_fpr=0.1666667), scorecard=sc_exact_fpr).eligible)
        sc_def_bfp = _calibrated_scorecard().to_dict()
        next(r for r in sc_def_bfp["vendors"] if r["vendor_id"] == "codex").update({"false_positives": 1, "blocking_false_positives": 1, "precision": cb._ratio(6, 7), "clean_control_false_positives": 0, "clean_control_fpr": 0.0})
        self.assertTrue(_eval(scorecard=sc_def_bfp).eligible)
        drifted = _calibrated_scorecard(miss_defects={"codex": 1}, baseline=[cs.VendorBaseline("codex", "gpt-5.4", "1.17.0", 1.0, 0.0), cs.VendorBaseline("claude", "claude-sonnet-4", "1.17.0", 1.0, 0.0)])
        self.assertIn("calibration_drift_detected", _eval(scorecard=drifted).demotion_reasons)
        inval = _calibrated_scorecard(models={"codex": "gpt-5.5", "claude": "claude-sonnet-4"}, baseline=[cs.VendorBaseline("codex", "gpt-5.4", "1.17.0", 1.0, 0.0), cs.VendorBaseline("claude", "claude-sonnet-4", "1.17.0", 1.0, 0.0)])
        self.assertIn("uncalibrated_model_or_harness", _eval(scorecard=inval, peer_verdicts=[aa.PeerAuditVerdict("codex", "PASS", model="gpt-5.5", harness_version="1.17.0")]).demotion_reasons)
        sc_bad_r = _calibrated_scorecard().to_dict()
        for row in sc_bad_r["drift"]["vendors"]:
            row["reasons"] = [["bad"]]
        self.assertIn("calibration_drift_detected", _eval(scorecard=sc_bad_r).demotion_reasons)
        for bad_ex in (
            {"attempted": 16, "succeeded": 15, "errored": 1, "incomplete": 0, "cases_attempted": 8, "by_vendor": {"codex": {"attempted": 8, "succeeded": 7, "errored": 1, "incomplete": 0}, "claude": {"attempted": 8, "succeeded": 8, "errored": 0, "incomplete": 0}}},
            {"attempted": 8, "succeeded": 8, "errored": 0, "incomplete": 0, "cases_attempted": 8, "by_vendor": {}},
            {"attempted": 8, "succeeded": 8, "errored": 0, "incomplete": 0, "cases_attempted": 8, "by_vendor": {"claude": {"attempted": 8, "succeeded": 8, "errored": 0, "incomplete": 0}}},
            {"attempted": 12, "succeeded": 12, "errored": 0, "incomplete": 0, "cases_attempted": 8, "by_vendor": {"codex": {"attempted": 4, "succeeded": 4, "errored": 0, "incomplete": 0}, "claude": {"attempted": 8, "succeeded": 8, "errored": 0, "incomplete": 0}}},
        ):
            self.assertIn("calibration_drift_detected", _eval(scorecard={**_calibrated_scorecard().to_dict(), "execution": bad_ex}).demotion_reasons)
        for kw in (
            {"peer_verdicts": [aa.PeerAuditVerdict("codex", "PASS")]}, {"peer_verdicts": [aa.PeerAuditVerdict("codex", "PASS", model="gpt-5.5", harness_version="1.17.0")]},
            {"peer_verdicts": [aa.PeerAuditVerdict("codex", "PASS", model="gpt-5.4", harness_version="1.18.0")]}, {"active_models": {"codex": "gpt-5.5"}}, {"active_harness_version": "1.18.0"},
            {"active_models": {"codex": ""}}, {"active_harness_version": ""}, {"policy": _base_policy(pinned_models={"claude": "claude-sonnet-4"})},
            {"policy": _base_policy(pinned_harness_version="1.16.0")}, {"peer_verdicts": [aa.PeerAuditVerdict("devin", "PASS", model="d-1", harness_version="1.17.0")]},
        ):
            self.assertIn("uncalibrated_model_or_harness", _eval(**kw).demotion_reasons)
        for esc in (1, -1, True):
            d_esc = _eval(escaped_defects_since_calibration=esc)
            self.assertEqual((d_esc.eligible, d_esc.demoted, "demoted_escaped_defect" in d_esc.demotion_reasons), (False, True, True))
        empty_inval = _eval(peer_verdicts=[], scorecard=inval)
        self.assertTrue(empty_inval.demoted and "uncalibrated_model_or_harness" in empty_inval.demotion_reasons and "missing_independent_pass" in empty_inval.block_reasons)
