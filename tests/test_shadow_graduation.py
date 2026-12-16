"""Stdlib unittest coverage for the Antigravity shadow graduation evaluator."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from code_mower import code_mower_calibration
from code_mower.shadow_graduation import (
    AMBIENT_KEYS, REPORT_SCHEMA, TELEMETRY_SCHEMA, ShadowGraduationThresholds, evaluate_shadow_graduation, load_peer_verdicts,
    load_shadow_telemetry_dir, main,
)


def rec(pr: int, status: str = "ok", **overrides: object) -> dict[str, object]:
    verdict = "pass" if status == "ok" else None
    audit_exit = 0 if status in ("ok", "incomplete") else (None if status in ("skipped", "head_changed") else 1)
    return {
        "schema": TELEMETRY_SCHEMA, "repo": "Org/Repo", "pr_number": pr, "head_sha": f"ab{pr:038x}",
        "self_authored": False, "incomplete_provenance": False, "status": status, "elapsed_seconds": 60.0,
        "audit_exit": audit_exit,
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

    def test_dedupes_by_pr_head_keeping_most_complete_fail_closed(self) -> None:
        dup_ok = rec(1, verdict="blocked", peer_verdict=None, repo=" org/repo ", head_sha=f"AB{1:038x} ")  # peer stays "pass"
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
            ("missing peer verdict on 1 of 10", healthy(9) + [rec(10, peer_verdict=None)]),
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
            (Path(tmp) / "alias").symlink_to(Path(tmp) / "nested", target_is_directory=True)  # in-root dir symlink
            self.assertRaisesRegex(ValueError, "symlinked dir", load_shadow_telemetry_dir, Path(tmp))  # walked first
        report = json.loads(out.getvalue())
        self.assertEqual((report["schema"], report["decision"], report["agreement_rate"]), (REPORT_SCHEMA, "promote_ready", 1.0))
        self.assertEqual((report["error_rate"], report["timeout_rate"], report["median_elapsed_seconds"]), (0.0, 0.0, 60.0))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--dir", str(Path(tmp) / "missing")]), 2)

    def test_calibration_shadow_graduation(self) -> None:
        for args, expected in [(["--help"], "shadow-graduation"), (["shadow-graduation", "--help"], "code-mower calibration shadow-graduation")]:
            with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as exit_status:
                code_mower_calibration.main(args)
            self.assertEqual(exit_status.exception.code, 0)
            self.assertIn(expected, out.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            root, peers = Path(tmp) / "runs", Path(tmp) / "peers.json"
            root.mkdir()
            records = [rec(pr, peer_verdict=None) for pr in range(1, 4)]
            (root / "runs.json").write_text(json.dumps(records), encoding="utf-8")
            peers.write_text(json.dumps([{k: r[k] for k in ("repo", "pr_number", "head_sha", "verdict")} for r in records]), encoding="utf-8")
            base = ["shadow-graduation", "--dir", str(root), "--peer-verdicts", str(peers), "--json"]
            custom = ["--min-eligible-prs", "3", "--max-error-rate", "0", "--max-timeout-rate", "0", "--min-agreement-rate", "1"]
            for seconds, status, decision in [("60", 0, "promote_ready"), ("30", 1, "hold_reliability")]:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(code_mower_calibration.main([*base, *custom, "--max-median-elapsed-seconds", seconds]), status)
                report = json.loads(out.getvalue())
                self.assertEqual(report["decision"], decision)
                self.assertEqual(report["thresholds"]["min_agreement_rate"], 1)
            for flag, value in [("--min-eligible-prs", "0"), ("--max-error-rate", "1.1"), ("--max-timeout-rate", "nan"),
                                ("--min-agreement-rate", "inf"), ("--max-median-elapsed-seconds", "0")]:
                with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(code_mower_calibration.main([*base, flag, value]), 2)
                    self.assertIn("error: invalid thresholds", err.getvalue())

    def test_strict_validation_fails_closed(self) -> None:
        bad = [
            "x", rec(1, schema="other"), rec(1, repo=" "), rec(1, head_sha=None), rec(True), rec(0), rec(1, "done"),
            *(rec(1, head_sha=s) for s in ("not-a-sha", "abcd", "g" * 40, "a" * 41)),  # non-SHA heads inflate samples
            *(rec(1, repo=r) for r in ("no-slash", "../bad", "org/..", "a/b/c", 5)),
            rec(1, self_authored=0), rec(1, incomplete_provenance=None), rec(1, elapsed_seconds=float("nan")),
            rec(1, elapsed_seconds=-1), rec(1, elapsed_seconds=True), rec(1, verdict=None), rec(1, verdict=["pass"]),
            rec(1, peer_verdict="maybe"), rec(1, ambient_hook_count=-1), rec(1, ambient_plugin_count=False),
            rec(1, skip_reason=3), *({k: v for k, v in rec(1).items() if k != key} for key in ("self_authored", *AMBIENT_KEYS)),
        ]
        for record in bad:
            with self.subTest(record=record), self.assertRaises(ValueError):
                evaluate_shadow_graduation([record])
        self.assertEqual(evaluate_shadow_graduation([rec(1, head_sha="A" * 64)])["eligible_pr_count"], 1)
        for kwargs in ({"min_eligible_prs": 0}, {"min_eligible_prs": True}, {"max_error_rate": 1.5},
                       {"min_agreement_rate": float("inf")}, {"max_median_elapsed_seconds": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ShadowGraduationThresholds(**kwargs)

    def test_live_self_authored_label_excludes_whole_pr_head(self) -> None:
        label_skip = {"status": "skipped", "skip_reason": "self_authored_label_added", "verdict": None, "audit_exit": None}
        records = [*healthy(), rec(11), rec(11, **label_skip), rec(12, **label_skip), rec(13), rec(13, self_authored=None)]
        report = evaluate_shadow_graduation(records)
        keys = ("eligible_pr_count", "completed_ok_count", "excluded_self_authored_count", "excluded_incomplete_provenance_count")
        self.assertEqual((*(report[k] for k in keys), report["decision"]), (10, 10, 3, 2, "promote_ready"))
        flipped = evaluate_shadow_graduation(healthy(9) + [rec(10, **label_skip), rec(10)])  # order-independent
        self.assertEqual((flipped["eligible_pr_count"], flipped["decision"]), (9, "insufficient_samples"))

    def test_unexecuted_runs_excluded_from_latency_median(self) -> None:
        slow = [rec(pr, elapsed_seconds=190.0) for pr in range(1, 10)]
        report = evaluate_shadow_graduation(slow + [rec(pr, "head_changed", elapsed_seconds=0.0) for pr in (10, 11)])
        self.assertEqual((report["median_elapsed_seconds"], report["decision"]), (190.0, "hold_reliability"))
        self.assertIsNone(evaluate_shadow_graduation([rec(pr, "skipped", elapsed_seconds=0.0) for pr in (1, 2)])["median_elapsed_seconds"])

    def test_executed_head_changed_audits_count_toward_latency_median(self) -> None:
        fast = [rec(pr) for pr in range(1, 3)]  # 60.0s each
        ran = rec(3, "head_changed", audit_exit=2, elapsed_seconds=200.0)  # audit ran, then the head moved
        never_ran = rec(4, "head_changed", audit_exit=None, elapsed_seconds=0.0)
        self.assertEqual(evaluate_shadow_graduation(fast + [ran, never_ran])["median_elapsed_seconds"], 60.0)
        self.assertEqual(evaluate_shadow_graduation(fast[:1] + [ran, never_ran])["median_elapsed_seconds"], 130.0)
        for bad in ({k: v for k, v in rec(1).items() if k != "audit_exit"}, rec(1, "skipped", audit_exit=0)):
            with self.subTest(record=bad), self.assertRaises(ValueError):
                evaluate_shadow_graduation([bad])

    def test_real_artifacts_graduate_only_with_supplied_peer_verdicts(self) -> None:
        artifacts, out = [{k: v for k, v in rec(pr, base_sha="c" * 40, audit_exit=0).items() if k != "peer_verdict"} for pr in range(1, 11)], io.StringIO()
        report = evaluate_shadow_graduation(artifacts)
        self.assertEqual((report["decision"], report["blocking_reasons"]), ("hold_reliability", ["missing peer verdict on 10 of 10 ok sample(s)"]))
        entries = [{"repo": "org/repo", "pr_number": pr, "head_sha": f"AB{pr:038x}", "verdict": "pass"} for pr in range(1, 10)]
        entries += [{"repo": " Org/Repo ", "pr_number": 10, "head_sha": f"ab{10:038x}", "peer_verdict": "pass"}] * 2
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(io.StringIO()):
            root, peers, link = Path(tmp) / "telemetry", Path(tmp) / "peers.json", Path(tmp) / "link.json"
            root.mkdir()
            (root / "artifacts.json").write_text(json.dumps(artifacts), encoding="utf-8")
            peers.write_text(json.dumps(entries), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--dir", str(root)]), 1)
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["--dir", str(root), "--peer-verdicts", str(peers), "--json"]), 0)
            link.symlink_to(peers)
            for bad in ({"a": 1}, ["x"], [entries[0] | {"verdict": "maybe"}], [entries[0] | {"peer_verdict": "blocked"}],
                        [entries[0], entries[0] | {"verdict": "blocked"}], [entries[0] | {"head_sha": "abcd"}],
                        [entries[0] | {"pr_number": True}], [entries[0] | {"repo": "nope"}]):
                peers.write_text(json.dumps(bad), encoding="utf-8")
                self.assertRaises(ValueError, load_peer_verdicts, peers)
            peers.write_text("{not json", encoding="utf-8")
            self.assertEqual(main(["--dir", str(root), "--peer-verdicts", str(peers)]), 2)
            for path in (peers, link, Path(tmp), Path(tmp) / "missing.json"):
                self.assertRaises(ValueError, load_peer_verdicts, path)
        self.assertEqual(json.loads(out.getvalue())["agreement_rate"], 1.0)  # exit 0 above == promote_ready
        key = ("Org/Repo", 1, f"ab{1:038x}")
        self.assertEqual(evaluate_shadow_graduation(artifacts[:1], peer_verdicts={key: "pass"})["agreement_rate"], 1.0)
        with self.assertRaisesRegex(ValueError, "conflicting peer verdicts"):
            evaluate_shadow_graduation([rec(1, peer_verdict="pass")], peer_verdicts={key: "blocked"})
        for bad_map in ({key: "maybe"}, {("org/repo", 1): "pass"}, {("org/repo", "1", key[2]): "pass"},
                        {key: "pass", ("org/repo", 1, key[2].upper()): "blocked"}):
            with self.subTest(bad_map=bad_map), self.assertRaises(ValueError):
                evaluate_shadow_graduation(artifacts[:1], peer_verdicts=bad_map)

    def test_preflight_p2_regressions(self) -> None:
        slow = [rec(pr, elapsed_seconds=190.0) for pr in range(1, 10)]  # pre-run API errors never ran the audit
        pre_run = [rec(pr, "error", audit_exit=None, elapsed_seconds=0.0) for pr in (10, 11)]
        self.assertEqual(evaluate_shadow_graduation(slow + pre_run)["median_elapsed_seconds"], 190.0)
        for bad in (rec(1, audit_exit=1), rec(1, diff_truncated=True), rec(1, result_category="audit_input_insufficient"),
                    rec(1, skip_reason="x"), rec(1, "error", verdict="pass"), rec(1, audit_exit=True), rec(1, audit_exit=-1),
                    rec(1, diff_truncated="no"), rec(1, result_category=3)):
            with self.subTest(record=bad), self.assertRaises(ValueError):
                evaluate_shadow_graduation([bad])
        self.assertEqual(evaluate_shadow_graduation([rec(1, "incomplete", verdict="blocked")])["incomplete_count"], 1)
        key = ("org/repo", 1, f"ab{1:038x}")  # an earlier deduped-away record's peer verdict still must agree
        with self.assertRaisesRegex(ValueError, "conflicting peer verdicts"):
            evaluate_shadow_graduation([rec(1, "timeout", peer_verdict="pass"), rec(1, peer_verdict=None)], peer_verdicts={key: "blocked"})
        with self.assertRaisesRegex(ValueError, "conflicting peer verdicts"):
            evaluate_shadow_graduation([rec(1, "timeout", peer_verdict="pass"), rec(1, peer_verdict="blocked")])
        report = evaluate_shadow_graduation(healthy() + [rec(50, "auth_error"), rec(50, "error")])  # error can't erase auth
        self.assertEqual((report["auth_error_count"], report["error_count"], report["decision"]), (1, 0, "hold_reliability"))

    def order_invariant(self, records: list[dict[str, object]]) -> dict[str, object]:
        """Evaluate forward, reversed, and via swapped filenames; every result must be identical."""
        forward = evaluate_shadow_graduation(records)
        self.assertEqual(evaluate_shadow_graduation(records[::-1]), forward)
        for order in (records, records[::-1]):
            with tempfile.TemporaryDirectory() as tmp:
                for i, r in enumerate(order):
                    (Path(tmp) / f"{i:03d}.json").write_text(json.dumps(r), encoding="utf-8")
                self.assertEqual(evaluate_shadow_graduation(load_shadow_telemetry_dir(Path(tmp))), forward)
        return forward

    def test_duplicate_selection_is_order_independent_and_fail_closed(self) -> None:
        # disagreement with the known peer outranks the canonical blocked-over-pass tie-breaker
        report = self.order_invariant([rec(1, verdict="blocked", peer_verdict="blocked"), rec(1, peer_verdict=None)])
        self.assertEqual((report["verdict_counts"], report["agreement_rate"]), ({"pass": 1, "blocked": 0}, 0.0))
        report = self.order_invariant(healthy(9) + [rec(10), rec(10, verdict="blocked", peer_verdict=None)])
        self.assertEqual((report["verdict_counts"]["blocked"], report["agreement_rate"]), (1, 0.9))  # peer "pass" from rec(10)
        report = self.order_invariant([rec(1, verdict="blocked", peer_verdict=None), rec(1, peer_verdict=None)])
        self.assertEqual(report["verdict_counts"], {"pass": 0, "blocked": 1})  # no peer: blocked still wins deterministically
        self.assertEqual(self.order_invariant([rec(1, elapsed_seconds=10.0), rec(1, elapsed_seconds=300.0)])["median_elapsed_seconds"], 300.0)
        # a non-ok run's verdict never ranks: the slower executed "incomplete" run wins and keeps its latency
        fast = rec(1, "incomplete", verdict="blocked", audit_exit=None, elapsed_seconds=1.0)
        slow = rec(1, "incomplete", verdict=None, audit_exit=0, elapsed_seconds=250.0)
        self.assertEqual(self.order_invariant([fast, slow])["median_elapsed_seconds"], 250.0)
        report = self.order_invariant(healthy() + [rec(50, "error"), rec(50, "timeout")])
        self.assertEqual((report["error_count"], report["timeout_count"]), (1, 0))
        ran = rec(1, "head_changed", audit_exit=2, elapsed_seconds=200.0)
        for never_ran in (rec(1, "head_changed", audit_exit=None, elapsed_seconds=900.0), rec(1, "skipped", elapsed_seconds=900.0)):
            with self.subTest(never_ran=never_ran["status"]):
                report = self.order_invariant([ran, never_ran])
                self.assertEqual((report["median_elapsed_seconds"], report["other_non_ok_count"]), (200.0, 1))

    def test_codex_preflight_p2_round2_regressions(self) -> None:
        report = self.order_invariant(healthy() + [rec(50, "auth_error"), rec(50, "incomplete")])  # incomplete can't erase auth
        self.assertEqual((report["auth_error_count"], report["incomplete_count"], report["decision"]), (1, 0, "hold_reliability"))
        dup = [rec(1, verdict="blocked", elapsed_seconds=50.0), rec(1, elapsed_seconds=300.0)]  # peer "pass" on both
        report = self.order_invariant(dup)  # the disagreeing fast verdict wins, but the slow run's latency survives
        self.assertEqual((report["agreement_rate"], report["median_elapsed_seconds"]), (0.0, 300.0))
        for bad in (rec(1, full_diff_bytes=100, included_diff_bytes=80), rec(1, full_diff_bytes=80, included_diff_bytes=100),
                    rec(1, "incomplete", full_diff_bytes=80, included_diff_bytes=100, diff_truncated=False),
                    rec(1, "incomplete", full_diff_bytes=100, included_diff_bytes=80, diff_truncated=False),
                    *(rec(1, full_diff_bytes=v) for v in (-1, True, 1.5, "100")), rec(1, included_diff_bytes=-1)):
            with self.subTest(record=bad), self.assertRaises(ValueError):
                evaluate_shadow_graduation([bad])
        self.assertEqual(evaluate_shadow_graduation([rec(1, full_diff_bytes=100, included_diff_bytes=100)])["completed_ok_count"], 1)
        banner = rec(1, "incomplete", full_diff_bytes=100, included_diff_bytes=250, diff_truncated=True)  # truncation banner
        self.assertEqual(evaluate_shadow_graduation([banner])["incomplete_count"], 1)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "dup.json").write_text('[{"verdict": "pass", "verdict": "blocked"}]', encoding="utf-8")
            self.assertRaisesRegex(ValueError, "duplicate JSON keys", load_shadow_telemetry_dir, Path(tmp))
            self.assertRaisesRegex(ValueError, "duplicate JSON keys", load_peer_verdicts, Path(tmp) / "dup.json")

    def test_deduplication_preserves_ambient_home_violations(self) -> None:
        for dirty in (rec(1, "skipped", skip_reason="dirty_ambient_home"), rec(1, "error", ambient_plugin_count=1),
                      rec(1, ambient_hook_count=1)):
            with self.subTest(dirty=dirty["status"]):
                report = self.order_invariant(healthy() + [dirty])  # healthy() already holds a clean ok run on PR 1
                self.assertEqual((report["eligible_pr_count"], report["completed_ok_count"], report["decision"]), (10, 10, "hold_reliability"))
                self.assertIn("ambient HOME plugins/MCPs/hooks present on 1 eligible PR head(s)", report["blocking_reasons"])
