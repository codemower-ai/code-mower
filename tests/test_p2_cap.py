"""Unit tests for audit.p2_round_limit config schema and P2 cap evaluator (#1252)."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from code_mower import config as cfg_mod
from code_mower import p2_cap

STARTER_CONFIG = Path(__file__).resolve().parents[1] / "src" / "code_mower" / "templates" / "code-mower.example.yml"


def _fid(lane: str, n: int) -> str:
    return f"{lane.replace('_', '-')}:{n:08x}"


def _rec(
    sha: str, lane: str, p0: int, p1: int, p2: int, ci: bool, fids: tuple[str, ...], ts: str,
    *, files: tuple[tuple[str, str], ...] | None = None, changed: tuple[str, ...] = ("src/app.py",),
) -> p2_cap.AuditRoundRecord:
    ff = tuple((f, "src/app.py") for f in fids) if files is None else files
    return p2_cap.AuditRoundRecord(sha, lane, p0, p1, p2, ci, fids, ts, ff, changed)


def _progress_rounds(count: int, *, lane: str = "codex", start_hour: int = 10) -> list[p2_cap.AuditRoundRecord]:
    return [
        _rec(f"{i:07x}" + "a" * 33, lane, 0, 0, 2, True, (_fid(lane, i), _fid(lane, i + 1)), f"2026-04-01T{start_hour + i:02d}:00:00Z")
        for i in range(1, count + 1)
    ]


class P2CapConfigTests(unittest.TestCase):
    def test_defaults_backward_compat_and_yaml_round_trip(self) -> None:
        base = cfg_mod.load_config(STARTER_CONFIG)
        self.assertEqual((cfg_mod.validate_config(base), cfg_mod.p2_cap_config_from_config(base)), ([], cfg_mod.P2CapConfig(6, False, "auto")))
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
    def test_threshold_null_cap_and_require_owner_modes(self) -> None:
        ev5 = p2_cap.evaluate_p2_cap(_progress_rounds(5), p2_round_limit=6)
        self.assertEqual((ev5.eligible, ev5.reason, ev5.counted_rounds, ev5.resolved_progress_count), (False, "below_p2_round_limit", 5, 4))
        rounds6 = _progress_rounds(6)
        ev6 = p2_cap.evaluate_p2_cap(rounds6, p2_round_limit=6, require_owner=False)
        self.assertEqual((ev6.eligible, ev6.owner_decision_required, ev6.reason, ev6.counted_rounds, ev6.resolved_progress_count, ev6.remaining_finding_ids), (True, False, "p2_round_limit_reached", 6, 5, (_fid("codex", 6), _fid("codex", 7))))
        ev6_owner = p2_cap.evaluate_p2_cap(rounds6, p2_round_limit=6, require_owner=True)
        self.assertEqual((ev6_owner.eligible, ev6_owner.owner_decision_required, ev6_owner.reason, ev6_owner.require_owner), (False, True, "owner_decision_required", True))
        ev_null = p2_cap.evaluate_p2_cap(rounds6, p2_round_limit=None)
        self.assertEqual((ev_null.eligible, ev_null.reason, ev_null.limit, ev_null.counted_rounds), (False, "p2_round_limit_disabled", None, 6))
        self.assertEqual((p2_cap.evaluate_p2_cap([]).eligible, p2_cap.evaluate_p2_cap([]).reason), (False, "current_head_not_audited"))

    def test_hard_p0_p1_ci_and_required_lane_safety_floor(self) -> None:
        base6, claude6 = _progress_rounds(6, lane="codex"), _progress_rounds(6, lane="claude_audit")
        head = base6[-1].head_sha
        for bad_rec, expected in (
            (_rec(head, "claude_audit", 1, 0, 1, True, (_fid("claude", 6),), "2026-04-01T16:05:00Z"), "p0_or_p1_present"),
            (_rec(head, "claude_audit", 0, 1, 1, True, (_fid("claude", 6),), "2026-04-01T16:05:00Z"), "p0_or_p1_present"),
            (_rec(head, "claude_audit", 0, 0, 1, False, (_fid("claude", 6),), "2026-04-01T16:05:00Z"), "ci_not_passed"),
        ):
            ev = p2_cap.evaluate_p2_cap([*base6, *claude6[:-1], bad_rec], p2_round_limit=6, required_lanes=("codex", "claude_audit"))
            self.assertEqual((ev.eligible, ev.reason), (False, expected))
        self.assertEqual(p2_cap.evaluate_p2_cap(base6, p2_round_limit=6, current_ci_passed=False).reason, "ci_not_passed")
        self.assertEqual(p2_cap.evaluate_p2_cap(base6, p2_round_limit=6, required_lanes=("codex", "claude_audit")).reason, "missing_required_lanes")
        self.assertEqual(p2_cap.evaluate_p2_cap([*base6, _rec("7777777" + "a" * 33, "codex", 0, 0, 0, True, (), "2026-04-01T17:00:00Z")], p2_round_limit=6).reason, "no_p2_findings")
        self.assertTrue(p2_cap.evaluate_p2_cap([_rec("0000001" + "a" * 33, "codex", 1, 0, 1, True, (_fid("codex", 99),), "2026-04-01T09:00:00Z"), *base6], p2_round_limit=6).eligible)

    def test_anti_gaming_rephrasing_fingerprints_lanes_and_ordering(self) -> None:
        c1, c2, l1 = _fid("codex", 1), _fid("codex", 2), _fid("claude", 1)
        # No-op spam, duplicate SHA, failed CI do not count; real touched-file resolution does.
        recs = [
            _rec("1111111" + "a" * 33, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:00:00Z"),
            _rec("1111111" + "A" * 33, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:01:00Z"),
            *[_rec(f"{i:07x}" + "b" * 33, "codex", 0, 0, 2, True, (c1, c2), f"2026-04-01T10:{i:02d}:00Z") for i in range(2, 8)],
            _rec("8888888" + "b" * 33, "codex", 0, 0, 1, False, (c2,), "2026-04-01T11:00:00Z"),
            _rec("9999999" + "b" * 33, "codex", 0, 0, 1, True, (c2,), "2026-04-01T12:00:00Z"),
        ]
        ev = p2_cap.evaluate_p2_cap(list(reversed(recs)), p2_round_limit=6)
        self.assertEqual((ev.eligible, ev.counted_rounds, ev.resolved_progress_count, ev.remaining_finding_ids), (False, 2, 1, (c2,)))

        # Title rephrasing on untouched file & missing file attribution earn 0 credit.
        rephrase = [
            _rec("1111111" + "1" * 33, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z", files=((c1, "src/a.py"),), changed=("src/a.py",)),
            _rec("2222222" + "1" * 33, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:02:00Z", files=((c2, "src/a.py"),), changed=("README.md",)),
            _rec("3333333" + "1" * 33, "codex", 0, 0, 1, True, (_fid("codex", 3),), "2026-04-01T10:03:00Z", files=(), changed=("src/a.py",)),
        ]
        self.assertEqual((p2_cap.evaluate_p2_cap(rephrase, p2_round_limit=2).counted_rounds, p2_cap.evaluate_p2_cap(rephrase, p2_round_limit=2).reason), (1, "incomplete_finding_ids"))

        # Positional fallback IDs (F1/F2) cannot earn progress or graduate.
        pos = [_rec(f"{i:07x}" + "c" * 33, "codex", 0, 0, 1, True, (f"F{i}",), f"2026-04-01T17:{i:02d}:00Z") for i in range(1, 7)]
        self.assertEqual((p2_cap.evaluate_p2_cap(pos, p2_round_limit=2).counted_rounds, p2_cap.evaluate_p2_cap([*_progress_rounds(6), pos[0]], p2_round_limit=6).reason), (0, "incomplete_finding_ids"))

        # Zero-credit baseline advance ({c1}->{c1,c2}->{c1} credits c2 once) & oscillation {c1}<->{c2} stops crediting.
        add_fix = [_rec(f"{i:07x}" + "f" * 33, "codex", 0, 0, 2 if i % 2 == 0 else 1, True, (c1, c2) if i % 2 == 0 else (c1,), f"2026-04-01T10:{i:02d}:00Z") for i in range(1, 6)]
        self.assertEqual((p2_cap.evaluate_p2_cap(add_fix, p2_round_limit=3).counted_rounds, p2_cap.evaluate_p2_cap(add_fix, p2_round_limit=3).resolved_progress_count), (2, 1))
        osc = [_rec(f"{i:07x}" + "d" * 33, "codex", 0, 0, 1, True, (c1 if i % 2 else c2,), f"2026-04-01T10:{i:02d}:00Z") for i in range(1, 7)]
        self.assertEqual((p2_cap.evaluate_p2_cap(osc, p2_round_limit=6).counted_rounds, p2_cap.evaluate_p2_cap(osc, p2_round_limit=6).resolved_progress_count), (3, 2))

        # Missing lane on later head earns 0 credit; explicit p2=0 on that lane earns credit.
        h1, h2, h3 = "1111111" + "9" * 33, "2222222" + "9" * 33, "3333333" + "9" * 33
        miss = [_rec(h1, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z"), _rec(h1, "claude_audit", 0, 0, 1, True, (l1,), "2026-04-01T10:01:00Z"), _rec(h2, "claude_audit", 0, 0, 1, True, (l1,), "2026-04-01T10:02:00Z")]
        self.assertEqual(p2_cap.evaluate_p2_cap(miss, p2_round_limit=2).counted_rounds, 1)
        res_lane = [*miss, _rec(h3, "codex", 0, 0, 0, True, (), "2026-04-01T10:03:00Z"), _rec(h3, "claude_audit", 0, 0, 1, True, (l1,), "2026-04-01T10:03:00Z")]
        self.assertEqual((p2_cap.evaluate_p2_cap(res_lane, p2_round_limit=2).eligible, p2_cap.evaluate_p2_cap(res_lane, p2_round_limit=2).counted_rounds), (True, 2))

        # Undated historical excluded; ambiguous current-head ordering fails closed (both directions); Z vs +00:00 ties by index.
        sha = "abcdef1" + "e" * 33
        self.assertEqual(p2_cap.evaluate_p2_cap([_rec("9999991" + "e" * 33, "codex", 0, 0, 1, True, (_fid("codex", 77),), ""), *_progress_rounds(5)], p2_round_limit=6, current_head_sha=_progress_rounds(5)[-1].head_sha).counted_rounds, 5)
        self.assertEqual(p2_cap.evaluate_p2_cap([*_progress_rounds(6), _rec(sha, "codex", 0, 1, 1, True, (c1,), "")], p2_round_limit=6).reason, "current_head_sha_required")
        for r1, r2 in ((_rec(sha, "codex", 0, 0, 1, True, (c1,), "2026-04-01T16:00:00Z"), _rec(sha, "codex", 0, 1, 1, True, (c1,), "")), (_rec(sha, "codex", 0, 1, 1, True, (c1,), "2026-04-01T16:00:00Z"), _rec(sha, "codex", 0, 0, 1, True, (c1,), ""))):
            self.assertEqual(p2_cap.evaluate_p2_cap([*_progress_rounds(5), r1, r2], p2_round_limit=6, current_head_sha=sha).reason, "ambiguous_current_head_order")
        self.assertEqual(p2_cap.evaluate_p2_cap([*_progress_rounds(5), _rec(sha, "codex", 0, 0, 1, True, (c1,), "2026-04-01T16:00:00Z"), _rec(sha, "codex", 0, 1, 1, True, (c1,), "2026-04-01T16:00:00+00:00")], p2_round_limit=6, current_head_sha=sha).reason, "p0_or_p1_present")

    def test_record_marker_and_markdown_validation_and_escaping(self) -> None:
        with self.assertRaises(ValueError):
            p2_cap.AuditRoundRecord("1234567", "codex", -1, 0, 0, True)
        with self.assertRaises(ValueError):
            p2_cap.evaluate_p2_cap([], p2_round_limit=0)
        sha = "abcdef1234567890abcdef1234567890abcdef12"
        marker = p2_cap.format_p2_cap_graduation_marker(head_sha=sha.upper(), counted_rounds=6, limit=6, followup_issue="owner/repo#42", remaining_finding_ids=("F2", "codex:abcdef1234", "F-->3", "SECRET_BAD_TOKEN"), pr_number=1252)
        inner = marker[len(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX) : -len(" -->")].strip()
        self.assertTrue(marker.startswith(p2_cap.P2_CAP_GRADUATION_MARKER_PREFIX) and marker.endswith(" -->") and "-->" not in inner and "SECRET_BAD_TOKEN" not in inner)
        self.assertEqual(json.loads(inner), {"counted_rounds": 6, "followup_issue": "owner/repo#42", "head_sha": sha, "limit": 6, "pr_number": 1252, "remaining_finding_ids": ["F2", "codex:abcdef1234"]})
        for bad_ref in ("auto", "#0", "SECRET_BAD_REF", "bad --> ref", "", True, 0):
            with self.assertRaises(ValueError) as ctx:
                p2_cap.format_p2_cap_graduation_marker(head_sha=sha, counted_rounds=1, limit=1, followup_issue=bad_ref)
            self.assertNotIn("SECRET_BAD_REF", str(ctx.exception))
        fake_tok, ev = "ghp_" + "a" * 36, p2_cap.evaluate_p2_cap(_progress_rounds(6), p2_round_limit=6)
        md = p2_cap.format_p2_followup_markdown(repo_slug="owner/repo", pr_number=1252, head_sha=sha, evaluation=ev, findings=(p2_cap.P2FollowupFinding("codex:00000006", "src/app.py", 42, "edge | case\nline2", "codex"), p2_cap.P2FollowupFinding("SECRET_BAD_ID", "/opt/private/secret.py", 9, f"leaked {fake_tok}\x1b[31m", "codex")))
        self.assertIn("### PR #1252 — P2 cap graduation (`abcdef123456`)", md)
        self.assertIn("| `codex:00000006` | codex | `src/app.py:42` | edge / case line2 |", md)
        self.assertIn("| `[redacted]` | codex | `[redacted-path]` |", md)
        self.assertTrue(all(x not in md for x in ("SECRET_BAD_ID", "/opt/private", fake_tok, "\x1b")))
        self.assertIn(f"- `{_fid('codex', 6)}`", p2_cap.format_p2_followup_markdown(repo_slug="owner/repo", pr_number=1252, head_sha=sha, evaluation=ev))


if __name__ == "__main__":
    unittest.main()
