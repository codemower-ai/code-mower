"""Unit tests for audit.p2_round_limit config schema and P2 cap evaluator (#1252)."""

from __future__ import annotations

from collections.abc import Sequence
import json
from pathlib import Path
import tempfile
import unittest

from code_mower import config as cfg_mod
from code_mower import decisions, p2_cap, p2_gate_bridge
from tests.legacy_config_fixtures import write_dogfood_config

STARTER_CONFIG = Path(__file__).resolve().parents[1] / "src" / "code_mower" / "templates" / "code-mower.example.yml"


def _fid(lane: str, n: int) -> str:
    return f"{lane.replace('_', '-')}:{n:08x}"


def _rec(
    sha: str, lane: str, p0: int, p1: int, p2: int, ci: bool, fids: tuple[str, ...], ts: str,
    *, files: tuple[tuple[str, str], ...] | None = None, changed: tuple[str, ...] = ("src/app.py",),
    renamed: tuple[tuple[str, str], ...] = (),
) -> p2_cap.AuditRoundRecord:
    ff = tuple((f, "src/app.py") for f in fids) if files is None else files
    return p2_cap.AuditRoundRecord(sha, lane, p0, p1, p2, ci, fids, ts, ff, changed, renamed)


def _progress_rounds(count: int, *, lane: str = "codex", start_hour: int = 10) -> list[p2_cap.AuditRoundRecord]:
    return [
        _rec(f"{i:07x}" + "a" * 33, lane, 0, 0, 2, True, (_fid(lane, i), _fid(lane, i + 1)), f"2026-04-01T{start_hour + i:02d}:00:00Z", files=((_fid(lane, i), f"src/f{i}.py"), (_fid(lane, i + 1), f"src/f{i + 1}.py")), changed=(f"src/f{i - 1}.py",) if i > 1 else ("src/f1.py",))
        for i in range(1, count + 1)
    ]


