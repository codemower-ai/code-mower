"""Stdlib unittest coverage for the Antigravity shadow graduation evaluator."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from code_mower.shadow_graduation import (
    AMBIENT_KEYS, REPORT_SCHEMA, TELEMETRY_SCHEMA, ShadowGraduationThresholds, evaluate_shadow_graduation, load_shadow_telemetry_dir, main,
)


def rec(pr: int, status: str = "ok", **overrides: object) -> dict[str, object]:
    verdict = "pass" if status == "ok" else None
    return {
        "schema": TELEMETRY_SCHEMA, "repo": "Org/Repo", "pr_number": pr, "head_sha": f"ab{pr:038x}",
        "self_authored": False, "incomplete_provenance": False, "status": status, "elapsed_seconds": 60.0,
        "verdict": verdict, "peer_verdict": verdict, "ambient_plugin_count": 0, "ambient_mcp_count": 0,
        "ambient_hook_count": 0, **overrides,
    }


def healthy(n: int = 10) -> list[dict[str, object]]:
    return [rec(pr) for pr in range(1, n + 1)]


class ShadowGraduationTests(unittest.TestCase):
    def test_excludes_self_authored_and_incomplete_provenance(self) -> None:
        extra = [rec(90, self_authored=True), rec(91, self_authored=None, incomplete_provenance=True), rec(92, self_authored=None)]
        report = evaluate_shadow_graduation(healthy() + extra)
        self.assertEqual((report["excluded_self_authored_count"], report["excluded_incomplete_provenance_count"]), (1, 2))
        self.assertEqual((report["eligible_pr_count"], report["decision"]), (10, "promote_ready"))

    def test_dedupes_by_pr_head_keeping_most_complete_then_latest(self) -> None:
        dup_ok = rec(1, verdict="blocked", peer_verdict="blocked", repo=" org/repo ", head_sha=f"AB{1:038x} ")
        records = [rec(1, "timeout"), *healthy(), rec(1, "head_changed"), dup_ok, rec(2, "error")]
        report = evaluate_shadow_graduation(records)
        self.assertEqual((report["eligible_pr_count"], report["completed_ok_count"], report["error_count"]), (10, 10, 0))
        self.assertEqual((report["verdict_counts"], report["decision"]), ({"pass": 9, "blocked": 1}, "promote_ready"))
        auth = rec(50, "skipped", skip_reason="agy_not_authenticated")  # unauthenticated skip outranks a plain skip
        report = evaluate_shadow_graduation(healthy() + [auth, rec(50, "skipped")])
        self.assertEqual((report["auth_error_count"], report["other_non_ok_count"], report["decision"]), (1, 0, "hold_reliability"))
        self.assertEqual(evaluate_shadow_graduation(healthy() + [auth, rec(50)])["auth_error_count"], 0)

    def test_insufficient_samples_and_unrounded_boundaries(self) -> None:
        report = evaluate_shadow_graduation(healthy(8) + [rec(50, "auth_error")])
        self.assertEqual((report["decision"], report["blocking_reasons"][0][:20]), ("insufficient_samples", "insufficient samples"))
        self.assertEqual(evaluate_shadow_graduation([])["median_elapsed_seconds"], None)
        report = evaluate_shadow_graduation([rec(pr, elapsed_seconds=180.004) for pr in range(1, 11)])
        self.assertEqual((report["median_elapsed_seconds"], report["decision"]), (180.0, "hold_reliability"))
        budget = evaluate_shadow_graduation(healthy(8) + [rec(9, "error"), rec(10, "timeout")])  # 0.2 == 0.1 + 0.1
        self.assertEqual(budget["blocking_reasons"], ["insufficient completed samples: 8 ok < 10"])

    def test_hold_reliability_cases(self) -> None:
        cases = [
            ("auth errors", healthy() + [rec(50, "auth_error")]),
            ("error rate", healthy() + [rec(50, "error"), rec(51, "error")]),
            ("timeout rate", healthy() + [rec(50, "timeout"), rec(51, "timeout")]),
            ("median elapsed", [rec(pr, elapsed_seconds=181.0) for pr in range(1, 11)]),
            ("peer agreement", healthy(7) + [rec(pr, peer_verdict="blocked") for pr in range(8, 11)]),
            ("missing peer_verdict on 1 of 10", healthy(9) + [rec(10, peer_verdict=None)]),
            ("ambient HOME", healthy(9) + [rec(10, ambient_mcp_count=1)]),
            ("ambient HOME", healthy() + [rec(50, "skipped", skip_reason="dirty_ambient_home")]),
            ("non-ok sample rate", healthy() + [rec(pr, "skipped") for pr in range(50, 53)]),
        ]
        for needle, records in cases:
            with self.subTest(needle):
                report = evaluate_shadow_graduation(records)
                self.assertEqual(report["decision"], "hold_reliability")
                self.assertTrue(any(needle in r for r in report["blocking_reasons"]), report["blocking_reasons"])

    def test_promote_ready_and_cli_round_trip(self) -> None:
        records, out = healthy(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(out):
            (Path(tmp) / "nested").mkdir()
            (Path(tmp) / "a.json").write_text(json.dumps(records[:5]), encoding="utf-8")
            for r in records[5:]:
                (Path(tmp) / "nested" / f"{r['pr_number']}.json").write_text(json.dumps(r), encoding="utf-8")
            self.assertEqual(len(load_shadow_telemetry_dir(Path(tmp))), 10)
            self.assertEqual(main(["--dir", tmp, "--json"]), 0)
            with mock.patch("code_mower.shadow_graduation.os.walk", lambda top, **kw: kw["onerror"](PermissionError(13, "denied"))):
                self.assertRaisesRegex(ValueError, "unreadable telemetry directory", load_shadow_telemetry_dir, Path(tmp))
            (Path(tmp) / "nested" / "escape").symlink_to(Path(tmp).parent, target_is_directory=True)
            self.assertRaisesRegex(ValueError, "escapes", load_shadow_telemetry_dir, Path(tmp))
        report = json.loads(out.getvalue())
        self.assertEqual((report["schema"], report["decision"], report["agreement_rate"]), (REPORT_SCHEMA, "promote_ready", 1.0))
        self.assertEqual((report["error_rate"], report["timeout_rate"], report["median_elapsed_seconds"]), (0.0, 0.0, 60.0))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--dir", str(Path(tmp) / "missing")]), 2)

    def test_strict_validation_fails_closed(self) -> None:
        bad = [
            "x", rec(1, schema="other"), rec(1, repo=" "), rec(1, head_sha=None), rec(True), rec(0), rec(1, "done"),
            rec(1, self_authored=0), rec(1, incomplete_provenance=None), rec(1, elapsed_seconds=float("nan")),
            rec(1, elapsed_seconds=-1), rec(1, elapsed_seconds=True), rec(1, verdict=None), rec(1, verdict=["pass"]),
            rec(1, peer_verdict="maybe"), rec(1, ambient_hook_count=-1), rec(1, ambient_plugin_count=False),
            rec(1, skip_reason=3), *({k: v for k, v in rec(1).items() if k != key} for key in ("self_authored", *AMBIENT_KEYS)),
        ]
        for record in bad:
            with self.subTest(record=record), self.assertRaises(ValueError):
                evaluate_shadow_graduation([record])
        for kwargs in ({"min_eligible_prs": 0}, {"min_eligible_prs": True}, {"max_error_rate": 1.5},
                       {"min_agreement_rate": float("inf")}, {"max_median_elapsed_seconds": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ShadowGraduationThresholds(**kwargs)
