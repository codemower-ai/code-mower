"""Unit tests for audit.p2_round_limit config schema and P2 cap evaluator (#1252)."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from code_mower import config as cfg_mod
from code_mower import p2_cap

STARTER_CONFIG = Path(__file__).resolve().parents[1] / "src" / "code_mower" / "templates" / "code-mower.example.yml"


def _progress_rounds(count: int, *, lane: str = "codex", start_hour: int = 10) -> list[p2_cap.AuditRoundRecord]:
    return [
        p2_cap.AuditRoundRecord(
            f"{i:07x}" + "a" * 33, lane, 0, 0, 2, True, (f"F{i}", f"F{i + 1}"), f"2026-04-01T{start_hour + i:02d}:00:00Z"
        )
        for i in range(1, count + 1)
    ]


class P2CapConfigTests(unittest.TestCase):
    def test_defaults_backward_compat_and_yaml_round_trip(self) -> None:
        base = cfg_mod.load_config(STARTER_CONFIG)
        self.assertEqual(cfg_mod.validate_config(base), [])
        self.assertEqual(cfg_mod.p2_cap_config_from_config(base), cfg_mod.P2CapConfig(6, False, "auto"))
        no_audit = {k: v for k, v in base.items() if k != "audit"}
        self.assertEqual((cfg_mod.validate_config(no_audit), cfg_mod.p2_cap_config_from_config(no_audit).p2_round_limit), ([], 6))
        for patch, exp in (
            ({"p2_round_limit": 1, "p2_limit_require_owner": True, "p2_followup_issue": 42}, cfg_mod.P2CapConfig(1, True, 42)),
            ({"p2_round_limit": None, "p2_limit_require_owner": False, "p2_followup_issue": "auto"}, cfg_mod.P2CapConfig(None, False, "auto")),
            ({"p2_round_limit": "8", "p2_followup_issue": "123"}, cfg_mod.P2CapConfig(8, False, 123)),
        ):
            cfg = {**base, "audit": {**base["audit"], **patch}}
            self.assertEqual((cfg_mod.validate_config(cfg), cfg_mod.p2_cap_config_from_config(cfg)), ([], exp))
        yaml_text = STARTER_CONFIG.read_text(encoding="utf-8").replace(
            "  # p2_round_limit: 6\n  # p2_limit_require_owner: false\n  # p2_followup_issue: auto",
            "  p2_round_limit: 6\n  p2_limit_require_owner: true\n  p2_followup_issue: 99",
        )
        parsed = cfg_mod.load_config_text(yaml_text)
        self.assertEqual((cfg_mod.validate_config(parsed), cfg_mod.p2_cap_config_from_config(parsed)), ([], cfg_mod.P2CapConfig(6, True, 99)))
        parsed_null = cfg_mod.load_config_text(yaml_text.replace("  p2_round_limit: 6", "  p2_round_limit: null"))
        self.assertEqual((cfg_mod.validate_config(parsed_null), cfg_mod.p2_cap_config_from_config(parsed_null).p2_round_limit), ([], None))

    def test_validation_rejections_and_no_secret_leak(self) -> None:
        base = cfg_mod.load_config(STARTER_CONFIG)
        bad_cases = {
            "p2_round_limit": (True, False, 0, -1, 1.5, 6.0, "0", "-3", "1.5", "06", "+6", " 6 ", "six", "SECRET_BAD_TOKEN", "", [], {}),
            "p2_limit_require_owner": (None, "true", "false", 0, 1, "SECRET_BAD_TOKEN", [], {}),
            "p2_followup_issue": (None, True, False, 0, -5, 2.5, "0", "-1", "07", "AUTO", "#42", "manual", "SECRET_BAD_TOKEN", "", [], {}),
        }
        for key, bad_values in bad_cases.items():
            for bad in bad_values:
                cfg = {**base, "audit": {**base["audit"], key: bad}}
                issues = [i for i in cfg_mod.validate_config(cfg) if i.path == f"audit.{key}"]
                self.assertEqual(len(issues), 1, msg=f"{key}={bad!r} -> {issues}")
                self.assertNotIn("SECRET_BAD_TOKEN", issues[0].message)
                with self.assertRaises(ValueError, msg=f"{key}={bad!r}") as ctx:
                    cfg_mod.p2_cap_config_from_config(cfg)
                self.assertNotIn("SECRET_BAD_TOKEN", str(ctx.exception))


class P2CapEvaluatorTests(unittest.TestCase):
    def test_exact_threshold_five_vs_six_null_and_require_owner(self) -> None:
        ev5 = p2_cap.evaluate_p2_cap(_progress_rounds(5), p2_round_limit=6)
        self.assertEqual((ev5.eligible, ev5.reason, ev5.counted_rounds, ev5.resolved_progress_count), (False, "below_p2_round_limit", 5, 4))
        rounds6 = _progress_rounds(6)
        ev6 = p2_cap.evaluate_p2_cap(rounds6, p2_round_limit=6, require_owner=False)
        self.assertEqual((ev6.eligible, ev6.owner_decision_required, ev6.reason, ev6.counted_rounds, ev6.resolved_progress_count, ev6.remaining_finding_ids), (True, False, "p2_round_limit_reached", 6, 5, ("F6", "F7")))
        ev6_owner = p2_cap.evaluate_p2_cap(rounds6, p2_round_limit=6, require_owner=True)
        self.assertEqual((ev6_owner.eligible, ev6_owner.owner_decision_required, ev6_owner.reason, ev6_owner.require_owner), (False, True, "owner_decision_required", True))
        ev_null = p2_cap.evaluate_p2_cap(rounds6, p2_round_limit=None)
        self.assertEqual((ev_null.eligible, ev_null.reason, ev_null.limit, ev_null.counted_rounds), (False, "p2_round_limit_disabled", None, 6))
        self.assertEqual((p2_cap.evaluate_p2_cap([]).eligible, p2_cap.evaluate_p2_cap([]).reason), (False, "current_head_not_audited"))

    def test_hard_p0_p1_ci_and_required_lane_safety_floor(self) -> None:
        base6, claude6 = _progress_rounds(6, lane="codex"), _progress_rounds(6, lane="claude_audit")
        head = base6[-1].head_sha
        for bad_rec, expected in (
            (p2_cap.AuditRoundRecord(head, "claude_audit", 1, 0, 1, True, ("F6",), "2026-04-01T16:05:00Z"), "p0_or_p1_present"),
            (p2_cap.AuditRoundRecord(head, "claude_audit", 0, 1, 1, True, ("F6",), "2026-04-01T16:05:00Z"), "p0_or_p1_present"),
            (p2_cap.AuditRoundRecord(head, "claude_audit", 0, 0, 1, False, ("F6",), "2026-04-01T16:05:00Z"), "ci_not_passed"),
        ):
            ev = p2_cap.evaluate_p2_cap([*base6, *claude6[:-1], bad_rec], p2_round_limit=6, required_lanes=("codex", "claude_audit"))
            self.assertEqual((ev.eligible, ev.reason), (False, expected))
        self.assertEqual(p2_cap.evaluate_p2_cap(base6, p2_round_limit=6, current_ci_passed=False).reason, "ci_not_passed")
        self.assertEqual(p2_cap.evaluate_p2_cap(base6, p2_round_limit=6, required_lanes=("codex", "claude_audit")).reason, "missing_required_lanes")
        clean_head = p2_cap.AuditRoundRecord("7777777" + "a" * 33, "codex", 0, 0, 0, True, (), "2026-04-01T17:00:00Z")
        self.assertEqual(p2_cap.evaluate_p2_cap([*base6, clean_head], p2_round_limit=6).reason, "no_p2_findings")
        # Prior P0/P1 does not poison later clean P2-only rounds once resolved.
        prior_p0 = p2_cap.AuditRoundRecord("0000001" + "a" * 33, "codex", 1, 0, 2, True, ("F9",), "2026-04-01T09:00:00Z")
        self.assertTrue(p2_cap.evaluate_p2_cap([prior_p0, *base6], p2_round_limit=6).eligible)

    def test_anti_gaming_progress_oscillation_completeness_and_timestamps(self) -> None:
        # No-op/duplicate/failed-CI commits do not count; real resolution does.
        records = [
            p2_cap.AuditRoundRecord("1111111" + "a" * 33, "codex", 0, 0, 2, True, ("F1", "F2"), "2026-04-01T10:00:00Z"),
            p2_cap.AuditRoundRecord("1111111" + "A" * 33, "codex", 0, 0, 2, True, ("F1", "F2"), "2026-04-01T10:01:00Z"),
            *[p2_cap.AuditRoundRecord(f"{i:07x}" + "b" * 33, "codex", 0, 0, 2, True, ("F1", "F2"), f"2026-04-01T10:{i:02d}:00Z") for i in range(2, 8)],
            p2_cap.AuditRoundRecord("8888888" + "b" * 33, "codex", 0, 0, 1, False, ("F2",), "2026-04-01T11:00:00Z"),
            p2_cap.AuditRoundRecord("9999999" + "b" * 33, "codex", 0, 0, 1, True, ("F2",), "2026-04-01T12:00:00Z"),
        ]
        ev = p2_cap.evaluate_p2_cap(list(reversed(records)), p2_round_limit=6)
        self.assertEqual((ev.eligible, ev.counted_rounds, ev.resolved_progress_count, ev.remaining_finding_ids), (False, 2, 1, ("F2",)))

        # Baseline advances on zero-credit rounds ({F1}->{F1,F2}->{F1} credits F2 once, not on repeat).
        added_then_fixed = [
            p2_cap.AuditRoundRecord("1111111" + "f" * 33, "codex", 0, 0, 1, True, ("F1",), "2026-04-01T10:01:00Z"),
            p2_cap.AuditRoundRecord("2222222" + "f" * 33, "codex", 0, 0, 2, True, ("F1", "F2"), "2026-04-01T10:02:00Z"),
            p2_cap.AuditRoundRecord("3333333" + "f" * 33, "codex", 0, 0, 1, True, ("F1",), "2026-04-01T10:03:00Z"),
            p2_cap.AuditRoundRecord("4444444" + "f" * 33, "codex", 0, 0, 2, True, ("F1", "F2"), "2026-04-01T10:04:00Z"),
            p2_cap.AuditRoundRecord("5555555" + "f" * 33, "codex", 0, 0, 1, True, ("F1",), "2026-04-01T10:05:00Z"),
        ]
        ev_add = p2_cap.evaluate_p2_cap(added_then_fixed, p2_round_limit=3)
        self.assertEqual((ev_add.eligible, ev_add.counted_rounds, ev_add.resolved_progress_count), (False, 2, 1))

        # Lane-scoped IDs: resolving codex F1 counts even while claude_audit still reports F1.
        lane_scoped = [
            p2_cap.AuditRoundRecord("1111111" + "9" * 33, "codex", 0, 0, 1, True, ("F1",), "2026-04-01T10:01:00Z"),
            p2_cap.AuditRoundRecord("1111111" + "9" * 33, "claude_audit", 0, 0, 1, True, ("F1",), "2026-04-01T10:01:00Z"),
            p2_cap.AuditRoundRecord("2222222" + "9" * 33, "codex", 0, 0, 0, True, (), "2026-04-01T10:02:00Z"),
            p2_cap.AuditRoundRecord("2222222" + "9" * 33, "claude_audit", 0, 0, 1, True, ("F1",), "2026-04-01T10:02:00Z"),
        ]
        ev_lane = p2_cap.evaluate_p2_cap(lane_scoped, p2_round_limit=2, required_lanes=("codex", "claude_audit"))
        self.assertEqual((ev_lane.eligible, ev_lane.counted_rounds, ev_lane.resolved_progress_count), (True, 2, 1))

        # Incomplete finding IDs cannot count or graduate even after cap is met on earlier heads.
        inc_head = p2_cap.AuditRoundRecord("7777777" + "c" * 33, "codex", 0, 0, 2, True, ("F6",), "2026-04-01T17:00:00Z")
        ev_inc_grad = p2_cap.evaluate_p2_cap([*_progress_rounds(6), inc_head], p2_round_limit=6)
        self.assertEqual((ev_inc_grad.eligible, ev_inc_grad.reason), (False, "incomplete_finding_ids"))
        ev_inc_owner = p2_cap.evaluate_p2_cap([*_progress_rounds(6), inc_head], p2_round_limit=6, require_owner=True)
        self.assertEqual((ev_inc_owner.eligible, ev_inc_owner.owner_decision_required, ev_inc_owner.reason), (False, False, "incomplete_finding_ids"))

        # Oscillation {F1} <-> {F2} cannot credit the same resolution repeatedly.
        osc = [p2_cap.AuditRoundRecord(f"{i:07x}" + "d" * 33, "codex", 0, 0, 1, True, ("F1" if i % 2 else "F2",), f"2026-04-01T10:{i:02d}:00Z") for i in range(1, 7)]
        ev_osc = p2_cap.evaluate_p2_cap(osc, p2_round_limit=6)
        self.assertEqual((ev_osc.eligible, ev_osc.counted_rounds, ev_osc.resolved_progress_count), (False, 3, 2))

        # Untimestamped newer head with P1 cannot be shadowed when current_head_sha is omitted.
        sha = "abcdef1" + "e" * 33
        ev_unt = p2_cap.evaluate_p2_cap([*_progress_rounds(6), p2_cap.AuditRoundRecord(sha, "codex", 0, 1, 1, True, ("F6",), "")], p2_round_limit=6)
        self.assertEqual((ev_unt.eligible, ev_unt.reason), (False, "current_head_sha_required"))
        # Untimestamped cannot override timestamped; equal UTC instants (Z vs +00:00) break ties by index.
        ev_ts = p2_cap.evaluate_p2_cap(
            [*_progress_rounds(5), p2_cap.AuditRoundRecord(sha, "codex", 0, 1, 1, True, ("F6",), "2026-04-01T16:00:00Z"), p2_cap.AuditRoundRecord(sha, "codex", 0, 0, 1, True, ("F6",), "")],
            p2_round_limit=6, current_head_sha=sha,
        )
        self.assertEqual((ev_ts.eligible, ev_ts.reason), (False, "p0_or_p1_present"))
        ev_eq = p2_cap.evaluate_p2_cap(
            [*_progress_rounds(5), p2_cap.AuditRoundRecord(sha, "codex", 0, 0, 1, True, ("F6",), "2026-04-01T16:00:00Z"), p2_cap.AuditRoundRecord(sha, "codex", 0, 1, 1, True, ("F6",), "2026-04-01T16:00:00+00:00")],
            p2_round_limit=6, current_head_sha=sha,
        )
        self.assertEqual((ev_eq.eligible, ev_eq.reason), (False, "p0_or_p1_present"))

    def test_record_marker_and_markdown_validation_and_escaping(self) -> None:
        with self.assertRaises(ValueError):
            p2_cap.AuditRoundRecord("1234567", "codex", -1, 0, 0, True)
        with self.assertRaises(ValueError):
            p2_cap.evaluate_p2_cap([], p2_round_limit=0)
        sha = "abcdef1234567890abcdef1234567890abcdef12"
        marker = p2_cap.format_p2_cap_graduation_marker(
            head_sha=sha.upper(), counted_rounds=6, limit=6, followup_issue=42, remaining_finding_ids=("F2", "F1", "codex:abcdef1234", "F-->3", "SECRET_BAD_TOKEN"), pr_number=1252
        )
        self.assertTrue(marker.startswith(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX) and marker.endswith(" -->"))
        inner = marker[len(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX) : -len(" -->")].strip()
        self.assertNotIn("-->", inner)
        self.assertNotIn("SECRET_BAD_TOKEN", inner)
        self.assertEqual(
            json.loads(inner),
            {"counted_rounds": 6, "followup_issue": 42, "head_sha": sha, "limit": 6, "pr_number": 1252, "remaining_finding_ids": ["F1", "F2", "codex:abcdef1234"]},
        )
        with self.assertRaises(ValueError):
            p2_cap.format_p2_cap_graduation_marker(head_sha="not-a-sha", counted_rounds=1, limit=1, followup_issue=1)
        fake_tok = "ghp_" + "a" * 36
        local_path = "/opt/private/secret.py"
        ev = p2_cap.evaluate_p2_cap(_progress_rounds(6), p2_round_limit=6)
        md = p2_cap.format_p2_followup_markdown(
            repo_slug="owner/repo", pr_number=1252, head_sha=sha, evaluation=ev,
            findings=(
                p2_cap.P2FollowupFinding("F6", "src/app.py", 42, "edge | case\nline2", "codex"),
                p2_cap.P2FollowupFinding("SECRET_BAD_ID", local_path, 9, f"leaked {fake_tok}\x1b[31m", "codex"),
            ),
        )
        self.assertIn("### PR #1252 — P2 cap graduation (`abcdef123456`)", md)
        self.assertIn("6/6 (resolved across rounds: 5)", md)
        self.assertIn("| `F6` | codex | `src/app.py:42` | edge / case line2 |", md)
        self.assertIn("| `[redacted]` | codex | `[redacted-path]` |", md)
        self.assertNotIn("SECRET_BAD_ID", md)
        self.assertNotIn("/opt/private", md)
        self.assertNotIn(fake_tok, md)
        self.assertNotIn("\x1b", md)
        md_ids = p2_cap.format_p2_followup_markdown(repo_slug="owner/repo", pr_number=1252, head_sha=sha, evaluation=ev)
        self.assertIn("- `F6`", md_ids)
        self.assertIn("- `F7`", md_ids)


if __name__ == "__main__":
    unittest.main()