class P2CapConfigTests(unittest.TestCase):
    def test_defaults_backward_compat_and_yaml_round_trip(self) -> None:
        base = cfg_mod.load_config(STARTER_CONFIG)
        self.assertEqual((cfg_mod.validate_config(base), cfg_mod.p2_cap_config_from_config(base)), ([], cfg_mod.P2CapConfig(4, False, "auto")))
        no_audit = {k: v for k, v in base.items() if k != "audit"}
        self.assertEqual((cfg_mod.validate_config(no_audit), cfg_mod.p2_cap_config_from_config(no_audit).p2_round_limit), ([], 4))
        for prof, want_limit, want_owner in (("solo", 2, False), ("team", 4, False), ("regulated", 6, True)):
            p2_prof = cfg_mod.p2_cap_config_from_config({**base, "audit": {**base["audit"], "policy_profile": prof}})
            self.assertEqual((p2_prof.p2_round_limit, p2_prof.p2_limit_require_owner), (want_limit, want_owner))
        for patch, exp in (({"p2_round_limit": 1, "p2_limit_require_owner": True, "p2_followup_issue": 42}, cfg_mod.P2CapConfig(1, True, 42)), ({"p2_round_limit": None, "p2_limit_require_owner": False, "p2_followup_issue": "auto"}, cfg_mod.P2CapConfig(None, False, "auto")), ({"p2_round_limit": "8", "p2_followup_issue": "123"}, cfg_mod.P2CapConfig(8, False, 123))):
            cfg = {**base, "audit": {**base["audit"], **patch}}
            self.assertEqual((cfg_mod.validate_config(cfg), cfg_mod.p2_cap_config_from_config(cfg)), ([], exp))
        yaml_text = STARTER_CONFIG.read_text(encoding="utf-8").replace("  # p2_round_limit: 6\n  # p2_limit_require_owner: false\n  # p2_followup_issue: auto", "  p2_round_limit: 6\n  p2_limit_require_owner: true\n  p2_followup_issue: 99")
        parsed, parsed_null = cfg_mod.load_config_text(yaml_text), cfg_mod.load_config_text(yaml_text.replace("  p2_round_limit: 6", "  p2_round_limit: null"))
        self.assertEqual((cfg_mod.validate_config(parsed), cfg_mod.p2_cap_config_from_config(parsed), cfg_mod.validate_config(parsed_null), cfg_mod.p2_cap_config_from_config(parsed_null).p2_round_limit), ([], cfg_mod.P2CapConfig(6, True, 99), [], None))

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
    def test_threshold_null_cap_and_require_owner_modes(self) -> None:
        r5, r6 = _progress_rounds(5), _progress_rounds(6)
        ev5 = p2_cap.evaluate_p2_cap(r5, current_head_sha=r5[-1].head_sha, p2_round_limit=6)
        self.assertEqual((ev5.eligible, ev5.reason, ev5.counted_rounds, ev5.resolved_progress_count), (False, "below_p2_round_limit", 5, 4))
        ev6 = p2_cap.evaluate_p2_cap(r6, current_head_sha=r6[-1].head_sha, p2_round_limit=6, require_owner=False)
        self.assertEqual((ev6.eligible, ev6.owner_decision_required, ev6.reason, ev6.counted_rounds, ev6.resolved_progress_count, ev6.remaining_finding_ids), (True, False, "p2_round_limit_reached", 6, 5, (_fid("codex", 6), _fid("codex", 7))))
        ev6_owner = p2_cap.evaluate_p2_cap(r6, current_head_sha=r6[-1].head_sha, p2_round_limit=6, require_owner=True)
        self.assertEqual((ev6_owner.eligible, ev6_owner.owner_decision_required, ev6_owner.reason, ev6_owner.require_owner), (False, True, "owner_decision_required", True))
        ev_null = p2_cap.evaluate_p2_cap(r6, current_head_sha=r6[-1].head_sha, p2_round_limit=None)
        self.assertEqual((ev_null.eligible, ev_null.reason, ev_null.limit, ev_null.counted_rounds), (False, "p2_round_limit_disabled", None, 6))
        self.assertEqual(p2_cap.evaluate_p2_cap([], current_head_sha="a" * 40).reason, "current_head_not_audited")
        for bad_sha in ("", "abcdef1", "g" * 40):
            with self.assertRaises(ValueError):
                p2_cap.evaluate_p2_cap(r6, current_head_sha=bad_sha)

    def test_hard_p0_p1_ci_and_required_lane_safety_floor(self) -> None:
        base6, claude6 = _progress_rounds(6, lane="codex"), _progress_rounds(6, lane="claude_audit")
        head = base6[-1].head_sha
        for bad_rec, expected in (
            (_rec(head, "claude_audit", 1, 0, 1, True, (_fid("claude", 6),), "2026-04-01T16:05:00Z"), "p0_or_p1_present"),
            (_rec(head, "claude_audit", 0, 1, 1, True, (_fid("claude", 6),), "2026-04-01T16:05:00Z"), "p0_or_p1_present"),
            (_rec(head, "claude_audit", 0, 0, 1, False, (_fid("claude", 6),), "2026-04-01T16:05:00Z"), "ci_not_passed"),
        ):
            ev = p2_cap.evaluate_p2_cap([*base6, *claude6[:-1], bad_rec], current_head_sha=head, p2_round_limit=6, required_lanes=("codex", "claude_audit"))
            self.assertEqual((ev.eligible, ev.reason), (False, expected))
        self.assertEqual(p2_cap.evaluate_p2_cap(base6, current_head_sha=head, p2_round_limit=6, current_ci_passed=False).reason, "ci_not_passed")
        self.assertEqual(p2_cap.evaluate_p2_cap(base6, current_head_sha=head, p2_round_limit=6, required_lanes=("codex", "claude_audit")).reason, "missing_required_lanes")
        clean = _rec("7777777" + "a" * 33, "codex", 0, 0, 0, True, (), "2026-04-01T17:00:00Z")
        self.assertEqual(p2_cap.evaluate_p2_cap([*base6, clean], current_head_sha=clean.head_sha, p2_round_limit=6).reason, "no_p2_findings")
        self.assertTrue(p2_cap.evaluate_p2_cap([_rec("0000001" + "a" * 33, "codex", 1, 0, 1, True, (_fid("codex", 99),), "2026-04-01T09:00:00Z"), *base6], current_head_sha=head, p2_round_limit=6).eligible)

    def test_anti_gaming_rewording_oscillation_lanes_and_ordering(self) -> None:
        c1, c2, l1 = _fid("codex", 1), _fid("codex", 2), _fid("claude", 1)
        # No-op spam, duplicate SHA, failed CI do not count; real count reduction (2 -> 1) on touched file does.
        last = "9999999" + "b" * 33
        recs = [
            _rec("1111111" + "a" * 33, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:00:00Z"),
            _rec("1111111" + "A" * 33, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:01:00Z"),
            *[_rec(f"{i:07x}" + "b" * 33, "codex", 0, 0, 2, True, (c1, c2), f"2026-04-01T10:{i:02d}:00Z") for i in range(2, 8)],
            _rec("8888888" + "b" * 33, "codex", 0, 0, 1, False, (c2,), "2026-04-01T11:00:00Z"),
            _rec(last, "codex", 0, 0, 1, True, (c2,), "2026-04-01T12:00:00Z"),
        ]
        ev = p2_cap.evaluate_p2_cap(list(reversed(recs)), current_head_sha=last, p2_round_limit=6)
        self.assertEqual((ev.eligible, ev.counted_rounds, ev.resolved_progress_count, ev.remaining_finding_ids), (False, 2, 1, (c2,)))

        # Rewording (1->1), renaming a.py->b.py (2->1 counts 1 reduction, not double-counted; 1->1 counts 0), mismatched tallies, positional IDs.
        reword = [_rec("1111111" + "1" * 33, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"),), changed=("src/a.py",)), _rec("2222222" + "1" * 33, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:02:00Z", files=((c2, "src/a.py"),), changed=("src/a.py",)), _rec("3333333" + "1" * 33, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:03:00Z", files=((c2, "src/b.py"),), changed=("src/a.py", "src/b.py"), renamed=(("src/a.py", "src/b.py"),))]
        rename_fix = [_rec("1111111" + "3" * 33, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/a.py")), changed=("src/a.py",)), _rec("2222222" + "3" * 33, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:02:00Z", files=((c2, "src/b.py"),), changed=("src/a.py", "src/b.py"), renamed=(("src/a.py", "src/b.py"),))]
        with_unrelated = [_rec("1111111" + "2" * 33, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"),), changed=("src/a.py",)), _rec("2222222" + "2" * 33, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:02:00Z", files=((c2, "src/c.py"),), changed=("src/a.py",))]
        extra_id, pos = _rec("4444444" + "1" * 33, "codex", 0, 0, 1, True, (c1, c2), "2026-04-01T17:00:00Z"), _rec("1111111" + "c" * 33, "codex", 0, 0, 1, True, ("F1",), "2026-04-01T17:01:00Z")
        self.assertEqual((p2_cap.evaluate_p2_cap(reword, current_head_sha=reword[-1].head_sha, p2_round_limit=2).counted_rounds, p2_cap.evaluate_p2_cap(rename_fix, current_head_sha=rename_fix[-1].head_sha, p2_round_limit=2).resolved_progress_count, p2_cap.evaluate_p2_cap(with_unrelated, current_head_sha=with_unrelated[-1].head_sha, p2_round_limit=2).eligible, p2_cap.evaluate_p2_cap([*_progress_rounds(6), extra_id], current_head_sha=extra_id.head_sha, p2_round_limit=6).reason, p2_cap.evaluate_p2_cap([*_progress_rounds(6), pos], current_head_sha=pos.head_sha, p2_round_limit=6).reason), (1, 1, True, "incomplete_finding_ids", "incomplete_finding_ids"))
        # Case-sensitive lanes: Review and review stay distinct (no P1 collision).
        cs_sha = "5555555" + "e" * 33
        self.assertEqual(p2_cap.evaluate_p2_cap([_rec(cs_sha, "Review", 0, 1, 1, True, (c1,), "2026-04-01T10:01:00Z"), _rec(cs_sha, "review", 0, 0, 1, True, (c2,), "2026-04-01T10:02:00Z")], current_head_sha=cs_sha, p2_round_limit=1, required_lanes=("Review", "review")).reason, "p0_or_p1_present")
        # Oscillation 1->0->1->0 on src/a.py earns credit ONCE (min_counts stays 0).
        osc = [_rec(f"{i:07x}" + "d" * 33, "codex", 0, 0, 2 if i % 2 else 1, True, (c1, c2) if i % 2 else (c2,), f"2026-04-01T10:{i:02d}:00Z", files=((c1, "src/a.py"), (c2, "src/b.py")) if i % 2 else ((c2, "src/b.py"),), changed=("src/a.py",)) for i in range(1, 7)]
        self.assertEqual((p2_cap.evaluate_p2_cap(osc, current_head_sha=osc[-1].head_sha, p2_round_limit=6).counted_rounds, p2_cap.evaluate_p2_cap(osc, current_head_sha=osc[-1].head_sha, p2_round_limit=6).resolved_progress_count), (2, 1))
        # Missing lane earns 0 credit; explicit p2=0 on touched file earns credit.
        h1, h2, h3 = "1111111" + "9" * 33, "2222222" + "9" * 33, "3333333" + "9" * 33
        miss = [_rec(h1, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z"), _rec(h1, "claude_audit", 0, 0, 1, True, (l1,), "2026-04-01T10:01:00Z"), _rec(h2, "claude_audit", 0, 0, 1, True, (l1,), "2026-04-01T10:02:00Z")]
        res_lane = [*miss, _rec(h3, "codex", 0, 0, 0, True, (), "2026-04-01T10:03:00Z"), _rec(h3, "claude_audit", 0, 0, 1, True, (l1,), "2026-04-01T10:03:00Z")]
        self.assertEqual((p2_cap.evaluate_p2_cap(miss, current_head_sha=h2, p2_round_limit=2).counted_rounds, p2_cap.evaluate_p2_cap(res_lane, current_head_sha=h3, p2_round_limit=2).eligible, p2_cap.evaluate_p2_cap(res_lane, current_head_sha=h3, p2_round_limit=2).counted_rounds), (1, True, 2))

        # Undated historical excluded; undated/ambiguous current-head fails closed; Z vs +00:00 ties by index.
        sha, r5 = "abcdef1" + "e" * 33, _progress_rounds(5)
        self.assertEqual((p2_cap.evaluate_p2_cap([_rec("9999991" + "e" * 33, "codex", 0, 0, 1, True, (_fid("codex", 77),), ""), *r5], current_head_sha=r5[-1].head_sha, p2_round_limit=6).counted_rounds, p2_cap.evaluate_p2_cap([*_progress_rounds(6), _rec(sha, "codex", 0, 0, 1, True, (c1,), "")], current_head_sha=sha, p2_round_limit=1).reason), (5, "missing_current_head_timestamp"))
        for r1, r2 in ((_rec(sha, "codex", 0, 0, 1, True, (c1,), "2026-04-01T16:00:00Z"), _rec(sha, "codex", 0, 1, 1, True, (c1,), "")), (_rec(sha, "codex", 0, 1, 1, True, (c1,), "2026-04-01T16:00:00Z"), _rec(sha, "codex", 0, 0, 1, True, (c1,), ""))):
            self.assertEqual(p2_cap.evaluate_p2_cap([*r5, r1, r2], current_head_sha=sha, p2_round_limit=6).reason, "ambiguous_current_head_order")
        self.assertEqual(p2_cap.evaluate_p2_cap([*r5, _rec(sha, "codex", 0, 0, 1, True, (c1,), "2026-04-01T16:00:00Z"), _rec(sha, "codex", 0, 1, 1, True, (c1,), "2026-04-01T16:00:00+00:00")], current_head_sha=sha, p2_round_limit=6).reason, "p0_or_p1_present")

    def test_record_marker_and_markdown_validation_and_escaping(self) -> None:
        with self.assertRaises(ValueError):
            p2_cap.AuditRoundRecord("a" * 40, "codex", -1, 0, 0, True)
        with self.assertRaises(ValueError):
            p2_cap.AuditRoundRecord("abcdef1", "codex", 0, 0, 0, True)
        with self.assertRaises(ValueError) as bad_lane_ctx:
            p2_cap.AuditRoundRecord("a" * 40, "BAD|SECRET_LANE", 0, 0, 0, True)
        self.assertNotIn("SECRET_LANE", str(bad_lane_ctx.exception))
        sha = "abcdef1234567890abcdef1234567890abcdef12"
        marker = p2_cap.format_p2_cap_graduation_marker(head_sha=sha.upper(), counted_rounds=6, limit=6, followup_issue="owner/repo#42", remaining_finding_ids=("F2", "codex:abcdef1234", "F-->3", "SECRET_BAD_TOKEN"), pr_number=1252)
        inner = marker[len(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX) : -len(" -->")].strip()
        self.assertTrue(marker.startswith(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX) and marker.endswith(" -->") and "-->" not in inner and "SECRET_BAD_TOKEN" not in inner)
        self.assertEqual(json.loads(inner), {"counted_rounds": 6, "followup_issue": "owner/repo#42", "head_sha": sha, "limit": 6, "pr_number": 1252, "remaining_finding_ids": ["F2", "codex:abcdef1234"]})
        for bad_ref in ("auto", "#0", "SECRET_BAD_REF", "bad --> ref", "", True, 0):
            with self.assertRaises(ValueError) as ctx:
                p2_cap.format_p2_cap_graduation_marker(head_sha=sha, counted_rounds=1, limit=1, followup_issue=bad_ref)
            self.assertNotIn("SECRET_BAD_REF", str(ctx.exception))
        r6, fake_tok = _progress_rounds(6), "ghp_" + "a" * 36
        ev = p2_cap.evaluate_p2_cap(r6, current_head_sha=r6[-1].head_sha, p2_round_limit=6)
        with self.assertRaises(ValueError) as md_lane_ctx:
            p2_cap.format_p2_followup_markdown(repo_slug="owner/repo", pr_number=1252, head_sha=sha, evaluation=ev, findings=(p2_cap.P2FollowupFinding("codex:00000006", "src/app.py", 1, "msg", "BAD|SECRET_LANE"),))
        self.assertNotIn("SECRET_LANE", str(md_lane_ctx.exception))
        md = p2_cap.format_p2_followup_markdown(repo_slug="owner/repo", pr_number=1252, head_sha=sha, evaluation=ev, findings=(p2_cap.P2FollowupFinding("codex:00000006", "src/app.py", 42, "edge | case\nline2", "codex"), p2_cap.P2FollowupFinding("SECRET_BAD_ID", "/opt/private/secret.py", 9, f"leaked {fake_tok}\x1b[31m", "codex")))
        self.assertIn("### PR #1252 — P2 cap graduation (`abcdef123456`)", md)
        self.assertIn("| `codex:00000006` | codex | `src/app.py:42` | edge / case line2 |", md)
        self.assertIn("| `[redacted]` | codex | `[redacted-path]` |", md)
        self.assertTrue(all(x not in md for x in ("SECRET_BAD_ID", "/opt/private", fake_tok, "\x1b")))
        self.assertIn(f"- `{_fid('codex', 6)}`", p2_cap.format_p2_followup_markdown(repo_slug="owner/repo", pr_number=1252, head_sha=sha, evaluation=ev))

    def test_round6_rename_across_ci_fail_zero_credit_min_and_lane_regex(self) -> None:
        c1, c2, c3 = _fid("codex", 1), _fid("codex", 2), _fid("codex", 3)
        # 1. Rename across a skipped CI-failing head: no credit on CI-fail or no-op after rename; genuine fix earns 1.
        h1, h2, h3 = "1111111" + "f" * 33, "2222222" + "f" * 33, "3333333" + "f" * 33
        rename_noop = [
            _rec(h1, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"),), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 1, False, (c2,), "2026-04-01T10:02:00Z", files=((c2, "src/b.py"),), changed=("src/a.py", "src/b.py"), renamed=(("src/a.py", "src/b.py"),)),
            _rec(h3, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:03:00Z", files=((c2, "src/b.py"),), changed=("tests/t.py",)),
        ]
        ev_noop = p2_cap.evaluate_p2_cap(rename_noop, current_head_sha=h3, p2_round_limit=2)
        self.assertEqual((ev_noop.counted_rounds, ev_noop.resolved_progress_count, ev_noop.eligible), (1, 0, False))
        rename_fixed = [
            _rec(h1, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/a.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 1, False, (c2,), "2026-04-01T10:02:00Z", files=((c2, "src/b.py"),), changed=("src/a.py", "src/b.py"), renamed=(("src/a.py", "src/b.py"),)),
            _rec(h3, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:03:00Z", files=((c2, "src/b.py"),), changed=("tests/t.py",)),
        ]
        ev_fixed = p2_cap.evaluate_p2_cap(rename_fixed, current_head_sha=h3, p2_round_limit=2)
        self.assertEqual((ev_fixed.counted_rounds, ev_fixed.resolved_progress_count, ev_fixed.eligible), (2, 1, True))

        # 2. Zero-credit (a=1, b=1) -> (a=0, b=2) must NOT lower min_counts to unreachable (a=0, b=1).
        shift_then_fix = [
            _rec(h1, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/b.py")), changed=("src/a.py", "src/b.py")),
            _rec(h2, "codex", 0, 0, 2, True, (c2, c3), "2026-04-01T10:02:00Z", files=((c2, "src/b.py"), (c3, "src/b.py")), changed=("src/a.py", "src/b.py")),
            _rec(h3, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:03:00Z", files=((c1, "src/a.py"),), changed=("src/a.py", "src/b.py")),
        ]
        ev_shift = p2_cap.evaluate_p2_cap(shift_then_fix, current_head_sha=h3, p2_round_limit=2)
        self.assertEqual((ev_shift.counted_rounds, ev_shift.resolved_progress_count, ev_shift.eligible, ev_shift.head_sha), (2, 1, True, h3))
        # Revisiting a=0 after (a=1,b=1)->(a=0,b=2) earns 0 credit even with unrelated c=1 churn; unseen file 1->2->1 earns 0 credit.
        h4 = "4444444" + "f" * 33
        revisit = [
            shift_then_fix[0], shift_then_fix[1],
            _rec(h3, "codex", 0, 0, 5, True, (c1, c2, c3, _fid("codex", 4), _fid("codex", 5)), "2026-04-01T10:03:00Z", files=((c1, "src/a.py"), (_fid("codex", 4), "src/a.py"), (c2, "src/b.py"), (c3, "src/b.py"), (_fid("codex", 5), "src/c.py")), changed=("src/a.py",)),
            _rec(h4, "codex", 0, 0, 3, True, (c2, c3, _fid("codex", 5)), "2026-04-01T10:04:00Z", files=((c2, "src/b.py"), (c3, "src/b.py"), (_fid("codex", 5), "src/c.py")), changed=("src/a.py",)),
        ]
        seed_new = [
            _rec(h1, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"),), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:02:00Z", files=((c1, "src/a.py"), (c2, "src/new.py")), changed=("src/new.py",)),
            _rec(h3, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:03:00Z", files=((c1, "src/a.py"), (c2, "src/new.py"), (c3, "src/new.py")), changed=("src/new.py",)),
            _rec(h4, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:04:00Z", files=((c1, "src/a.py"), (c2, "src/new.py")), changed=("src/new.py",)),
        ]
        self.assertEqual((p2_cap.evaluate_p2_cap(revisit, current_head_sha=h4, p2_round_limit=2).counted_rounds, p2_cap.evaluate_p2_cap(seed_new, current_head_sha=h4, p2_round_limit=2).counted_rounds), (1, 1))

        # 3. Relocated findings (same ID OR publisher path-derived ID with matching normalized title on an untouched path) must not credit progress.
        reloc_only = [
            _rec(h1, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"),), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:02:00Z", files=((c1, "src/b.py"),), changed=("src/a.py",)),
        ]
        reloc_plus_fix = [
            _rec(h1, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/a.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:02:00Z", files=((c1, "src/b.py"),), changed=("src/a.py",)),
        ]
        pub_a, pub_b = decisions.stable_finding_id("codex", "Null deref on cache miss", "src/a.py"), decisions.stable_finding_id("codex", "Null deref on cache miss", "src/b.py")
        reloc_pub_ids = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 1, True, (pub_a,), "2026-04-01T10:01:00Z", ((pub_a, "src/a.py"),), ("src/a.py",), (), ((pub_a, "Null deref on cache miss"),)),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 1, True, (pub_b,), "2026-04-01T10:02:00Z", ((pub_b, "src/b.py"),), ("src/a.py",), (), ((pub_b, "Null deref on cache miss"),)),
        ]
        ev_reloc, ev_reloc_fix, ev_pub_reloc = p2_cap.evaluate_p2_cap(reloc_only, current_head_sha=h2, p2_round_limit=2), p2_cap.evaluate_p2_cap(reloc_plus_fix, current_head_sha=h2, p2_round_limit=2), p2_cap.evaluate_p2_cap(reloc_pub_ids, current_head_sha=h2, p2_round_limit=2)
        self.assertEqual((ev_reloc.eligible, ev_reloc.counted_rounds, ev_reloc.resolved_progress_count, ev_reloc_fix.eligible, ev_reloc_fix.counted_rounds, ev_reloc_fix.resolved_progress_count, ev_pub_reloc.eligible, ev_pub_reloc.counted_rounds, ev_pub_reloc.resolved_progress_count), (False, 1, 0, True, 2, 1, False, 1, 0))
        # Surviving ID on a touched file must not be double-counted via title fallback against a new finding on an untouched file.
        fixed_id = decisions.stable_finding_id("codex", "Unused variable", "src/a.py")
        surviving_same_title = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 2, True, (pub_a, fixed_id), "2026-04-01T10:01:00Z", ((pub_a, "src/a.py"), (fixed_id, "src/a.py")), ("src/a.py",), (), ((pub_a, "Null deref on cache miss"), (fixed_id, "Unused variable"))),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 2, True, (pub_a, pub_b), "2026-04-01T10:02:00Z", ((pub_a, "src/a.py"), (pub_b, "src/b.py")), ("src/a.py",), (), ((pub_a, "Null deref on cache miss"), (pub_b, "Null deref on cache miss"))),
        ]
        ev_surv = p2_cap.evaluate_p2_cap(surviving_same_title, current_head_sha=h2, p2_round_limit=2)
        self.assertEqual((ev_surv.eligible, ev_surv.counted_rounds, ev_surv.resolved_progress_count), (True, 2, 1))
        # After recognizing a relocation onto untouched b.py (0 progress), a later fix on b.py MUST earn progress across clean, previously-fixed, and occupied b.py histories, while anti-gaming remains blocked when no credit was withheld.
        reloc_then_fix_clean = [
            _rec(h1, "codex", 0, 0, 2, True, (c1, c3), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 2, True, (c1, c3), "2026-04-01T10:02:00Z", files=((c1, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 1, True, (c3,), "2026-04-01T10:03:00Z", files=((c3, "src/c.py"),), changed=("src/b.py",)),
        ]
        reloc_then_fix_prev_zero = [
            _rec(h1, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 2, True, (c1, c3), "2026-04-01T10:02:00Z", files=((c1, "src/a.py"), (c3, "src/c.py")), changed=("src/b.py",)),
            _rec(h3, "codex", 0, 0, 2, True, (c1, c3), "2026-04-01T10:03:00Z", files=((c1, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h4, "codex", 0, 0, 1, True, (c3,), "2026-04-01T10:04:00Z", files=((c3, "src/c.py"),), changed=("src/b.py",)),
        ]
        reloc_then_fix_occupied = [
            _rec(h1, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:02:00Z", files=((c1, "src/b.py"), (c2, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 2, True, (c2, c3), "2026-04-01T10:03:00Z", files=((c2, "src/b.py"), (c3, "src/c.py")), changed=("src/b.py",)),
        ]
        reloc_plus_new_no_inflate = [
            _rec(h1, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 4, True, (_fid("codex", 9), c1, c2, c3), "2026-04-01T10:02:00Z", files=((_fid("codex", 9), "src/a.py"), (c1, "src/b.py"), (c2, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 3, True, (_fid("codex", 9), c2, c3), "2026-04-01T10:03:00Z", files=((_fid("codex", 9), "src/a.py"), (c2, "src/b.py"), (c3, "src/c.py")), changed=("src/b.py",)),
        ]
        self.assertEqual((
            p2_cap.evaluate_p2_cap(reloc_then_fix_clean[:2], current_head_sha=h2, p2_round_limit=2).counted_rounds,
            p2_cap.evaluate_p2_cap(reloc_then_fix_clean, current_head_sha=h3, p2_round_limit=2).counted_rounds,
            p2_cap.evaluate_p2_cap(reloc_then_fix_prev_zero[:3], current_head_sha=h3, p2_round_limit=3).counted_rounds,
            p2_cap.evaluate_p2_cap(reloc_then_fix_prev_zero, current_head_sha=h4, p2_round_limit=3).counted_rounds,
            p2_cap.evaluate_p2_cap(reloc_then_fix_occupied, current_head_sha=h3, p2_round_limit=2).counted_rounds,
            p2_cap.evaluate_p2_cap(reloc_plus_new_no_inflate, current_head_sha=h3, p2_round_limit=2).counted_rounds,
        ), (1, 2, 2, 3, 2, 1))
        # Order-independent withheld pool: 2 findings relocate to a_dest.py and z_dest.py with withheld=1 -> fixing z_dest.py earns 1 progress, and fixing a_dest.py afterward cannot exceed the shared withheld=1 budget.
        c4, c5, c6 = _fid("codex", 4), _fid("codex", 5), _fid("codex", 6)
        pool_recs = [
            _rec(h1, "codex", 0, 0, 5, True, (c1, c2, c3, c4, c5), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/a.py"), (c3, "src/a_dest.py"), (c4, "src/z_dest.py"), (c5, "src/c.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 6, True, (c6, c1, c2, c3, c4, c5), "2026-04-01T10:02:00Z", files=((c6, "src/a.py"), (c1, "src/a_dest.py"), (c2, "src/z_dest.py"), (c3, "src/a_dest.py"), (c4, "src/z_dest.py"), (c5, "src/c.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 5, True, (c6, c1, c3, c4, c5), "2026-04-01T10:03:00Z", files=((c6, "src/a.py"), (c1, "src/a_dest.py"), (c3, "src/a_dest.py"), (c4, "src/z_dest.py"), (c5, "src/c.py")), changed=("src/z_dest.py",)),
            _rec(h4, "codex", 0, 0, 4, True, (c6, c3, c4, c5), "2026-04-01T10:04:00Z", files=((c6, "src/a.py"), (c3, "src/a_dest.py"), (c4, "src/z_dest.py"), (c5, "src/c.py")), changed=("src/a_dest.py",)),
        ]
        ev_pool_z, ev_pool_both = p2_cap.evaluate_p2_cap(pool_recs[:3], current_head_sha=h3, p2_round_limit=2), p2_cap.evaluate_p2_cap(pool_recs, current_head_sha=h4, p2_round_limit=3)
        self.assertEqual((ev_pool_z.counted_rounds, ev_pool_z.resolved_progress_count, ev_pool_both.counted_rounds, ev_pool_both.resolved_progress_count), (2, 1, 2, 1))

        # 4. Lane ID regex aligned with config.SAFE_IDENTIFIER_RE: accepts >64-char IDs, rejects whitespace/control/markdown chars without echoing.
        long_lane = "lane_" + "a" * 70
        self.assertEqual(p2_cap.AuditRoundRecord(h1, long_lane, 0, 0, 0, True).lane, long_lane)
        for bad_lane in (" codex", "codex ", "codex\nSECRET", "codex|SECRET", "codex`SECRET", ""):
            with self.assertRaises(ValueError) as ctx:
                p2_cap.AuditRoundRecord(h1, bad_lane, 0, 0, 0, True)
            self.assertNotIn("SECRET", str(ctx.exception))

    def test_v112_relocation_redacted_titles_corroboration_and_no_history_double_count(self) -> None:
        h1, h2, h3, h4 = "1111111" + "8" * 33, "2222222" + "8" * 33, "3333333" + "8" * 33, "4444444" + "8" * 33
        c1, c2, c3, c4, c5 = (_fid("codex", i) for i in range(1, 6))
        # 1. codex:e83667417022d3a3ceba: Redacted and generic placeholder titles never match across files as relocations,
        # while ordinary English titles containing the word "redacted" remain valid.
        for bad_title in (
            "[redacted]",
            "[redacted finding title]",
            "[redacted-path]",
            "redacted",
            "REDACTED",
            "<redacted>",
            "Handle [redacted] safely",
            "Read from [redacted-path]",
            "untitled",
            "unknown",
            "none",
            "N/A",
            "todo",
            "issue",
            "finding",
            "---",
            "",
        ):
            self.assertEqual(p2_cap._normalized_title(bad_title), "", msg=bad_title)
            recs_redacted = [
                p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z", ((c1, "src/a.py"),), ("src/a.py",), (), ((c1, bad_title),)),
                p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:02:00Z", ((c2, "src/b.py"),), ("src/a.py",), (), ((c2, bad_title),)),
            ]
            ev_red = p2_cap.evaluate_p2_cap(recs_redacted, current_head_sha=h2, p2_round_limit=2)
            self.assertEqual((ev_red.eligible, ev_red.counted_rounds, ev_red.resolved_progress_count), (True, 2, 1), msg=bad_title)
        self.assertEqual(p2_cap._normalized_title("Preserve redacted log entries"), "preserve redacted log entries")

        # 2. codex:63b8c540eb6ed3446865 & codex:676023c7e1af4eb2e2b1: Strong corroboration withholds credit when an untouched destination's
        # title count genuinely increases (even if a same-title ID already survived on that file), while preserving credit when the
        # untouched destination merely re-hashed its existing ID (no count gain), the source title count did not drop, or findings are cross-lane.
        pub_a = decisions.stable_finding_id("codex", "Missing null check", "src/a.py")
        pub_b1 = decisions.stable_finding_id("codex", "Missing null check", "src/b.py")
        pub_b2 = _fid("codex", 88)
        dest_count_increase = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 2, True, (pub_a, pub_b1), "2026-04-01T10:01:00Z", ((pub_a, "src/a.py"), (pub_b1, "src/b.py")), ("src/a.py",), (), ((pub_a, "Missing null check"), (pub_b1, "Missing null check"))),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 2, True, (pub_b1, pub_b2), "2026-04-01T10:02:00Z", ((pub_b1, "src/b.py"), (pub_b2, "src/b.py")), ("src/a.py",), (), ((pub_b1, "Missing null check"), (pub_b2, "Missing null check"))),
        ]
        ev_inc = p2_cap.evaluate_p2_cap(dest_count_increase, current_head_sha=h2, p2_round_limit=2)
        self.assertEqual((ev_inc.eligible, ev_inc.counted_rounds, ev_inc.resolved_progress_count), (False, 1, 0))
        dest_rehash_no_gain = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 2, True, (pub_a, pub_b1), "2026-04-01T10:01:00Z", ((pub_a, "src/a.py"), (pub_b1, "src/b.py")), ("src/a.py",), (), ((pub_a, "Missing null check"), (pub_b1, "Missing null check"))),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 1, True, (pub_b2,), "2026-04-01T10:02:00Z", ((pub_b2, "src/b.py"),), ("src/a.py",), (), ((pub_b2, "Missing null check"),)),
        ]
        ev_rehash = p2_cap.evaluate_p2_cap(dest_rehash_no_gain, current_head_sha=h2, p2_round_limit=2)
        self.assertEqual((ev_rehash.eligible, ev_rehash.counted_rounds, ev_rehash.resolved_progress_count), (True, 2, 1))
        # codex:212f10443aa48f3104f5: Known surviving ID arriving from another untouched file C->B does not create a fake destination gain for a re-hashed ID on B.
        pub_c = _fid("codex", 90)
        untouched_known_arrival = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 3, True, (pub_a, pub_b1, pub_c), "2026-04-01T10:01:00Z", ((pub_a, "src/a.py"), (pub_b1, "src/b.py"), (pub_c, "src/c.py")), ("src/a.py",), (), ((pub_a, "Missing null check"), (pub_b1, "Missing null check"), (pub_c, "Missing null check"))),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 2, True, (pub_b2, pub_c), "2026-04-01T10:02:00Z", ((pub_b2, "src/b.py"), (pub_c, "src/b.py")), ("src/a.py",), (), ((pub_b2, "Missing null check"), (pub_c, "Missing null check"))),
        ]
        ev_arr = p2_cap.evaluate_p2_cap(untouched_known_arrival, current_head_sha=h2, p2_round_limit=2)
        self.assertEqual((ev_arr.eligible, ev_arr.counted_rounds, ev_arr.resolved_progress_count), (True, 2, 1))
        # codex:fed6211929a9295ec4ff: Confirmed departure of surviving ID pub_b1 (B->C) is excluded from prev_untouched_title_counts, so simultaneous relocation A->B (pub_b2) is caught even though B's count stays 1.
        untouched_known_departure = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 2, True, (pub_a, pub_b1), "2026-04-01T10:01:00Z", ((pub_a, "src/a.py"), (pub_b1, "src/b.py")), ("src/a.py",), (), ((pub_a, "Missing null check"), (pub_b1, "Missing null check"))),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 2, True, (pub_b2, pub_b1), "2026-04-01T10:02:00Z", ((pub_b2, "src/b.py"), (pub_b1, "src/c.py")), ("src/a.py",), (), ((pub_b2, "Missing null check"), (pub_b1, "Missing null check"))),
        ]
        ev_dep = p2_cap.evaluate_p2_cap(untouched_known_departure, current_head_sha=h2, p2_round_limit=2)
        self.assertEqual((ev_dep.eligible, ev_dep.counted_rounds, ev_dep.resolved_progress_count), (False, 1, 0))
        # Source title count unchanged (re-hashed ID on src/a.py) while another finding on src/a.py was genuinely fixed -> keeps credit.
        pub_a_rehash = _fid("codex", 89)
        src_title_unchanged = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 2, True, (pub_a, c2), "2026-04-01T10:01:00Z", ((pub_a, "src/a.py"), (c2, "src/a.py")), ("src/a.py",), (), ((pub_a, "Missing null check"), (c2, "Unused import"))),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 2, True, (pub_a_rehash, pub_b1), "2026-04-01T10:02:00Z", ((pub_a_rehash, "src/a.py"), (pub_b1, "src/b.py")), ("src/a.py",), (), ((pub_a_rehash, "Missing null check"), (pub_b1, "Missing null check"))),
        ]
        ev_src_unch = p2_cap.evaluate_p2_cap(src_title_unchanged, current_head_sha=h2, p2_round_limit=2)
        self.assertEqual((ev_src_unch.eligible, ev_src_unch.counted_rounds, ev_src_unch.resolved_progress_count), (True, 2, 1))
        # Cross-lane same title does not withhold credit for codex's fix.
        cl_b = decisions.stable_finding_id("claude", "Missing null check", "src/b.py")
        cross_lane = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 1, True, (pub_a,), "2026-04-01T10:01:00Z", ((pub_a, "src/a.py"),), ("src/a.py",), (), ((pub_a, "Missing null check"),)),
            p2_cap.AuditRoundRecord(h1, "claude_audit", 0, 0, 0, True, (), "2026-04-01T10:01:00Z", (), ("src/a.py",)),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 0, True, (), "2026-04-01T10:02:00Z", (), ("src/a.py",)),
            p2_cap.AuditRoundRecord(h2, "claude_audit", 0, 0, 1, True, (cl_b,), "2026-04-01T10:02:00Z", ((cl_b, "src/b.py"),), ("src/a.py",), (), ((cl_b, "Missing null check"),)),
        ]
        ev_xl = p2_cap.evaluate_p2_cap(cross_lane, current_head_sha=h2, p2_round_limit=2, required_lanes=("codex", "claude_audit"))
        self.assertEqual((ev_xl.eligible, ev_xl.counted_rounds, ev_xl.resolved_progress_count), (True, 2, 1))

        # 3. codex:5b2ddb80a0ef1bf6376f (P1): Avoid double-counting relocated findings in P2 history when both source and destination are touched.
        # (a) Occupied b.py: a=1,b=1 -> reloc a->b + extra c4 on b (b=3) -> touch {a,b} & drop c4 (b=2) earns 0; dropping to b=1 earns 1 (not 2).
        double_cnt_occupied = [
            _rec(h1, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 4, True, (c1, c2, c3, c4), "2026-04-01T10:02:00Z", files=((c1, "src/b.py"), (c2, "src/b.py"), (c4, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:03:00Z", files=((c1, "src/b.py"), (c2, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py", "src/b.py")),
        ]
        ev_dc_occ = p2_cap.evaluate_p2_cap(double_cnt_occupied, current_head_sha=h3, p2_round_limit=2)
        ev_dc_occ_fix = p2_cap.evaluate_p2_cap([*double_cnt_occupied[:2], _rec(h3, "codex", 0, 0, 2, True, (c2, c3), "2026-04-01T10:03:00Z", files=((c2, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py", "src/b.py"))], current_head_sha=h3, p2_round_limit=2)
        self.assertEqual((ev_dc_occ.counted_rounds, ev_dc_occ.resolved_progress_count, ev_dc_occ_fix.counted_rounds, ev_dc_occ_fix.resolved_progress_count), (1, 0, 2, 1))
        # (b) Empty b.py + withheld=0 (replacement c4 on a): a=1,b=0 -> a=1(c4),b=1(c1) -> touch {a,b} & drop c4 (a=0,b=1) earns 0.
        double_cnt_empty_b = [
            _rec(h1, "codex", 0, 0, 2, True, (c1, c3), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 3, True, (c4, c1, c3), "2026-04-01T10:02:00Z", files=((c4, "src/a.py"), (c1, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 2, True, (c1, c3), "2026-04-01T10:03:00Z", files=((c1, "src/b.py"), (c3, "src/c.py")), changed=("src/a.py", "src/b.py")),
        ]
        ev_dc_emp = p2_cap.evaluate_p2_cap(double_cnt_empty_b, current_head_sha=h3, p2_round_limit=2)
        self.assertEqual((ev_dc_emp.counted_rounds, ev_dc_emp.resolved_progress_count), (1, 0))
        # (c) Multi-hop relocation chain a->b->d + spike on d: touching {a,d} and dropping spike earns 0; fixing c1 on d earns 1.
        chain_dc = [
            _rec(h1, "codex", 0, 0, 4, True, (c1, c2, c3, c5), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c2, "src/b.py"), (c3, "src/d.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 4, True, (c1, c2, c3, c5), "2026-04-01T10:02:00Z", files=((c1, "src/b.py"), (c2, "src/b.py"), (c3, "src/d.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 5, True, (c1, c2, c3, c4, c5), "2026-04-01T10:03:00Z", files=((c2, "src/b.py"), (c1, "src/d.py"), (c3, "src/d.py"), (c4, "src/d.py"), (c5, "src/z.py")), changed=("src/b.py",)),
            _rec(h4, "codex", 0, 0, 4, True, (c1, c2, c3, c5), "2026-04-01T10:04:00Z", files=((c2, "src/b.py"), (c1, "src/d.py"), (c3, "src/d.py"), (c5, "src/z.py")), changed=("src/a.py", "src/d.py")),
        ]
        ev_chain_dc = p2_cap.evaluate_p2_cap(chain_dc, current_head_sha=h4, p2_round_limit=2)
        ev_chain_fix = p2_cap.evaluate_p2_cap([*chain_dc[:3], _rec(h4, "codex", 0, 0, 3, True, (c2, c3, c5), "2026-04-01T10:04:00Z", files=((c2, "src/b.py"), (c3, "src/d.py"), (c5, "src/z.py")), changed=("src/d.py",))], current_head_sha=h4, p2_round_limit=2)
        self.assertEqual((ev_chain_dc.counted_rounds, ev_chain_dc.resolved_progress_count, ev_chain_fix.counted_rounds, ev_chain_fix.resolved_progress_count), (1, 0, 2, 1))
        # (d) codex:bb3f32eafbcf766cd616: Zero-budget relocation a->b preserves provenance a when a subsequent positive-budget move shifts b->d.
        c6 = _fid("codex", 6)
        zero_budget_chain = [
            _rec(h1, "codex", 0, 0, 3, True, (c1, c3, c5), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c3, "src/d.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 4, True, (c6, c1, c3, c5), "2026-04-01T10:02:00Z", files=((c6, "src/a.py"), (c1, "src/b.py"), (c3, "src/d.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 5, True, (c6, c1, c3, c4, c5), "2026-04-01T10:03:00Z", files=((c6, "src/a.py"), (c1, "src/d.py"), (c3, "src/d.py"), (c4, "src/d.py"), (c5, "src/z.py")), changed=("src/b.py",)),
            _rec(h4, "codex", 0, 0, 3, True, (c1, c3, c5), "2026-04-01T10:04:00Z", files=((c1, "src/d.py"), (c3, "src/d.py"), (c5, "src/z.py")), changed=("src/a.py", "src/d.py")),
        ]
        ev_zb_chain = p2_cap.evaluate_p2_cap(zero_budget_chain, current_head_sha=h4, p2_round_limit=2)
        self.assertEqual((ev_zb_chain.counted_rounds, ev_zb_chain.resolved_progress_count), (1, 0))
        # (d2) codex:01d1c3bcb3bc795cade7: Moving a DIFFERENT finding y from B->D (leaving x on B) MUST preserve x's A->B zero-budget provenance on B.
        fx, fy, fa, fz = _fid("codex", 10), _fid("codex", 11), _fid("codex", 12), _fid("codex", 13)
        h5 = "5555555" + "8" * 33
        preserve_x_prov = [
            _rec(h1, "codex", 0, 0, 2, True, (fx, c5), "2026-04-01T10:01:00Z", files=((fx, "src/a.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 4, True, (fa, fx, fy, c5), "2026-04-01T10:02:00Z", files=((fa, "src/a.py"), (fx, "src/b.py"), (fy, "src/b.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 5, True, (fa, fx, fz, fy, c5), "2026-04-01T10:03:00Z", files=((fa, "src/a.py"), (fx, "src/b.py"), (fz, "src/b.py"), (fy, "src/d.py"), (c5, "src/z.py")), changed=("src/b.py",)),
            # Touch {a, b} and remove replacement fa on a (leaving fx and fz on b -> a+b drops 3->2, matching h1's real count 1 + new fz 1 = 2): MUST earn 0 fake credit because x's A->B provenance is still on B!
            _rec(h4, "codex", 0, 0, 4, True, (fx, fz, fy, c5), "2026-04-01T10:04:00Z", files=((fx, "src/b.py"), (fz, "src/b.py"), (fy, "src/d.py"), (c5, "src/z.py")), changed=("src/a.py", "src/b.py")),
        ]
        ev_keep_x = p2_cap.evaluate_p2_cap(preserve_x_prov, current_head_sha=h4, p2_round_limit=2)
        self.assertEqual((ev_keep_x.counted_rounds, ev_keep_x.resolved_progress_count), (1, 0))
        # And if x later moves B->D (with budget=1) and we touch {a, d}, x's A provenance is still preserved on D.
        ev_move_x_later = p2_cap.evaluate_p2_cap(
            [
                *preserve_x_prov[:3],
                _rec(h4, "codex", 0, 0, 4, True, (fa, fx, fy, c5), "2026-04-01T10:04:00Z", files=((fa, "src/a.py"), (fx, "src/d.py"), (fy, "src/d.py"), (c5, "src/z.py")), changed=("src/b.py",)),
                _rec(h5, "codex", 0, 0, 3, True, (fx, fy, c5), "2026-04-01T10:05:00Z", files=((fx, "src/d.py"), (fy, "src/d.py"), (c5, "src/z.py")), changed=("src/a.py", "src/d.py")),
            ],
            current_head_sha=h5,
            p2_round_limit=3,
        )
        self.assertEqual((ev_move_x_later.counted_rounds, ev_move_x_later.resolved_progress_count), (2, 1))
        # (e) Destination first appeared between h1 and relocation (0 < first[b] < before_idx): fixing relocated c1 on b still earns 1 credit.
        mid_first_b = [
            _rec(h1, "codex", 0, 0, 2, True, (c1, c5), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 3, True, (c1, c2, c5), "2026-04-01T10:02:00Z", files=((c1, "src/a.py"), (c2, "src/b.py"), (c5, "src/z.py")), changed=("src/b.py",)),
            _rec(h3, "codex", 0, 0, 3, True, (c1, c2, c5), "2026-04-01T10:03:00Z", files=((c1, "src/b.py"), (c2, "src/b.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h4, "codex", 0, 0, 2, True, (c2, c5), "2026-04-01T10:04:00Z", files=((c2, "src/b.py"), (c5, "src/z.py")), changed=("src/b.py",)),
        ]
        ev_mid = p2_cap.evaluate_p2_cap(mid_first_b, current_head_sha=h4, p2_round_limit=2)
        self.assertEqual((ev_mid.eligible, ev_mid.counted_rounds, ev_mid.resolved_progress_count), (True, 2, 1))
        # (f) #1284 item 3 (codex:e51383466e5f05c279e4): Moving c1 B->C while adding dummy c3 on B removes stale B credit (deleting c3 earns 0), while fixing c1 on C still earns 1.
        f_b0, f_b_new, f_c0 = "codex:bbbb000000000001", "codex:bbbb000000000002", "codex:cccc000000000001"
        base_chain = [
            _rec(h1, "codex", 0, 0, 4, True, (c1, f_b0, f_c0, c5), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"), (f_b0, "src/b.py"), (f_c0, "src/c.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h2, "codex", 0, 0, 4, True, (c1, f_b0, f_c0, c5), "2026-04-01T10:02:00Z", files=((c1, "src/b.py"), (f_b0, "src/b.py"), (f_c0, "src/c.py"), (c5, "src/z.py")), changed=("src/a.py",)),
            _rec(h3, "codex", 0, 0, 5, True, (c1, f_b0, f_b_new, f_c0, c5), "2026-04-01T10:03:00Z", files=((c1, "src/c.py"), (f_b0, "src/b.py"), (f_b_new, "src/b.py"), (f_c0, "src/c.py"), (c5, "src/z.py")), changed=("src/b.py",)),
        ]
        ev_stale_b = p2_cap.evaluate_p2_cap([*base_chain, _rec(h4, "codex", 0, 0, 4, True, (c1, f_b0, f_c0, c5), "2026-04-01T10:04:00Z", files=((c1, "src/c.py"), (f_b0, "src/b.py"), (f_c0, "src/c.py"), (c5, "src/z.py")), changed=("src/b.py",))], current_head_sha=h4, p2_round_limit=2)
        ev_honest_c = p2_cap.evaluate_p2_cap([*base_chain, _rec(h4, "codex", 0, 0, 4, True, (f_b0, f_b_new, f_c0, c5), "2026-04-01T10:04:00Z", files=((f_b0, "src/b.py"), (f_b_new, "src/b.py"), (f_c0, "src/c.py"), (c5, "src/z.py")), changed=("src/c.py",)), _rec(h5, "codex", 0, 0, 3, True, (f_b0, f_c0, c5), "2026-04-01T10:05:00Z", files=((f_b0, "src/b.py"), (f_c0, "src/c.py"), (c5, "src/z.py")), changed=("src/b.py",))], current_head_sha=h5, p2_round_limit=2)
        self.assertEqual(((ev_stale_b.eligible, ev_stale_b.counted_rounds, ev_stale_b.resolved_progress_count), (ev_honest_c.eligible, ev_honest_c.counted_rounds, ev_honest_c.resolved_progress_count)), ((False, 1, 0), (True, 2, 1)))
        # 4. Dogfood-style config with audit.p2_round_limit: 6 loads and validates cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            root_cfg = cfg_mod.load_config(write_dogfood_config(Path(tmp)))
        self.assertEqual((cfg_mod.validate_config(root_cfg), root_cfg["audit"]["p2_round_limit"], cfg_mod.p2_cap_config_from_config(root_cfg).p2_round_limit), ([], "6", 6))

    def test_issue_1305_same_file_churn_genuine_and_anti_gaming(self) -> None:
        def _trec(sha: str, items: Sequence[tuple[str, str, str]], ts: str, *, ci: bool = True, changed: tuple[str, ...] = ("src/upgrade.py",)) -> p2_cap.AuditRoundRecord:
            return p2_cap.AuditRoundRecord(sha, "codex", 0, 0, len(items), ci, tuple(f for f, _, _ in items), ts, tuple((f, p) for f, p, _ in items), changed, (), tuple((f, t) for f, _, t in items))

        # 1. Genuine same-file churn mirroring PR #1304 (3->4->4->4->4->5->4), including partially-redacted titles.
        round_titles = (
            ("Preserve helpers with quoted module names", "Check dispatcher markers in executable content", "Revalidate removal targets before deleting"),
            ("Detect dispatcher overlap from parsed fields", "Preserve Python helpers when [redacted] is quoted", "Preserve workflows dispatched by display name", "Revalidate each caller before writing"),
            ("Preserve workflows through folded YAML", "Resolve Python modules relative to tools dir", "Detect retained dispatchers using workflow run", "Identify migrated repos from uses field"),
            ("Preserve dependencies across shell continuations", "Detect dispatchers using valid workflow selector", "Preserve modules loaded through nested [redacted]", "Reject reusable workflow definitions with no jobs"),
            ("Preserve dependencies when flags precede name", "Preserve modules referenced by continued commands", "Keep command boundaries when detecting dispatchers", "Reject reusable workflows with invalid job definitions"),
            ("Preserve dispatch targets after quoted flag values", "Match workflow argument when detecting dispatchers", "Preserve modules spanning shell continuations", "Reject malformed reusable jobs before pruning", "Allow migration for non-authority local lane"),
            ("Preserve dispatch targets after quoted shell operators", "Require [redacted] to be the command executed", "Reject invalid reusable input declarations", "Preserve tool mirrors imported by repo code"),
        )
        churn_recs, fid_seq = [], 100
        for r_idx, titles in enumerate(round_titles, 1):
            items = tuple((_fid("codex", fid_seq + j), "src/upgrade.py", t) for j, t in enumerate(titles))
            fid_seq += len(titles)
            churn_recs.append(_trec(f"{r_idx:07x}" + "c" * 33, items, f"2026-04-02T10:{r_idx:02d}:00Z", changed=("src/upgrade.py", "tests/test_upgrade.py")))
        ev5 = p2_cap.evaluate_p2_cap(churn_recs[:5], current_head_sha=churn_recs[4].head_sha, p2_round_limit=6)
        ev6 = p2_cap.evaluate_p2_cap(churn_recs[:6], current_head_sha=churn_recs[5].head_sha, p2_round_limit=6)
        ev7 = p2_cap.evaluate_p2_cap(churn_recs, current_head_sha=churn_recs[-1].head_sha, p2_round_limit=6)
        self.assertEqual((ev5.eligible, ev5.counted_rounds, ev5.resolved_progress_count), (False, 5, 15))
        self.assertEqual((ev6.eligible, ev6.reason, ev6.counted_rounds, ev6.resolved_progress_count), (True, "p2_round_limit_reached", 6, 19))
        self.assertEqual((ev7.eligible, ev7.counted_rounds, ev7.resolved_progress_count), (True, 7, 24))

        # 2. Same-file churn across a skipped CI-fail intermediate round earns credit once CI passes.
        h1, h2, h3, h4, h5 = (f"{i:07x}" + "e" * 33 for i in range(1, 6))
        c1, c2, c3, c4, c5 = (_fid("codex", i) for i in range(201, 206))
        ci_skip = [
            _trec(h1, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T11:01:00Z", changed=("src/a.py",)),
            _trec(h2, ((c2, "src/a.py", "Fix beta edge case"),), "2026-04-02T11:02:00Z", ci=False, changed=("src/a.py",)),
            _trec(h3, ((c2, "src/a.py", "Fix beta edge case"),), "2026-04-02T11:03:00Z", ci=True, changed=("tests/t.py",)),
        ]
        self.assertEqual(p2_cap.evaluate_p2_cap(ci_skip, current_head_sha=h3, p2_round_limit=2).counted_rounds, 2)

        # 3. Anti-gaming: no-op repeat IDs, partial dummy-bug farming, same-title/reworded re-hash, and stub/redacted titles ALL earn 0 extra credit.
        anti_zero = (
            ("noop", [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T12:01:00Z", changed=("src/a.py",)), _trec(h2, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T12:02:00Z", changed=("src/a.py",))]),
            ("partial_dummy", [_trec(h1, ((c1, "src/a.py", "Real blocker issue"), (c2, "src/a.py", "Dummy warning one")), "2026-04-02T12:01:00Z", changed=("src/a.py",)), _trec(h2, ((c1, "src/a.py", "Real blocker issue"), (c3, "src/a.py", "Dummy warning two")), "2026-04-02T12:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Real blocker issue"), (c4, "src/a.py", "Dummy warning three")), "2026-04-02T12:03:00Z", changed=("src/a.py",))]),
            ("same_title", [_trec(h1, ((c1, "src/a.py", "Handle [redacted] safely"),), "2026-04-02T12:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Handle [redacted] safely"),), "2026-04-02T12:02:00Z", changed=("src/a.py",))]),
            ("reworded_minor", [_trec(h1, ((c1, "src/a.py", "Null deref on cache miss"),), "2026-04-02T12:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Null dereference on cache miss"),), "2026-04-02T12:02:00Z", changed=("src/a.py",))]),
            ("reworded_reorder", [_trec(h1, ((c1, "src/a.py", "Handle missing token safely"),), "2026-04-02T12:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Safely handle missing token"),), "2026-04-02T12:02:00Z", changed=("src/a.py",))]),
            ("stub_title", [_trec(h1, ((c1, "src/a.py", "Check [redacted]"),), "2026-04-02T12:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Fix [redacted]"),), "2026-04-02T12:02:00Z", changed=("src/a.py",))]),
            ("reloc_with_new", [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T14:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Fix beta edge case"), (c1, "src/b.py", "Fix alpha edge case")), "2026-04-02T14:02:00Z", changed=("src/a.py",))]),
            ("reloc_redacted_untouched", [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T14:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Fix beta edge case"), (c3, "src/b.py", "[redacted]")), "2026-04-02T14:02:00Z", changed=("src/a.py",))]),
        )
        for label, seq in anti_zero:
            ev = p2_cap.evaluate_p2_cap(seq, current_head_sha=seq[-1].head_sha, p2_round_limit=2)
            self.assertEqual((ev.eligible, ev.counted_rounds, ev.resolved_progress_count), (False, 1, 0), msg=label)

        # 4. Oscillation/reverts, strict-drop double-credit, untouched reintro, cleared-file churn, cross-file same-title isolation, and capped strict credit.
        osc_revert = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T13:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Fix beta edge case"),), "2026-04-02T13:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T13:03:00Z", changed=("src/a.py",)), _trec(h4, ((c2, "src/a.py", "Fix beta edge case"),), "2026-04-02T13:04:00Z", changed=("src/a.py",)), _trec(h5, ((c5, "src/a.py", "Fix alpha edge cases"),), "2026-04-02T13:05:00Z", changed=("src/a.py",))]
        revert_strict = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c4, "src/z.py", "Unrelated keeper")), "2026-04-02T13:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Fix beta edge case"), (c4, "src/z.py", "Unrelated keeper")), "2026-04-02T13:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"), (c4, "src/z.py", "Unrelated keeper")), "2026-04-02T13:03:00Z", changed=("src/a.py",)), _trec(h4, ((c4, "src/z.py", "Unrelated keeper"),), "2026-04-02T13:04:00Z", changed=("src/a.py",))]
        reintro_untouched = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T13:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Fix beta edge case"),), "2026-04-02T13:02:00Z", changed=("src/a.py",)), _trec(h3, ((c3, "src/a.py", "Fix gamma edge case"), (c1, "src/b.py", "Fix alpha edge case")), "2026-04-02T13:03:00Z", changed=("src/a.py",))]
        cleared_churn = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c2, "src/b.py", "Keep beta unresolved")), "2026-04-02T14:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/b.py", "Keep beta unresolved"),), "2026-04-02T14:02:00Z", changed=("src/a.py",)), _trec(h3, ((c3, "src/a.py", "Injected dummy one"), (c2, "src/b.py", "Keep beta unresolved")), "2026-04-02T14:03:00Z", changed=("src/a.py",)), _trec(h4, ((c4, "src/a.py", "Injected dummy two"), (c2, "src/b.py", "Keep beta unresolved")), "2026-04-02T14:04:00Z", changed=("src/a.py",)), _trec(h5, ((c2, "src/b.py", "Keep beta unresolved"),), "2026-04-02T14:05:00Z", changed=("src/a.py",))]
        diff_file_same = [_trec(h1, ((c1, "src/a.py", "Missing null check in parser"), (c2, "src/b.py", "Missing null check in parser")), "2026-04-02T15:01:00Z", changed=("src/a.py",)), _trec(h2, ((c3, "src/a.py", "Validate empty input path"), (c2, "src/b.py", "Missing null check in parser")), "2026-04-02T15:02:00Z", changed=("src/a.py",)), _trec(h3, ((c3, "src/a.py", "Validate empty input path"), (c4, "src/b.py", "Reject oversized payload")), "2026-04-02T15:03:00Z", changed=("src/b.py",))]
        strict_cap = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c2, "src/a.py", "Fix beta edge case"), (c5, "src/z.py", "Keep z")), "2026-04-02T15:01:00Z", changed=("src/a.py",)), _trec(h2, ((c3, "src/a.py", "Fix gamma edge case"), (c5, "src/z.py", "Keep z")), "2026-04-02T15:02:00Z", changed=("src/a.py",)), _trec(h3, ((c2, "src/a.py", "Fix beta edge case"), (c5, "src/z.py", "Keep z")), "2026-04-02T15:03:00Z", changed=("src/a.py",)), _trec(h4, ((c5, "src/z.py", "Keep z"),), "2026-04-02T15:04:00Z", changed=("src/a.py",))]
        strict_then_churn_revert = [*strict_cap[:3], _trec(h4, ((c4, "src/a.py", "Fix delta edge case"), (c5, "src/z.py", "Keep z")), "2026-04-02T15:04:00Z", changed=("src/a.py",))]
        mixed_cleared_churn = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c2, "src/b.py", "Fix beta edge case")), "2026-04-02T16:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/b.py", "Fix beta edge case"),), "2026-04-02T16:02:00Z", changed=("src/a.py",)), _trec(h3, ((c3, "src/a.py", "Injected dummy one"), (c2, "src/b.py", "Fix beta edge case")), "2026-04-02T16:03:00Z", changed=("src/a.py",)), _trec(h4, ((c4, "src/a.py", "Second unrelated lint warning"), (c5, "src/b.py", "Fix gamma edge case")), "2026-04-02T16:04:00Z", changed=("src/a.py", "src/b.py"))]
        persist_other = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c2, "src/b.py", "Keep beta unresolved")), "2026-04-02T16:01:00Z", changed=("src/a.py", "src/b.py")), _trec(h2, ((c3, "src/a.py", "Fix gamma edge case"), (c2, "src/b.py", "Keep beta unresolved")), "2026-04-02T16:02:00Z", changed=("src/a.py", "src/b.py"))]
        no_double_strict_churn = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c2, "src/b.py", "Fix beta edge case")), "2026-04-02T17:01:00Z", changed=("src/a.py",)), _trec(h2, ((c3, "src/a.py", "Fix gamma edge case"), (c2, "src/b.py", "Fix beta edge case")), "2026-04-02T17:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"), (c2, "src/b.py", "Fix beta edge case")), "2026-04-02T17:03:00Z", changed=("src/a.py",)), _trec(h4, ((c4, "src/b.py", "Validate token signature"),), "2026-04-02T17:04:00Z", changed=("src/a.py", "src/b.py"))]
        h6 = "6666666" + "9" * 33
        no_repeat_after_mixed = [*no_double_strict_churn, _trec(h5, ((c2, "src/b.py", "Fix beta edge case"),), "2026-04-02T17:05:00Z", changed=("src/b.py",)), _trec(h6, ((c5, "src/z.py", "Keep z"),), "2026-04-02T17:06:00Z", changed=("src/b.py",))]
        ev_mix, ev_nd, ev_nr = p2_cap.evaluate_p2_cap(mixed_cleared_churn, current_head_sha=h4, p2_round_limit=3), p2_cap.evaluate_p2_cap(no_double_strict_churn, current_head_sha=h4, p2_round_limit=3), p2_cap.evaluate_p2_cap(no_repeat_after_mixed, current_head_sha=h6, p2_round_limit=4)
        move_surviving = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c2, "src/b.py", "Keep beta surviving")), "2026-04-02T18:01:00Z", changed=("src/a.py", "src/b.py")), _trec(h2, ((c2, "src/a.py", "Keep beta surviving"),), "2026-04-02T18:02:00Z", changed=("src/a.py", "src/b.py"))]
        rehash_no_repeat = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c2, "src/a.py", "Missing null check")), "2026-04-02T19:01:00Z", changed=("src/a.py",)), _trec(h2, ((c3, "src/a.py", "Validate token signature"), (c4, "src/a.py", "Reject invalid schema")), "2026-04-02T19:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"), (c5, "src/a.py", "Handle empty config")), "2026-04-02T19:03:00Z", changed=("src/a.py",)), _trec(h4, ((c4, "src/a.py", "Handle empty config"),), "2026-04-02T19:04:00Z", changed=("src/a.py",))]
        rehash_cross_file = [*rehash_no_repeat[:3], _trec(h4, ((c4, "src/b.py", "Handle empty config"),), "2026-04-02T19:04:00Z", changed=("src/a.py", "src/b.py"))]
        c6 = _fid("codex", 6)
        rehash_carry_gap = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T20:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Validate token signature"),), "2026-04-02T20:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-02T20:03:00Z", changed=("src/a.py",)), _trec(h4, ((c3, "src/b.py", "Fix alpha edge case"),), "2026-04-02T20:04:00Z", changed=("src/a.py", "src/b.py")), _trec(h5, ((c4, "src/b.py", "Reject invalid schema"),), "2026-04-02T20:05:00Z", changed=("src/b.py",)), _trec(h6, ((c6, "src/b.py", "Fix alpha edge case"),), "2026-04-02T20:06:00Z", changed=("src/b.py",)), _trec("7777777" + "9" * 33, ((c5, "src/z.py", "Keep z"),), "2026-04-02T20:07:00Z", changed=("src/b.py",))]
        credited_reloc_no_double = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T10:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Validate token signature"), (c5, "src/z.py", "Keep z")), "2026-04-03T10:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T10:03:00Z", changed=("src/a.py",)), _trec(h4, ((c1, "src/b.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T10:04:00Z", changed=("src/a.py",)), _trec(h5, ((c3, "src/b.py", "Injected dummy issue"), (c5, "src/z.py", "Keep z")), "2026-04-03T10:05:00Z", changed=("src/b.py",)), _trec(h6, ((c5, "src/z.py", "Keep z"),), "2026-04-03T10:06:00Z", changed=("src/b.py",))]
        strict_drop_reloc_no_double = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T11:01:00Z", changed=("src/a.py",)), _trec(h2, ((c5, "src/z.py", "Keep z"),), "2026-04-03T11:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T11:03:00Z", changed=("src/a.py",)), _trec(h4, ((c1, "src/b.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T11:04:00Z", changed=("src/a.py",)), _trec(h5, ((c5, "src/z.py", "Keep z"),), "2026-04-03T11:05:00Z", changed=("src/b.py",))]
        shared_src_dst_cred = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Validate token signature"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"), (c3, "src/a.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:03:00Z", changed=("src/a.py",)), _trec(h4, ((c1, "src/b.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:04:00Z", changed=("src/a.py",)), _trec(h5, ((c3, "src/b.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:05:00Z", changed=("src/a.py", "src/b.py"))]
        shared_src_dst_genuine = [*shared_src_dst_cred[:4], _trec(h5, ((c1, "src/b.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:05:00Z", changed=("src/b.py",))]
        shared_src_dst_rehash = [*shared_src_dst_cred[:4], _trec(h5, ((c6, "src/b.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:05:00Z", changed=("src/b.py",))]
        cred_move_no_restore = [*shared_src_dst_cred[:4], _trec(h5, ((c1, "src/c.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c4, "src/b.py", "Injected dummy issue"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:05:00Z", changed=("src/b.py", "src/c.py")), _trec(h6, ((c1, "src/c.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:06:00Z", changed=("src/b.py",))]
        h7 = "7777777" + "8" * 33
        cred_move_back_fix = [*shared_src_dst_cred[:4], _trec(h5, ((c1, "src/c.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:05:00Z", changed=("src/b.py", "src/c.py")), _trec(h6, ((c1, "src/b.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:06:00Z", changed=("src/b.py", "src/c.py")), _trec(h7, ((c1, "src/b.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T12:07:00Z", changed=("src/b.py",))]
        cred_chain_no_double_sub = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T13:01:00Z", changed=("src/a.py",)), _trec(h2, ((c5, "src/z.py", "Keep z"),), "2026-04-03T13:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/b.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T13:03:00Z", changed=("src/b.py",)), _trec(h4, ((c1, "src/c.py", "Fix alpha edge case"), (c3, "src/c.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T13:04:00Z", changed=("src/b.py",)), _trec(h5, ((c1, "src/c.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T13:05:00Z", changed=("src/b.py", "src/c.py"))]
        cred_move_existing_fix = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c4, "src/d.py", "Clean existing file"), (c5, "src/z.py", "Keep z")), "2026-04-03T14:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Validate token signature"), (c5, "src/z.py", "Keep z")), "2026-04-03T14:02:00Z", changed=("src/a.py", "src/d.py")), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"), (c3, "src/a.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T14:03:00Z", changed=("src/a.py",)), _trec(h4, ((c1, "src/b.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T14:04:00Z", changed=("src/a.py",)), _trec(h5, ((c1, "src/d.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T14:05:00Z", changed=("src/b.py", "src/d.py"))]
        cred_uncred_shared_existing = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"), (c5, "src/z.py", "Keep z")), "2026-04-03T15:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Validate token signature"), (c5, "src/z.py", "Keep z")), "2026-04-03T15:02:00Z", changed=("src/a.py",)), _trec(h3, ((c1, "src/a.py", "Fix alpha edge case"), (c3, "src/a.py", "Reject invalid schema"), (c4, "src/b.py", "Preexisting b issue"), (c5, "src/z.py", "Keep z")), "2026-04-03T15:03:00Z", changed=("src/a.py", "src/b.py")), _trec(h4, ((c1, "src/b.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c4, "src/b.py", "Preexisting b issue"), (c5, "src/z.py", "Keep z")), "2026-04-03T15:04:00Z", changed=("src/a.py",)), _trec(h5, ((c1, "src/b.py", "Fix alpha edge case"), (c3, "src/b.py", "Reject invalid schema"), (c5, "src/z.py", "Keep z")), "2026-04-03T15:05:00Z", changed=("src/b.py",))]
        reloc_fuzzy_title = [_trec(h1, ((c1, "src/a.py", "Validate webhook payload signature"), (c5, "src/z.py", "Keep z")), "2026-04-03T16:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/b.py", "Validate webhook payload signatures"), (c5, "src/z.py", "Keep z")), "2026-04-03T16:02:00Z", changed=("src/a.py",))]
        churn_partial_redacted = [_trec(h1, ((c1, "src/a.py", "Fix alpha edge case"),), "2026-04-03T17:01:00Z", changed=("src/a.py",)), _trec(h2, ((c2, "src/a.py", "Validate token signature"), (c3, "src/b.py", "Handle [redacted] safely")), "2026-04-03T17:02:00Z", changed=("src/a.py",))]
        self.assertEqual((ev_mix.counted_rounds, ev_mix.resolved_progress_count, ev_nd.counted_rounds, ev_nd.resolved_progress_count, ev_nr.counted_rounds, ev_nr.resolved_progress_count, p2_cap.evaluate_p2_cap(persist_other, current_head_sha=h2, p2_round_limit=2).counted_rounds, p2_cap.evaluate_p2_cap(move_surviving, current_head_sha=h2, p2_round_limit=2).counted_rounds, p2_cap.evaluate_p2_cap(rehash_no_repeat, current_head_sha=h4, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(rehash_cross_file, current_head_sha=h4, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(rehash_carry_gap, current_head_sha="7777777" + "9" * 33, p2_round_limit=4).counted_rounds, p2_cap.evaluate_p2_cap(credited_reloc_no_double, current_head_sha=h6, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(strict_drop_reloc_no_double, current_head_sha=h5, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(shared_src_dst_cred, current_head_sha=h5, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(shared_src_dst_genuine, current_head_sha=h5, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(shared_src_dst_rehash, current_head_sha=h5, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(cred_move_no_restore, current_head_sha=h6, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(cred_move_back_fix, current_head_sha=h7, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(cred_chain_no_double_sub, current_head_sha=h5, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(cred_move_existing_fix, current_head_sha=h5, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(cred_uncred_shared_existing, current_head_sha=h5, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(reloc_fuzzy_title, current_head_sha=h2, p2_round_limit=2).counted_rounds, p2_cap.evaluate_p2_cap(churn_partial_redacted, current_head_sha=h2, p2_round_limit=2).counted_rounds), (3, 2, 3, 2, 3, 2, 2, 2, 2, 2, 2, 2, 2, 2, 3, 3, 2, 3, 3, 3, 3, 1, 1))
        self.assertEqual(tuple(p2_cap.evaluate_p2_cap(s, current_head_sha=s[-1].head_sha, p2_round_limit=3).counted_rounds for s in (osc_revert, revert_strict, reintro_untouched, cleared_churn, diff_file_same, strict_cap, strict_then_churn_revert)), (2, 2, 2, 2, 3, 3, 2))

    def test_conditional_ci_workflow_matching_and_validation(self) -> None:
        wfs = [
            {"path": ".github/workflows/docs.yml", "paths": ["docs/**", "!docs/internal/**"]},
            {"path": ".github/workflows/py.yml", "paths": ["**/*.py"]},
            {"path": ".github/workflows/src-tests.yml", "paths": ["src/**/test_*.py"]},
            {"path": ".github/workflows/not-docs.yml", "paths_ignore": ["docs/**", "!docs/important.md"]},
            {"path": ".github/workflows/rel.yml", "branches": ["release/*"]},
            {"path": ".github/workflows/not-ghp.yml", "branches_ignore": ["gh-pages"]},
            {"path": ".github/workflows/main-be.yml", "branches": ["main"], "paths": ["backend/**"]},
        ]
        m = p2_gate_bridge._matching_conditional_ci_workflows
        self.assertEqual(m(wfs, base_ref="main", changed_files=("docs/guide.md",)), (".github/workflows/docs.yml", ".github/workflows/not-ghp.yml"))
        self.assertEqual(m(wfs, base_ref="main", changed_files=("docs/internal/a.md",)), (".github/workflows/not-ghp.yml",))
        self.assertEqual(m(wfs, base_ref="main", changed_files=("docs/important.md",)), (".github/workflows/docs.yml", ".github/workflows/not-docs.yml", ".github/workflows/not-ghp.yml"))
        self.assertEqual(m(wfs, base_ref="main", changed_files=("app.py",)), (".github/workflows/py.yml", ".github/workflows/not-docs.yml", ".github/workflows/not-ghp.yml"))
        self.assertEqual(m(wfs, base_ref="main", changed_files=("src/test_a.py",)), (".github/workflows/py.yml", ".github/workflows/src-tests.yml", ".github/workflows/not-docs.yml", ".github/workflows/not-ghp.yml"))
        self.assertEqual(m(wfs, base_ref="main", changed_files=("backend/api.go",)), (".github/workflows/not-docs.yml", ".github/workflows/not-ghp.yml", ".github/workflows/main-be.yml"))
        self.assertEqual(m(wfs, base_ref="release/v1", changed_files=("backend/api.go",)), (".github/workflows/not-docs.yml", ".github/workflows/rel.yml", ".github/workflows/not-ghp.yml"))
        self.assertEqual(m(wfs, base_ref="gh-pages", changed_files=()), ())
        self.assertEqual((m([{"path": ".github/workflows/docs.yml", "paths": ["docs/**"]}], base_ref="main", changed_files=(" docs/a.md",)), m([{"path": ".github/workflows/docs.yml", "paths": ["docs/*.md"]}], base_ref="main", changed_files=("docs/a.md ",))), ((), ()))
        # Non-segment ** does not make literal '/' optional; repeated /**/**/ segments collapse cleanly.
        self.assertEqual((m([{"path": ".github/workflows/a.yml", "paths": ["foo**/bar.py"]}], base_ref="main", changed_files=("foobar.py",)), m([{"path": ".github/workflows/a.yml", "paths": ["foo**/bar.py"]}], base_ref="main", changed_files=("foox/y/bar.py",)), m([{"path": ".github/workflows/a.yml", "paths": ["a**/**b"]}], base_ref="main", changed_files=("ab",)), m([{"path": ".github/workflows/a.yml", "paths": ["a/**/**/b"]}], base_ref="main", changed_files=("a/b",))), ((), (".github/workflows/a.yml",), (), (".github/workflows/a.yml",)))
        # Branch mismatch does not require changed_files; missing changed_files or missing base_ref when needed fails closed (None).
        rel_be = [{"path": ".github/workflows/rel-be.yml", "branches": ["release/*"], "paths": ["backend/**"]}]
        self.assertEqual(m(rel_be, base_ref="main", changed_files=None), ())
        self.assertIsNone(m(rel_be, base_ref="release/v1", changed_files=None))
        self.assertIsNone(m(rel_be, base_ref=None, changed_files=("backend/api.go",)))
        self.assertIsNone(m([{"path": ".github/workflows/docs.yml", "paths": ["docs/**"]}], base_ref="main", changed_files=None))
        # Strict validation rejects malformed descriptors in both matching and parse_p2_cap_json.
        for bad_cond in (
            "not-a-list", [{"path": ".github/workflows/a.yml"}], [{"path": "scripts/a.yml", "paths": ["src/**"]}],
            [{"path": ".github/workflows/a.yml", "paths": ["src/**"], "paths_ignore": ["docs/**"]}],
            [{"path": ".github/workflows/a.yml", "branches": ["main"], "branches_ignore": ["dev"]}],
            *([{"path": ".github/workflows/a.yml", "paths": [p]}] for p in ("src/[a-z].py", "src/a?.py", "/abs/path", "../escape", "!!neg", "!docs/**")),
            [{"path": ".github/workflows/a.yml", "paths": ["src/**"], "unknown": 1}],
            [{"path": ".github/workflows/a.yml", "paths": ["a/**"]}, {"path": ".github/workflows/a.yml", "paths": ["b/**"]}],
        ):
            self.assertIsNone(m(bad_cond, base_ref="main", changed_files=("src/a.py",)), msg=bad_cond)  # type: ignore[arg-type]
            self.assertIsNone(p2_gate_bridge.parse_p2_cap_json({"p2_round_limit": 6, "conditional_ci_workflows": bad_cond}), msg=bad_cond)
        self.assertIsNone(p2_gate_bridge.parse_p2_cap_json({"p2_round_limit": 6, "ci_discovery_incomplete": "yes"}))
        # Renamed files require valid previous_filename; invalid/missing previous_filename fails closed.
        for bad_items in ([{"filename": "src/new.py", "status": "renamed"}], [{"filename": "src/new.py", "status": "renamed", "previous_filename": None}], [{"filename": "src/new.py", "status": "renamed", "previous_filename": "   "}], [{"filename": "src/new.py", "previous_filename": 123}], [{"filename": "src/new.py", "previous_filename": "bad\npath"}]):
            self.assertIsNone(p2_gate_bridge._extract_file_paths(bad_items), msg=bad_items)
        self.assertEqual(p2_gate_bridge._extract_file_paths([{"filename": "src/new.py", "status": "renamed", "previous_filename": "backend/old.py"}]), ("backend/old.py", "src/new.py"))
        valid_json = p2_gate_bridge.p2_cap_json_from_config(cfg_mod.load_config(STARTER_CONFIG), ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=wfs[:1])
        self.assertEqual(json.loads(valid_json)["conditional_ci_workflows"], wfs[:1])
        self.assertIsNotNone(p2_gate_bridge.parse_p2_cap_json(valid_json))


    def test_single_lane_p2_convergence_and_fail_closed_invariants(self) -> None:
        from code_mower import p2_graduation

        def _pair(rounds: int, *, peer_p2_at: set[int] = frozenset(), ci_fail_at: set[int] = frozenset(), p1_at: set[int] = frozenset()) -> list[p2_cap.AuditRoundRecord]:
            out: list[p2_cap.AuditRoundRecord] = []
            for i in range(1, rounds + 1):
                sha, ts, chg = f"{i:07x}" + "9" * 33, f"2026-04-03T10:{i:02d}:00Z", (f"src/f{i - 1}.py",) if i > 1 else ("src/f1.py",)
                ci_ok = i not in ci_fail_at
                f1, f2 = _fid("codex", i), _fid("codex", i + 1)
                out.append(_rec(sha, "codex", 0, 1 if i in p1_at else 0, 2, ci_ok, (f1, f2), ts, files=((f1, f"src/f{i}.py"), (f2, f"src/f{i + 1}.py")), changed=chg))
                if i in peer_p2_at:
                    pf = _fid("claude", i)
                    out.append(_rec(sha, "claude", 0, 0, 1, ci_ok, (pf,), ts, files=((pf, f"src/p{i}.py"),), changed=chg))
                else:
                    out.append(_rec(sha, "claude", 0, 0, 0, ci_ok, (), ts, files=(), changed=chg))
            return out

        r3 = _pair(3)
        head3 = r3[-1].head_sha
        for limit in (4, 6):
            ev = p2_cap.evaluate_p2_cap(r3, current_head_sha=head3, p2_round_limit=limit, required_lanes=("codex", "claude"))
            self.assertEqual((ev.eligible, ev.reason, ev.counted_rounds, ev.limit), (True, "p2_single_lane_convergence_reached", 3, 3))
        # execute_p2_graduation accepts single-lane convergence in dry-run (fail-closed on require_owner=True).
        ev3 = p2_cap.evaluate_p2_cap(r3, current_head_sha=head3, p2_round_limit=4, required_lanes=("codex", "claude"))
        fake_io = type("_IO", (), {"find_open_followup_issue": staticmethod(lambda *_a, **_k: None)})()
        self.assertEqual(p2_graduation.execute_p2_graduation(ev3, repo="owner/repo", pr_number=1, head_sha=head3, followup_issue_config="auto", io=fake_io, dry_run=True).action, "dry_run")
        # Regulated / require_owner=True never auto-graduates early; stays below_p2_round_limit until full cap.
        ev3_owner = p2_cap.evaluate_p2_cap(r3, current_head_sha=head3, p2_round_limit=6, require_owner=True, required_lanes=("codex", "claude"))
        self.assertEqual((ev3_owner.eligible, ev3_owner.owner_decision_required, ev3_owner.reason), (False, False, "below_p2_round_limit"))
        # Single required lane or omitted required_lanes never triggers single-lane convergence.
        r3_only = _progress_rounds(3, lane="codex")
        for req in (None, ("codex",)):
            ev_single = p2_cap.evaluate_p2_cap(r3_only, current_head_sha=r3_only[-1].head_sha, p2_round_limit=4, required_lanes=req)
            self.assertEqual((ev_single.eligible, ev_single.reason), (False, "below_p2_round_limit"))
        # Any round with 2+ lanes having P2 in the trailing 3 falls back to full p2_round_limit; 3 clean trailing rounds after a 2-lane round converge at round 4 (< 6).
        for bad_idx in (1, 2, 3):
            r_both = _pair(3, peer_p2_at={bad_idx})
            ev_both = p2_cap.evaluate_p2_cap(r_both, current_head_sha=r_both[-1].head_sha, p2_round_limit=6, required_lanes=("codex", "claude"))
            self.assertEqual((ev_both.eligible, ev_both.reason), (False, "below_p2_round_limit"))
        r4_after_both = _pair(4, peer_p2_at={1})
        ev_r4 = p2_cap.evaluate_p2_cap(r4_after_both, current_head_sha=r4_after_both[-1].head_sha, p2_round_limit=6, required_lanes=("codex", "claude"))
        self.assertEqual((ev_r4.eligible, ev_r4.reason, ev_r4.counted_rounds, ev_r4.limit), (True, "p2_single_lane_convergence_reached", 4, 3))
        # Intermediate CI failure or P1 breaks the consecutive streak; P1/CI-fail on head still fails closed.
        for kw in ({"ci_fail_at": {3}}, {"p1_at": {3}}):
            r4_brk = _pair(4, **kw)
            ev_brk = p2_cap.evaluate_p2_cap(r4_brk, current_head_sha=r4_brk[-1].head_sha, p2_round_limit=6, required_lanes=("codex", "claude"))
            self.assertEqual((ev_brk.eligible, ev_brk.reason), (False, "below_p2_round_limit"))
        self.assertEqual(p2_cap.evaluate_p2_cap(r3, current_head_sha=head3, p2_round_limit=4, required_lanes=("codex", "claude"), current_ci_passed=False).reason, "ci_not_passed")
        r3_p1_head = _pair(3, p1_at={3})
        self.assertEqual(p2_cap.evaluate_p2_cap(r3_p1_head, current_head_sha=r3_p1_head[-1].head_sha, p2_round_limit=4, required_lanes=("codex", "claude")).reason, "p0_or_p1_present")
        # Anti-gaming: 2 no-op pushes after round 1 do not earn single-lane convergence; a no-progress head also breaks an existing streak.
        c1, c2 = _fid("codex", 1), _fid("codex", 2)
        noop3 = [rec for i in range(1, 4) for rec in (_rec(f"{i:07x}" + "7" * 33, "codex", 0, 0, 2, True, (c1, c2), f"2026-04-03T11:{i:02d}:00Z"), _rec(f"{i:07x}" + "7" * 33, "claude", 0, 0, 0, True, (), f"2026-04-03T11:{i:02d}:00Z", files=()))]
        self.assertEqual(p2_cap.evaluate_p2_cap(noop3, current_head_sha=noop3[-1].head_sha, p2_round_limit=4, required_lanes=("codex", "claude")).reason, "below_p2_round_limit")
        noop_tail_sha = "0000004" + "9" * 33
        r3_then_noop = [*r3, _rec(noop_tail_sha, "codex", 0, 0, 2, True, (_fid("codex", 3), _fid("codex", 4)), "2026-04-03T10:04:00Z", files=((_fid("codex", 3), "src/f3.py"), (_fid("codex", 4), "src/f4.py")), changed=("src/f3.py",)), _rec(noop_tail_sha, "claude", 0, 0, 0, True, (), "2026-04-03T10:04:00Z", files=(), changed=("src/f3.py",))]
        self.assertEqual(p2_cap.evaluate_p2_cap(r3_then_noop, current_head_sha=noop_tail_sha, p2_round_limit=4, required_lanes=("codex", "claude")).reason, "below_p2_round_limit")
        # Alternating blocking lanes (codex -> claude -> codex) do not qualify as single-lane convergence.
        a1, a2, a3 = "0000001" + "6" * 33, "0000002" + "6" * 33, "0000003" + "6" * 33
        alt3 = [
            _rec(a1, "codex", 0, 0, 1, True, (_fid("codex", 1),), "2026-04-03T12:01:00Z", files=((_fid("codex", 1), "src/a.py"),), changed=("src/a.py",)),
            _rec(a1, "claude", 0, 0, 0, True, (), "2026-04-03T12:01:00Z", files=(), changed=("src/a.py",)),
            _rec(a2, "codex", 0, 0, 0, True, (), "2026-04-03T12:02:00Z", files=(), changed=("src/a.py",)),
            _rec(a2, "claude", 0, 0, 1, True, (_fid("claude", 2),), "2026-04-03T12:02:00Z", files=((_fid("claude", 2), "src/b.py"),), changed=("src/a.py",)),
            _rec(a3, "codex", 0, 0, 1, True, (_fid("codex", 3),), "2026-04-03T12:03:00Z", files=((_fid("codex", 3), "src/c.py"),), changed=("src/b.py",)),
            _rec(a3, "claude", 0, 0, 0, True, (), "2026-04-03T12:03:00Z", files=(), changed=("src/b.py",)),
        ]
        self.assertEqual(p2_cap.evaluate_p2_cap(alt3, current_head_sha=a3, p2_round_limit=4, required_lanes=("codex", "claude")).reason, "below_p2_round_limit")
        # Solo 2-round cap and 2-round single-lane convergence graduate at round 2; invalid threshold fails closed.
        self.assertEqual(
            (
                p2_cap.single_lane_p2_convergence_rounds("solo"),
                p2_cap.single_lane_p2_convergence_rounds("SOLO"),
                p2_cap.single_lane_p2_convergence_rounds("team"),
                p2_cap.single_lane_p2_convergence_rounds("regulated"),
                p2_cap.single_lane_p2_convergence_rounds(None),
            ),
            (2, 2, 3, 3, 3),
        )
        r2 = _pair(2)
        head2 = r2[-1].head_sha
        ev_solo_default = p2_cap.evaluate_p2_cap(r2, current_head_sha=head2, p2_round_limit=2, required_lanes=("codex", "claude"), single_lane_convergence_rounds=2)
        ev_solo_cap4 = p2_cap.evaluate_p2_cap(r2, current_head_sha=head2, p2_round_limit=4, required_lanes=("codex", "claude"), single_lane_convergence_rounds=2)
        ev_team_cap4 = p2_cap.evaluate_p2_cap(r2, current_head_sha=head2, p2_round_limit=4, required_lanes=("codex", "claude"))
        ev_solo_both = p2_cap.evaluate_p2_cap(_pair(2, peer_p2_at={2}), current_head_sha=head2, p2_round_limit=4, required_lanes=("codex", "claude"), single_lane_convergence_rounds=2)
        self.assertEqual(
            (
                (ev_solo_default.eligible, ev_solo_default.reason, ev_solo_default.counted_rounds, ev_solo_default.limit),
                (ev_solo_cap4.eligible, ev_solo_cap4.reason, ev_solo_cap4.counted_rounds, ev_solo_cap4.limit),
                (ev_team_cap4.eligible, ev_team_cap4.reason),
                (ev_solo_both.eligible, ev_solo_both.reason),
            ),
            ((True, "p2_round_limit_reached", 2, 2), (True, "p2_single_lane_convergence_reached", 2, 2), (False, "below_p2_round_limit"), (False, "below_p2_round_limit")),
        )
        for bad_conv in (0, -1, True):
            with self.assertRaises(ValueError):
                p2_cap.evaluate_p2_cap(r2, current_head_sha=head2, p2_round_limit=4, single_lane_convergence_rounds=bad_conv)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
