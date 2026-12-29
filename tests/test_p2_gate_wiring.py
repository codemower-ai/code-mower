"""Tests for live P2-cap gate wiring, workflow rendering, and PR #1258/1260 fixes (#1252)."""

from __future__ import annotations

import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from typing import Sequence

from code_mower import audit_publication, config, init, p2_cap, p2_gate_bridge, p2_graduation, policy_profiles

ROOT, REPO = Path(__file__).resolve().parents[1], "codemower-ai/code-mower"
STARTER_CFG = ROOT / "src/code_mower/templates/code-mower.example.yml"
LANES = [
    {"id": "codex", "author_lane": "codex", "display_name": "Codex", "done": "codex-audit-done", "blocked": "codex-audit-blocked", "bot_authors": "codex-audit-bot,github-actions[bot]", "decision_coverage": True},
    {"id": "claude_audit", "author_lane": "claude", "display_name": "Claude", "done": "claude-audit-done", "blocked": "claude-audit-blocked", "bot_authors": "claude-audit-bot,github-actions[bot]", "decision_coverage": True},
]


class _FakeIO:
    def __init__(self, *, open_issue: int | None = None, comments: dict[int, list[p2_graduation.FollowupIssueComment]] | None = None, next_issue: int = 500, race_open_issue: int | None = None, author: str = "github-actions[bot]") -> None:
        self.open_issue, self.next_issue, self.race_open_issue, self.author, self.comments, self.closed, self.next_cid = open_issue, next_issue, race_open_issue, author, {k: list(v) for k, v in (comments or {}).items()}, [], 1000
    def find_open_followup_issue(self, _r: str, *, label: str) -> int | None: return self.open_issue
    def get_issue(self, _r: str, n: int) -> p2_graduation.FollowupIssueInfo | None: return p2_graduation.FollowupIssueInfo(n, "open", False)
    def create_followup_issue(self, _r: str, *, title: str, body: str, label: str) -> int:
        n, self.next_issue = self.next_issue, self.next_issue + 1
        self.open_issue = self.race_open_issue if self.race_open_issue is not None else n
        self.comments.setdefault(n, [])
        return n
    def close_issue(self, _r: str, n: int, *, comment: str = "") -> None: self.closed.append((n, comment))
    def list_issue_comments(self, _r: str, n: int) -> Sequence[p2_graduation.FollowupIssueComment]: return tuple(self.comments.get(n, ()))
    def post_issue_comment(self, _r: str, n: int, body: str) -> int:
        cid, self.next_cid = self.next_cid, self.next_cid + 1
        self.comments.setdefault(n, []).append(p2_graduation.FollowupIssueComment(body, self.author, cid))
        return cid


def _sha(n: int) -> str: return f"{n:07x}" + "a" * 33
def _fid(lane: str, n: int) -> str: return f"{lane.replace('_', '-')}:{n:08x}"


def _audit_comment(cid: int, sha: str, lane: str, *, p0: int = 0, p1: int = 0, p2_items: Sequence[tuple[str, str, int, str]] = (), ts: str = "2026-04-01T10:00:00Z", author: str = "codex-audit-bot") -> dict:
    done_lbl, blk_lbl, prefix = ("codex-audit-done", "codex-audit-blocked", "CODEX_AUDIT_STATE") if lane == "codex" else ("claude-audit-done", "claude-audit-blocked", "CLAUDE_AUDIT_STATE")
    bullets = "\n".join(f"- [P2] {t} -- `{p}:{ln}`\n  Finding ID: `{fid}`" for fid, p, ln, t in p2_items)
    body = f"Head SHA: `{sha}`\nFindings: P0={p0}, P1={p1}, P2={len(p2_items)}, P3=0\n\n{bullets}\n\n<!-- {prefix}: {blk_lbl if (p0 + p1 + len(p2_items)) else done_lbl} -->\n"
    return {"id": cid, "user": {"login": author}, "body": body, "created_at": ts, "updated_at": ts}


def _rounds_fixture(n: int, *, p1_on_last: int = 0) -> tuple[list[dict], dict[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]]]:
    comments, diffs = [], {}
    for i in range(1, n + 1):
        sha, ts = _sha(i), f"2026-04-01T{10 + i:02d}:00:00Z"
        items = [(_fid("codex", i), f"src/f{i}.py", 10 + i, f"issue {i}"), (_fid("codex", i + 1), f"src/f{i + 1}.py", 20 + i, f"issue {i + 1}")]
        comments.extend((_audit_comment(100 + i, sha, "codex", p1=p1_on_last if i == n else 0, p2_items=items, ts=ts), _audit_comment(200 + i, sha, "claude_audit", ts=ts, author="claude-audit-bot")))
        if i > 1:
            diffs[(_sha(i - 1), sha)] = ((f"src/f{i - 1}.py",), ())
    return comments, diffs


class P2GateWiringTests(unittest.TestCase):
    def test_deferred_polish_simultaneous_rename_chain_and_duplicate_tracker_guard(self) -> None:
        h1, h2, h3, c1, c2, c3 = _sha(1), _sha(2), _sha(3), _fid("codex", 1), _fid("codex", 2), _fid("codex", 3)
        noop_chain = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:01:00Z", ((c1, "src/a.py"), (c2, "src/a.py"), (c3, "src/b.py")), ("src/a.py",)),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 3, True, (c1, c2, c3), "2026-04-01T10:02:00Z", ((c1, "src/b.py"), (c2, "src/b.py"), (c3, "src/c.py")), ("src/a.py", "src/b.py", "src/c.py"), (("src/a.py", "src/b.py"), ("src/b.py", "src/c.py"))),
        ]
        ev_noop = p2_cap.evaluate_p2_cap(noop_chain, current_head_sha=h2, p2_round_limit=2)
        ev_fix = p2_cap.evaluate_p2_cap([noop_chain[0], p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 2, True, (c2, c3), "2026-04-01T10:02:00Z", ((c2, "src/b.py"), (c3, "src/c.py")), ("src/a.py", "src/b.py", "src/c.py"), (("src/a.py", "src/b.py"), ("src/b.py", "src/c.py")))], current_head_sha=h2, p2_round_limit=2)
        cross_head = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:01:00Z", ((c1, "src/a.py"),), ("src/a.py",)),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 1, False, (c1,), "2026-04-01T10:02:00Z", ((c1, "src/b.py"),), ("src/a.py", "src/b.py"), (("src/a.py", "src/b.py"),)),
            p2_cap.AuditRoundRecord(h3, "codex", 0, 0, 1, True, (c1,), "2026-04-01T10:03:00Z", ((c1, "src/c.py"),), ("src/b.py", "src/c.py"), (("src/b.py", "src/c.py"),)),
        ]
        self.assertEqual((ev_noop.counted_rounds, ev_fix.counted_rounds, ev_fix.resolved_progress_count, p2_cap.evaluate_p2_cap(cross_head, current_head_sha=h3, p2_round_limit=2).counted_rounds), (1, 2, 1, 1))
        # Accumulate changed_files across skipped CI-failing heads (including remapping across subsequent renames).
        skipped_fix = [
            p2_cap.AuditRoundRecord(h1, "codex", 0, 0, 2, True, (c1, c2), "2026-04-01T10:01:00Z", ((c1, "src/a.py"), (c2, "src/a.py")), ("src/a.py",)),
            p2_cap.AuditRoundRecord(h2, "codex", 0, 0, 1, False, (c2,), "2026-04-01T10:02:00Z", ((c2, "src/a.py"),), ("src/a.py",)),
            p2_cap.AuditRoundRecord(h3, "codex", 0, 0, 1, True, (c2,), "2026-04-01T10:03:00Z", ((c2, "src/b.py"),), ("tests/test_ci.py",), (("src/a.py", "src/b.py"),)),
        ]
        ev_skip = p2_cap.evaluate_p2_cap(skipped_fix, current_head_sha=h3, p2_round_limit=2)
        self.assertEqual((ev_skip.eligible, ev_skip.counted_rounds, ev_skip.resolved_progress_count), (True, 2, 1))
        ev = p2_cap.P2CapEvaluation(True, "p2_round_limit_reached", 6, 6, False, (c1,), 5, h1)
        io_busy = _FakeIO(open_issue=None, next_issue=501, race_open_issue=500, comments={500: [], 501: [p2_graduation.FollowupIssueComment("concurrent entry", "github-actions[bot]", 9)]})
        res = p2_graduation.execute_p2_graduation(ev, repo=REPO, pr_number=1252, head_sha=h1, followup_issue_config="auto", io=io_busy, trusted_authors=("github-actions[bot]",))
        self.assertEqual((res.followup_issue_ref, io_busy.closed, len(io_busy.comments[500])), (f"{REPO}#500", [], 1))

    def test_p2_cap_json_policy_profiles_and_parser_fails_closed(self) -> None:
        base = config.load_config(STARTER_CFG)
        # When neither repo-wide policy nor any path policy can escalate P2 to blocking, P2 cap auto-disables; explicit path_profile_rules re-enable it; mandatory critical-path escalations cannot be downgraded.
        solo_cfg = {**base, "audit": {**base["audit"], "policy_profile": "solo"}}
        p01_cfg = {**base, "audit": {**base["audit"], "blocker_severities": ["P0", "P1"]}}
        self.assertEqual(config.effective_blocker_severities_from_config(solo_cfg, include_path_escalations=False), frozenset({"P0", "P1"}))
        downgrade_all = {prefix: "solo" for prefix in policy_profiles.DEFAULT_CRITICAL_REGULATED_PREFIXES}
        self.assertEqual(config.effective_blocker_severities_from_config(solo_cfg, path_profile_rules=downgrade_all), frozenset({"P0", "P1", "P2"}))
        with mock.patch.object(policy_profiles, "DEFAULT_CRITICAL_REGULATED_PATH_PROFILES", {}):
            self.assertEqual(config.effective_blocker_severities_from_config(solo_cfg), frozenset({"P0", "P1"}))
            self.assertEqual(config.effective_blocker_severities_from_config(p01_cfg), frozenset({"P0", "P1"}))
            self.assertEqual(config.effective_blocker_severities_from_config(solo_cfg, path_profile_rules={"docs/": "solo"}), frozenset({"P0", "P1"}))
            self.assertEqual(config.effective_blocker_severities_from_config(solo_cfg, path_profile_rules={"security/": "regulated"}), frozenset({"P0", "P1", "P2"}))
            self.assertIsNone(json.loads(p2_gate_bridge.p2_cap_json_from_config(solo_cfg))["p2_round_limit"])
        for aux_wf in ("builder-provenance.yml", "trailer-comment-labeler.yml", "code-mower-standalone-shadow.yml", "private-standalone-shadow.yml", "devin-audit-bridge.yml", "builder-lineage-producer.yml", "hosted-bridge.yml", "saas-reviewer-labeler.yml"):
            self.assertTrue(p2_gate_bridge._is_non_ci_code_mower_workflow({"path": f".github/workflows/{aux_wf}", "name": "Aux"}, (".github/workflows/ci.yml",)), aux_wf)
        for user_wf in ("dependency-audit-bridge.yml", "security-reviewer-labeler.yml", "release-validation.yml"):
            self.assertFalse(p2_gate_bridge._is_non_ci_code_mower_workflow({"path": f".github/workflows/{user_wf}", "name": "User CI"}, (".github/workflows/ci.yml",)), user_wf)
        solo_p2_json = json.loads(p2_gate_bridge.p2_cap_json_from_config({**base, "audit": {**base["audit"], "policy_profile": "solo"}}))
        self.assertEqual((json.loads(p2_gate_bridge.p2_cap_json_from_config({**base, "audit": {**base["audit"], "policy_profile": "team", "blocker_severities": ["P0", "P1"]}}))["p2_round_limit"], solo_p2_json["p2_round_limit"], solo_p2_json.get("policy_profile")), (4, 2, "solo"))
        # Unicode/emoji custom owner-decision labels round-trip cleanly; unsafe/whitespace-padded labels and invalid ci_workflows fail closed.
        emoji_json = p2_gate_bridge.p2_cap_json_from_config(base, owner_decision_label="🚦 owner decision")
        self.assertEqual(p2_gate_bridge.parse_p2_cap_json(emoji_json)[1], "🚦 owner decision")  # type: ignore[index]
        for bad in (None, "", "{bad", "[]", "{}", '{"p2_round_limit":0}', '{"p2_round_limit":true}', '{"p2_round_limit":6,"p2_limit_require_owner":"yes"}', '{"p2_round_limit":6,"owner_decision_label":"bad\\nlbl"}', '{"p2_round_limit":6,"owner_decision_label":" leading"}', '{"p2_round_limit":6,"owner_decision_label":"bad$lbl"}', '{"p2_round_limit":6,"ci_workflows":"CI"}', '{"p2_round_limit":6,"ci_workflows":[""]}', '{"p2_round_limit":4,"policy_profile":"bogus"}', '{"p2_round_limit":4,"policy_profile":123}'):
            self.assertIsNone(p2_gate_bridge.parse_p2_cap_json(bad))
        # Solo single-lane 2-round convergence graduates on non-protected paths, holds on protected paths, and fails closed without an independent passing lane.
        c2, d2 = _rounds_fixture(2)
        solo_c4 = json.dumps({"p2_round_limit": 4, "p2_limit_require_owner": False, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision", "policy_profile": "solo"})
        solo_c2 = json.dumps({"p2_round_limit": 2, "p2_limit_require_owner": False, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision", "policy_profile": "solo"})
        trust_ok = lambda _ln, a, _b, _cid, _s: a in {"codex-audit-bot", "claude-audit-bot"}  # noqa: E731
        dec_solo_ok = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=_sha(2), lanes=LANES, required_lanes=LANES, comments=c2, labels={"claude-audit-done"}, trusted_comment_author=trust_ok, p2_cap_json=solo_c4, io=_FakeIO(open_issue=None, next_issue=890, author="github-actions[bot]"), compare_heads=lambda _r, p, c: d2.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda *_a: 1, pr_changed_files=("src/app.py",))
        dec_solo_prot = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=_sha(2), lanes=LANES, required_lanes=LANES, comments=c2, labels={"claude-audit-done"}, trusted_comment_author=trust_ok, p2_cap_json=solo_c4, io=_FakeIO(open_issue=None, next_issue=891, author="github-actions[bot]"), compare_heads=lambda _r, p, c: d2.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda *_a: 2, add_pr_label=lambda *_a: None, pr_changed_files=(".github/workflows/ci.yml",))
        c2_no_pass = [c for c in c2 if c["user"]["login"] == "codex-audit-bot"]
        dec_no_pass = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=_sha(2), lanes=LANES[:1], required_lanes=LANES[:1], comments=c2_no_pass, labels=set(), trusted_comment_author=trust_ok, p2_cap_json=solo_c2, io=_FakeIO(open_issue=None, next_issue=892, author="github-actions[bot]"), compare_heads=lambda _r, p, c: d2.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda *_a: 3, pr_changed_files=("src/app.py",))
        c2_both_blk = [*c2[:-1], _audit_comment(202, _sha(2), "claude_audit", p2_items=[(_fid("claude", 2), "src/c2.py", 9, "peer P2")], ts="2026-04-01T12:00:00Z", author="claude-audit-bot")]
        dec_both_blk = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=_sha(2), lanes=LANES, required_lanes=LANES, comments=c2_both_blk, labels=set(), trusted_comment_author=trust_ok, p2_cap_json=solo_c2, io=_FakeIO(open_issue=None, next_issue=893, author="github-actions[bot]"), compare_heads=lambda _r, p, c: d2.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda *_a: 4, pr_changed_files=("src/app.py",))
        self.assertEqual((dec_solo_ok.gate_state if dec_solo_ok else None, dec_solo_ok.limit if dec_solo_ok else None, dec_solo_prot.action if dec_solo_prot else None, dec_no_pass, dec_both_blk), ("success", 2, "owner_checkin_needed", None, None))

    def test_bridge_graduation_app_dedup_owner_mode_compare_reset_and_fail_closed(self) -> None:
        comments, diffs = _rounds_fixture(6)
        head, app_actor = _sha(6), "code-mower-app[bot]"
        io, posted, labeled = _FakeIO(open_issue=None, next_issue=888, author=app_actor), [], []
        cfg_json = json.dumps({"p2_round_limit": 6, "p2_limit_require_owner": False, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision"})
        def trust(_ln: object, a: str, _b: str, _cid: object, _s: str | None) -> bool:
            return a in {"codex-audit-bot", "claude-audit-bot", "github-actions[bot]"}
        dec = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_json, io=io, compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda _r, _p, b: posted.append(b), add_pr_label=lambda _r, _p, lbl: labeled.append(lbl), posting_actor_login=app_actor, pr_changed_files=("src/app.py",))
        assert dec is not None
        self.assertEqual((dec.gate_state, dec.gate_description, dec.followup_issue_ref, len(posted), len(io.comments[888])), ("success", "P0/P1 clean; P2 cap 6/6 reached (logged to #888)", f"{REPO}#888", 1, 1))
        # App actor rerun deduplicates both follow-up issue comment and PR graduation comment; editing an older head's comment (updated_at after target head) does not reorder or drop it.
        edited_comments = [{**c, "updated_at": "2026-04-01T23:00:00Z"} if c["id"] == 101 else c for c in comments]
        dec2 = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=head, lanes=LANES, required_lanes=LANES, comments=[*edited_comments, {"id": 999, "user": {"login": app_actor}, "body": posted[0]}], labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_json, io=io, compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda _r, _p, b: posted.append(b), posting_actor_login=app_actor, pr_changed_files=("src/app.py",))
        self.assertEqual((dec2.gate_state if dec2 else "", dec2.counted_rounds if dec2 else 0, len(posted), len(io.comments[888])), ("success", 6, 1, 1))
        # Direct app-slug resolution avoids GraphQL viewer for installation tokens; malformed slugs fail closed; empty slug falls back to GraphQL.
        def _boom_runner(*_a: object) -> subprocess.CompletedProcess[str]:
            raise AssertionError("GraphQL viewer must not be queried when app_slug is set")
        self.assertEqual((p2_gate_bridge._resolve_posting_actor_login(app_token_active=False), p2_gate_bridge._resolve_posting_actor_login(app_token_active=True, app_slug="code-mower-app", runner=_boom_runner), p2_gate_bridge._resolve_posting_actor_login(app_token_active=True, app_slug="bad slug!", runner=_boom_runner), p2_gate_bridge._resolve_posting_actor_login(app_token_active=True, app_slug="", runner=lambda c, _s, _t: subprocess.CompletedProcess(c, 0, '{"data":{"viewer":{"__typename":"Bot","login":"code-mower-app"}}}', "")), p2_gate_bridge._resolve_posting_actor_login(app_token_active=True, app_slug="", runner=lambda c, _s, _t: subprocess.CompletedProcess(c, 1, "", "err"))), ("github-actions[bot]", "code-mower-app[bot]", None, "code-mower-app[bot]", None))
        unresolved_io, unresolved_posts = _FakeIO(open_issue=None, next_issue=889), []
        self.assertIsNone(p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_json, io=unresolved_io, compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda _r, _p, b: unresolved_posts.append(b), followup_trusted_authors=(), pr_changed_files=("src/app.py",)))
        self.assertEqual((unresolved_posts, unresolved_io.comments), ([], {}))
        # Owner-decision mode emits pending, applies label, and deduplicates comment.
        owner_cfg, owner_posts = json.dumps({"p2_round_limit": 6, "p2_limit_require_owner": True, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision"}), []
        od1 = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=owner_cfg, io=_FakeIO(), compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda _r, _p, b: owner_posts.append(b), add_pr_label=lambda _r, _p, lbl: labeled.append(lbl), pr_changed_files=("src/app.py",))
        od2 = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=head, lanes=LANES, required_lanes=LANES, comments=[*comments, {"id": 998, "user": {"login": "github-actions[bot]"}, "body": owner_posts[0]}], labels={"claude-audit-done", "owner-decision"}, trusted_comment_author=trust, p2_cap_json=owner_cfg, io=_FakeIO(), compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda _r, _p, b: owner_posts.append(b), add_pr_label=lambda _r, _p, lbl: labeled.append(lbl), pr_changed_files=("src/app.py",))
        self.assertEqual((od1.gate_state if od1 else "", od1.gate_description if od1 else "", labeled, len(owner_posts), od2.gate_state if od2 else ""), ("pending", "P2 cap 6/6 reached; owner decision required", ["owner-decision"], 1, "pending"))
        # Unverified/diverged compare boundary resets progress; P1, untrusted, CI fail, null limit, truncated pub fail closed.
        p1_comments, _ = _rounds_fixture(6, p1_on_last=1)
        pub_trunc = f"{audit_publication.MARKER}" + json.dumps({"schema": audit_publication.SCHEMA, "repository_id": 1, "pr_number": 1252, "head_sha_start": head, "head_sha_end": head, "lane": "codex", "verdict": "BLOCKED", "created_at": "2026-04-01T16:00:00Z", "source_run_id": 1, "source_run_attempt": 1, "source_job_id": 1, "findings_truncated": True}) + " -->"
        for case_comments, case_trust, case_ci, case_cfg, case_cids, case_cmp in (
            (p1_comments, trust, lambda _r, _s: True, cfg_json, None, lambda _r, p, c: diffs.get((p, c))),
            (comments, lambda *_a: False, lambda _r, _s: True, cfg_json, None, lambda _r, p, c: diffs.get((p, c))),
            (comments, trust, lambda _r, s: s != head, cfg_json, None, lambda _r, p, c: diffs.get((p, c))),
            (comments, trust, lambda _r, _s: True, json.dumps({"p2_round_limit": None}), None, lambda _r, p, c: diffs.get((p, c))),
            (comments, trust, lambda _r, _s: True, cfg_json, {"codex": 9999, "claude_audit": 206}, lambda _r, p, c: diffs.get((p, c))),
            (comments, trust, lambda _r, _s: True, cfg_json, None, lambda _r, p, c: None if c == _sha(4) else diffs.get((p, c))),
        ):
            self.assertIsNone(p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=head, lanes=LANES, required_lanes=LANES, comments=case_comments, labels={"claude-audit-done"}, trusted_comment_author=case_trust, p2_cap_json=case_cfg, current_verdict_comment_ids=case_cids, io=_FakeIO(), compare_heads=case_cmp, check_ci_passed=case_ci))
        self.assertEqual(p2_gate_bridge._parse_audit_comment_findings(pub_trunc, verdict="blocked", lane_id="codex")[0], 1)
        # Truncated or metadata-only PASS comments fail closed (never undercount or emit empty P2 findings).
        pub_pass_base = {"schema": audit_publication.SCHEMA, "repository_id": 1, "pr_number": 1252, "head_sha_start": head, "head_sha_end": head, "lane": "claude", "verdict": "PASS", "created_at": 1797119844, "source_run_id": 1, "source_run_attempt": 1, "source_job_id": 1}
        pub_pass_meta = f"{audit_publication.MARKER}{audit_publication.canonical(pub_pass_base)} -->"
        pub_pass_trunc = f"{audit_publication.MARKER}{audit_publication.canonical({**pub_pass_base, 'findings': [], 'findings_total': 2, 'findings_truncated': True})} -->"
        pub_pass_ok = f"{audit_publication.MARKER}{audit_publication.canonical({**pub_pass_base, 'findings': [], 'findings_total': 0, 'findings_truncated': False})} -->"
        direct_pass_trunc = f"Head SHA: `{head}`\nFindings: P0=0, P1=0, P2=0, P3=0\n[comment truncated]\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->\n"
        direct_pass_missing = f"Head SHA: `{head}`\nPASS\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->\n"
        self.assertEqual((p2_gate_bridge._parse_audit_comment_findings(pub_pass_meta, verdict="done", lane_id="claude_audit")[0], p2_gate_bridge._parse_audit_comment_findings(pub_pass_trunc, verdict="done", lane_id="claude_audit")[0], p2_gate_bridge._parse_audit_comment_findings(pub_pass_ok, verdict="done", lane_id="claude_audit")[:3], p2_gate_bridge._parse_audit_comment_findings(direct_pass_trunc, verdict="done", lane_id="claude_audit")[0], p2_gate_bridge._parse_audit_comment_findings(direct_pass_missing, verdict="done", lane_id="claude_audit")[0]), (1, 1, (0, 0, 0), 1, 1))
        # Metadata-only workflow publication (no structured findings list) fails closed and emits a clear diagnostic to stderr.
        meta_only = f"Head SHA: `{head}`\n{audit_publication.MARKER}" + audit_publication.canonical({"schema": audit_publication.SCHEMA, "repository_id": 1, "pr_number": 1252, "head_sha_start": head, "head_sha_end": head, "lane": "codex", "verdict": "BLOCKED", "created_at": 1797119844, "source_run_id": 1, "source_run_attempt": 1, "source_job_id": 1}) + " -->\n<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n"
        meta_comments = [*(c for c in comments if c["id"] != 106), {"id": 106, "user": {"login": "github-actions[bot]"}, "body": meta_only, "created_at": "2026-04-01T16:00:00Z", "updated_at": "2026-04-01T16:00:00Z"}]
        err_buf = StringIO()
        with contextlib.redirect_stderr(err_buf):
            self.assertIsNone(p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=1252, head_sha=head, lanes=LANES, required_lanes=LANES, comments=meta_comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_json, io=_FakeIO(), compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, _s: True))
        self.assertIn("publication.include_structured_findings: true", err_buf.getvalue())

    def test_ci_check_runs_app_isolation_and_standalone_gate_without_src(self) -> None:
        h1, h2 = _sha(1), _sha(2)
        def mk_runner(checks_resp: tuple[int, str, str], *, runs_json: str | None = None, compare_files: int = 1):
            def _run(cmd: Sequence[str], _s: str | None, _t: float) -> subprocess.CompletedProcess[str]:
                ep = cmd[-1]
                if "/compare/" in ep:
                    if compare_files >= 300:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "ahead", "files": [{"filename": f"src/f{i}.py", "status": "modified"} for i in range(compare_files)]}), "")
                    return subprocess.CompletedProcess(cmd, 0, '{"status":"ahead","files":[{"filename":"src/b.py","previous_filename":"src/a.py","status":"renamed"}]}' if ep.endswith(f"...{h2}") else '{"status":"diverged","files":[{"filename":"src/x.py","status":"modified"}]}', "")
                if "/actions/runs" in ep:
                    default_runs = '{"total_count":4,"workflow_runs":[{"id":1,"workflow_id":10,"check_suite_id":100,"name":"Code Mower CI","event":"pull_request","head_branch":"feat/a","path":".github/workflows/ci.yml","pull_requests":[{"number":1252}],"status":"completed","conclusion":"failure"},{"id":2,"workflow_id":10,"check_suite_id":100,"name":"Code Mower CI","event":"pull_request","head_branch":"feat/a","path":".github/workflows/ci.yml","pull_requests":[{"number":1252}],"status":"completed","conclusion":"success"},{"id":3,"workflow_id":20,"check_suite_id":101,"name":"Code Mower gate","event":"pull_request_target","path":".github/workflows/code-mower-gate.yml","pull_requests":[{"number":1252}],"status":"in_progress","conclusion":null},{"id":4,"workflow_id":21,"check_suite_id":102,"name":"Notify owner","event":"pull_request_target","path":".github/workflows/needs-owner-notify.yml","pull_requests":[{"number":1252}],"status":"in_progress","conclusion":null}]}'
                    return subprocess.CompletedProcess(cmd, 0, runs_json or default_runs, "")
                if "/status?" in ep or ep.endswith("/status"):
                    return subprocess.CompletedProcess(cmd, 0, '{"total_count":2,"statuses":[{"context":"code-mower/gate","state":"failure"},{"context":"ci/lint","state":"success"}]}', "")
                return subprocess.CompletedProcess(cmd, *checks_resp) if "/check-runs" in ep else subprocess.CompletedProcess(cmd, 0, "{}", "")
            return _run
        # Compare rejects diverged and >=300-file truncated diffs; check-runs isolates apps/suites/events/PRs, excludes auxiliary non-CI workflows, rejects draft all-skipped suites, lone Vercel statuses and push-only check-runs, requires exact path match, and paginates statuses.
        ok_checks = (0, '{"total_count":4,"check_runs":[{"id":1,"name":"lint","status":"completed","conclusion":"failure","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":100}},{"id":2,"name":"lint","status":"completed","conclusion":"success","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":100}},{"id":3,"name":"publish Code Mower gate status","status":"in_progress","conclusion":null,"app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":101}},{"id":4,"name":"notify","status":"in_progress","conclusion":null,"app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":102}}]}', "")
        draft_skipped_checks = (0, '{"total_count":1,"check_runs":[{"id":2,"name":"lint","status":"completed","conclusion":"skipped","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":100}}]}', "")
        rel_val_fail_runs = '{"total_count":2,"workflow_runs":[{"id":2,"workflow_id":10,"check_suite_id":100,"name":"Code Mower CI","event":"pull_request","head_branch":"feat/a","path":".github/workflows/ci.yml","pull_requests":[{"number":1252}],"status":"completed","conclusion":"success"},{"id":5,"workflow_id":30,"check_suite_id":105,"name":"Release Validation","event":"pull_request","head_branch":"feat/a","path":".github/workflows/release-validation.yml","pull_requests":[{"number":1252}],"status":"completed","conclusion":"failure"}]}'
        rel_val_fail_checks = (0, '{"total_count":2,"check_runs":[{"id":2,"name":"lint","status":"completed","conclusion":"success","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":100}},{"id":5,"name":"validate-release","status":"completed","conclusion":"failure","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":105}}]}', "")
        cross_app_fail = (0, '{"total_count":2,"check_runs":[{"id":1,"name":"lint","status":"completed","conclusion":"failure","app":{"id":10,"slug":"ci-a"},"check_suite":{"id":100}},{"id":2,"name":"lint","status":"completed","conclusion":"success","app":{"id":20,"slug":"ci-b"},"check_suite":{"id":100}}]}', "")
        cross_suite_fail = (0, '{"total_count":2,"check_runs":[{"id":1,"name":"lint","status":"completed","conclusion":"failure","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":100}},{"id":2,"name":"lint","status":"completed","conclusion":"success","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":200}}]}', "")
        pr_fail_push_pass = '{"total_count":2,"workflow_runs":[{"id":1,"workflow_id":10,"check_suite_id":100,"name":"Code Mower CI","event":"pull_request","head_branch":"feat/a","path":".github/workflows/ci.yml","pull_requests":[{"number":1252}],"status":"completed","conclusion":"failure"},{"id":2,"workflow_id":10,"check_suite_id":100,"name":"Code Mower CI","event":"push","head_branch":"feat/a","path":".github/workflows/ci.yml","status":"completed","conclusion":"success"}]}'
        push_only_ci = '{"total_count":1,"workflow_runs":[{"id":2,"workflow_id":10,"check_suite_id":100,"name":"Code Mower CI","event":"push","head_branch":"feat/a","path":".github/workflows/ci.yml","status":"completed","conclusion":"success"}]}'
        other_pr_ci = '{"total_count":1,"workflow_runs":[{"id":2,"workflow_id":10,"check_suite_id":100,"name":"Code Mower CI","event":"pull_request","head_branch":"feat/a","path":".github/workflows/ci.yml","pull_requests":[{"number":999}],"status":"completed","conclusion":"success"}]}'
        other_pr_fail_this_pr_pass = '{"total_count":2,"workflow_runs":[{"id":1,"workflow_id":10,"check_suite_id":999,"name":"Code Mower CI","event":"pull_request","head_branch":"feat/a","path":".github/workflows/ci.yml","pull_requests":[{"number":999}],"status":"completed","conclusion":"failure"},{"id":2,"workflow_id":10,"check_suite_id":100,"name":"Code Mower CI","event":"pull_request","head_branch":"feat/a","path":".github/workflows/ci.yml","pull_requests":[{"number":1252}],"status":"completed","conclusion":"success"}]}'
        other_pr_suite_fail_chk = (0, '{"total_count":2,"check_runs":[{"id":1,"name":"ci","status":"completed","conclusion":"failure","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":999}},{"id":2,"name":"ci","status":"completed","conclusion":"success","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":100}}]}', "")
        def vercel_only_runner(cmd: Sequence[str], _s: str | None, _t: float) -> subprocess.CompletedProcess[str]:
            ep = cmd[-1]
            if "/actions/runs" in ep:
                return subprocess.CompletedProcess(cmd, 0, '{"total_count":0,"workflow_runs":[]}', "")
            if "/status" in ep:
                return subprocess.CompletedProcess(cmd, 0, '{"total_count":1,"statuses":[{"context":"Vercel","state":"success"}]}', "")
            return subprocess.CompletedProcess(cmd, 0, '{"total_count":1,"check_runs":[{"id":1,"name":"push-job","status":"completed","conclusion":"success","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":9}}]}', "")
        def empty_ci_runner(cmd: Sequence[str], _s: str | None, _t: float) -> subprocess.CompletedProcess[str]:
            ep = cmd[-1]
            if "/actions/runs" in ep:
                return subprocess.CompletedProcess(cmd, 0, '{"total_count":1,"workflow_runs":[{"id":1,"workflow_id":1,"check_suite_id":100,"event":"pull_request","path":".github/workflows/ci.yml","pull_requests":[{"number":1252}],"status":"completed","conclusion":"skipped"}]}', "")
            if "/status" in ep:
                return subprocess.CompletedProcess(cmd, 0, '{"total_count":1,"statuses":[{"context":"code-mower/gate","state":"failure"}]}', "")
            return subprocess.CompletedProcess(cmd, 0, '{"total_count":0,"check_runs":[]}', "")
        def paged_status_fail(cmd: Sequence[str], _s: str | None, _t: float) -> subprocess.CompletedProcess[str]:
            ep = cmd[-1]
            if "/actions/runs" in ep:
                return subprocess.CompletedProcess(cmd, 0, '{"total_count":1,"workflow_runs":[{"id":1,"workflow_id":1,"check_suite_id":100,"event":"pull_request","path":".github/workflows/ci.yml","pull_requests":[{"number":1252}],"status":"completed","conclusion":"success"}]}', "")
            if "/status?" in ep:
                page1 = [{"context": f"ok-{i}", "state": "success"} for i in range(100)]
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"total_count": 101, "statuses": page1 if ep.endswith("&page=1") else [{"context": "late-fail", "state": "failure"}]}), "")
            return subprocess.CompletedProcess(cmd, 0, '{"total_count":1,"check_runs":[{"id":1,"name":"ci","status":"completed","conclusion":"success","app":{"id":15368,"slug":"github-actions"},"check_suite":{"id":100}}]}', "")
        self.assertEqual((p2_gate_bridge._gh_compare_heads(REPO, h1, h2, runner=mk_runner(ok_checks)), p2_gate_bridge._gh_compare_heads(REPO, h2, h1, runner=mk_runner(ok_checks)), p2_gate_bridge._gh_compare_heads(REPO, h1, h2, runner=mk_runner(ok_checks, compare_files=300))), ((("src/a.py", "src/b.py"), (("src/a.py", "src/b.py"),)), None, None))
        self.assertEqual((p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(ok_checks)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(rel_val_fail_checks, runs_json=rel_val_fail_runs)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(draft_skipped_checks)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/CI.yml",), runner=mk_runner(ok_checks)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(other_pr_suite_fail_chk, runs_json=other_pr_fail_this_pr_pass)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=("Code Mower CI",), runner=mk_runner(ok_checks)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(), runner=mk_runner(ok_checks)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=None, runner=mk_runner(ok_checks)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml", ".github/workflows/ci2.yml"), runner=mk_runner(ok_checks)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(ok_checks, runs_json=other_pr_ci)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=None, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(ok_checks)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(ok_checks, runs_json=push_only_ci)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(), runner=vercel_only_runner), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=None, runner=vercel_only_runner), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=vercel_only_runner), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner((1, "", "HTTP 403"))), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(cross_app_fail)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(cross_suite_fail)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=mk_runner(ok_checks, runs_json=pr_fail_push_pass)), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=empty_ci_runner), p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), runner=paged_status_fail)), (True, False, False, False, True, True, True, True, False, False, False, False, True, False, False, False, False, False, False, False, False))
        # Verify _gh_check_ci_passed routes check-runs through CODE_MOWER_CHECKS_READ_TOKEN while keeping GITHUB_TOKEN for runs/status.
        with tempfile.TemporaryDirectory() as tok_tmp:
            tok_gh = Path(tok_tmp) / "gh"
            tok_gh.write_text(f"#!{sys.executable}\nimport os, sys\nep, tok = sys.argv[-1], os.environ.get('GH_TOKEN', '')\n"
                              "if '/check-runs' in ep: sys.exit(0 if tok == 'checks-ro' and print('{\"total_count\":1,\"check_runs\":[{\"id\":1,\"name\":\"ci\",\"status\":\"completed\",\"conclusion\":\"success\",\"app\":{\"id\":15368,\"slug\":\"github-actions\"},\"check_suite\":{\"id\":9}}]}') is None else 1)\n"
                              "if '/actions/runs' in ep: sys.exit(0 if tok == 'gh-tok' and print('{\"total_count\":1,\"workflow_runs\":[{\"id\":1,\"workflow_id\":1,\"check_suite_id\":9,\"event\":\"pull_request\",\"path\":\".github/workflows/ci.yml\",\"pull_requests\":[{\"number\":1252}],\"status\":\"completed\",\"conclusion\":\"success\"}]}') is None else 1)\n"
                              "if '/status' in ep: sys.exit(0 if tok == 'gh-tok' and print('{\"total_count\":0,\"statuses\":[]}') is None else 1)\n"
                              "sys.exit(1)\n", encoding="utf-8")
            tok_gh.chmod(0o755)
            prev_env = {k: os.environ.get(k) for k in ("GITHUB_TOKEN", "CODE_MOWER_CHECKS_READ_TOKEN")}
            try:
                os.environ["GITHUB_TOKEN"], os.environ["CODE_MOWER_CHECKS_READ_TOKEN"] = "gh-tok", "checks-ro"
                self.assertTrue(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=1252, ci_workflows=(".github/workflows/ci.yml",), gh_bin=str(tok_gh)))
            finally:
                for k, v in prev_env.items():
                    os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_v112_workflow_path_ref_stripping_and_zero_ci_repo_graduation(self) -> None:
        h2 = _sha(2)
        # 1. codex:49d18a1ffb45ed2eac49 & codex:ecb7c64c2887e7410329: Strip trailing @<ref> suffixes on API paths while preserving literal filenames containing '.yml@'.
        for raw, exp in (
            (".github/workflows/ci.yml", ".github/workflows/ci.yml"),
            (".github/workflows/ci.yml@refs/heads/main", ".github/workflows/ci.yml"),
            (".github/workflows/ci.yaml@refs/heads/feat@1", ".github/workflows/ci.yaml"),
            (".github/workflows/ci.yml@refs/heads/branch.yml", ".github/workflows/ci.yml"),
            (".github/workflows/ci.yml@refs/heads/release.yml@refs/next", ".github/workflows/ci.yml"),
            (".github/workflows/ci.yml@feat/release.yml", ".github/workflows/ci.yml"),
            (".github/workflows/foo@bar.yml", ".github/workflows/foo@bar.yml"),
            (".github/workflows/foo@bar.yml@refs/tags/v1", ".github/workflows/foo@bar.yml"),
            (".github/workflows/code-mower-gate.yml@integration.yml", ".github/workflows/code-mower-gate.yml@integration.yml"),
            (".github/workflows/code-mower-gate.yml@integration.yml@refs/heads/main", ".github/workflows/code-mower-gate.yml@integration.yml"),
            (".github/workflows/code-mower-gate.yml@integration.yml@refs/heads/release.yml@refs/next", ".github/workflows/code-mower-gate.yml@integration.yml"),
            ("owner/repo/.github/workflows/ci.yml@refs/heads/release.yml@refs/next", "owner/repo/.github/workflows/ci.yml"),
            ("dynamic/codeql@refs/heads/main", "dynamic/codeql"),
        ):
            self.assertEqual(p2_gate_bridge._normalize_workflow_path(raw), exp, msg=raw)
        self.assertFalse(p2_gate_bridge._is_auxiliary_code_mower_workflow_filename("code-mower-gate.yml@integration.yml"))
        self.assertFalse(p2_gate_bridge._is_auxiliary_code_mower_workflow_filename(".github/workflows/code-mower-gate.yml@refs/heads/main"))
        self.assertTrue(p2_gate_bridge._is_auxiliary_code_mower_workflow_filename(".github/workflows/code-mower-gate.yml"))
        self.assertTrue(p2_gate_bridge._is_non_ci_code_mower_workflow({"path": ".github/workflows/needs-owner-notify.yml@refs/heads/main", "name": "Notify"}, (".github/workflows/ci.yml",)))
        self.assertFalse(p2_gate_bridge._is_non_ci_code_mower_workflow({"path": ".github/workflows/code-mower-gate.yml@integration.yml@refs/heads/main", "name": "Integration"}, (".github/workflows/ci.yml",)))
        self.assertFalse(p2_gate_bridge._is_non_ci_code_mower_workflow({"path": ".github/workflows/ci.yml@refs/heads/main", "name": "CI"}, (".github/workflows/ci.yml",)))
        with tempfile.TemporaryDirectory() as lit_tmp:
            lroot = Path(lit_tmp)
            (lroot / ".github/workflows").mkdir(parents=True)
            (lroot / ".github/workflows/code-mower-gate.yml@integration.yml").write_text("name: Gate Integration\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            self.assertIn(".github/workflows/code-mower-gate.yml@integration.yml", init._discover_pr_ci_workflows(lroot, unconditional_only=True, return_paths=True))

        def _mk_runner(runs: list[dict], checks: list[dict], statuses: list[dict], workflows: dict[int, str] | None = None):
            def _run(cmd: Sequence[str], _s: str | None, _t: float) -> subprocess.CompletedProcess[str]:
                ep = cmd[-1]
                if "/actions/runs" in ep:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"total_count": len(runs), "workflow_runs": runs}), "")
                if "/actions/workflows/" in ep:
                    wf_id = int(ep.rsplit("/", 1)[-1])
                    if workflows and wf_id in workflows:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": wf_id, "path": workflows[wf_id]}), "")
                    return subprocess.CompletedProcess(cmd, 1, "", "HTTP 404")
                if "/check-runs" in ep:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"total_count": len(checks), "check_runs": checks}), "")
                if "/status" in ep:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"total_count": len(statuses), "statuses": statuses}), "")
                if "/pulls/" in ep:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"head": {"sha": _sha(6)}, "base": {"sha": _sha(1), "ref": "main"}}), "")
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            return _run

        ref_runs = [
            {"id": 10, "workflow_id": 1, "check_suite_id": 100, "name": "CI", "event": "pull_request", "path": ".github/workflows/ci.yml@refs/heads/main", "pull_requests": [{"number": 22, "base": {"ref": "main"}}], "status": "completed", "conclusion": "success"},
            {"id": 11, "workflow_id": 2, "check_suite_id": 101, "name": "Code Mower gate", "event": "pull_request_target", "path": ".github/workflows/code-mower-gate.yml@refs/heads/main", "pull_requests": [{"number": 22}], "status": "in_progress", "conclusion": None},
        ]
        ref_checks = [
            {"id": 10, "name": "test", "status": "completed", "conclusion": "success", "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 100}},
            {"id": 11, "name": "gate", "status": "in_progress", "conclusion": None, "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 101}},
        ]
        self.assertTrue(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_runner(ref_runs, ref_checks, [])))
        # codex:1493966bf5d279f5a79e: Ambiguous `.yml@*.yml` paths (including extra `@tag` suffixes like `ci.yml@release.yml@prod`) are resolved authoritatively via /actions/workflows/{workflow_id} and fail closed if unresolved.
        self.assertTrue(p2_gate_bridge._is_ambiguous_workflow_path(".github/workflows/ci.yml@release.yml"))
        self.assertTrue(p2_gate_bridge._is_ambiguous_workflow_path(".github/workflows/ci.yml@release.yml@prod"))
        self.assertTrue(p2_gate_bridge._is_ambiguous_workflow_path(".github/workflows/code-mower-gate.yml@integration.yml@refs/heads/main"))
        self.assertFalse(p2_gate_bridge._is_ambiguous_workflow_path(".github/workflows/ci.yml@refs/heads/release.yml@refs/next"))
        ambig_runs = [
            {"id": 12, "workflow_id": 77, "check_suite_id": 100, "name": "CI", "event": "pull_request", "path": ".github/workflows/ci.yml@release.yml", "pull_requests": [{"number": 22}], "status": "completed", "conclusion": "success"},
            {"id": 13, "workflow_id": 78, "check_suite_id": 101, "name": "Gate", "event": "pull_request_target", "path": ".github/workflows/code-mower-gate.yml@release.yml", "pull_requests": [{"number": 22}], "status": "in_progress", "conclusion": None},
        ]
        ambig_prod_runs = [
            {"id": 14, "workflow_id": 79, "check_suite_id": 100, "name": "CI", "event": "pull_request", "path": ".github/workflows/ci.yml@release.yml@prod", "pull_requests": [{"number": 22}], "status": "completed", "conclusion": "success"},
        ]
        self.assertTrue(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_runner(ambig_runs, ref_checks, [], workflows={77: ".github/workflows/ci.yml", 78: ".github/workflows/code-mower-gate.yml"})))
        self.assertFalse(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(".github/workflows/ci.yml@release.yml",), runner=_mk_runner(ambig_runs, ref_checks, [], workflows={77: ".github/workflows/ci.yml", 78: ".github/workflows/code-mower-gate.yml"})))
        self.assertTrue(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(".github/workflows/ci.yml@release.yml",), runner=_mk_runner(ambig_runs, ref_checks, [], workflows={77: ".github/workflows/ci.yml@release.yml", 78: ".github/workflows/code-mower-gate.yml"})))
        self.assertFalse(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_runner(ambig_runs, ref_checks, [], workflows={})))
        self.assertTrue(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_runner(ambig_prod_runs, ref_checks[:1], [], workflows={79: ".github/workflows/ci.yml"})))
        self.assertFalse(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(".github/workflows/ci.yml@release.yml",), runner=_mk_runner(ambig_prod_runs, ref_checks[:1], [], workflows={79: ".github/workflows/ci.yml"})))
        self.assertFalse(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(".github/workflows/ci.yml@release.yml",), runner=_mk_runner(ambig_prod_runs, ref_checks[:1], [], workflows={})))

        # 2. #1275: Repos with zero non-Code-Mower CI workflows (ci_workflows=[]) pass when all non-auxiliary runs/checks/statuses are clean, and fail closed on any failing/cancelled/errored/in-progress/queued check.
        aux_only_runs = [
            {"id": 20, "workflow_id": 2, "check_suite_id": 201, "name": "Code Mower gate", "event": "pull_request_target", "path": ".github/workflows/code-mower-gate.yml@refs/heads/main", "pull_requests": [{"number": 22}], "status": "in_progress", "conclusion": None},
            {"id": 21, "workflow_id": 3, "check_suite_id": 202, "name": "Local CLI Audits", "event": "workflow_dispatch", "path": ".github/workflows/local-cli-audit.yml@refs/heads/main", "pull_requests": [], "status": "in_progress", "conclusion": None},
        ]
        aux_only_checks = [
            {"id": 20, "name": "publish Code Mower gate status", "status": "in_progress", "conclusion": None, "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 201}},
            {"id": 21, "name": "audit", "status": "in_progress", "conclusion": None, "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 202}},
        ]
        gate_only_statuses = [{"context": "code-mower/gate", "state": "failure"}]
        self.assertTrue(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=[], runner=_mk_runner(aux_only_runs, aux_only_checks, gate_only_statuses)))
        self.assertTrue(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=(), runner=_mk_runner([], [], [])))
        # Any failing, cancelled, errored, in-progress, or queued non-auxiliary run/check/status MUST fail closed even when ci_workflows=[].
        for bad_runs, bad_checks, bad_statuses in (
            ([*aux_only_runs, {"id": 30, "workflow_id": 9, "check_suite_id": 300, "name": "Lint", "event": "pull_request", "path": ".github/workflows/lint.yml", "pull_requests": [{"number": 22}], "status": "completed", "conclusion": "failure"}], aux_only_checks, gate_only_statuses),
            ([*aux_only_runs, {"id": 31, "workflow_id": 9, "check_suite_id": 300, "name": "Lint", "event": "pull_request", "path": ".github/workflows/lint.yml", "pull_requests": [{"number": 22}], "status": "completed", "conclusion": "cancelled"}], aux_only_checks, gate_only_statuses),
            ([*aux_only_runs, {"id": 32, "workflow_id": 9, "check_suite_id": 300, "name": "Lint", "event": "pull_request", "path": ".github/workflows/lint.yml", "pull_requests": [{"number": 22}], "status": "queued", "conclusion": None}], aux_only_checks, gate_only_statuses),
            (aux_only_runs, [*aux_only_checks, {"id": 40, "name": "ext-ci", "status": "in_progress", "conclusion": None, "app": {"id": 99, "slug": "external-ci"}, "check_suite": {"id": 400}}], gate_only_statuses),
            (aux_only_runs, [*aux_only_checks, {"id": 41, "name": "ext-ci", "status": "completed", "conclusion": "failure", "app": {"id": 99, "slug": "external-ci"}, "check_suite": {"id": 400}}], gate_only_statuses),
            (aux_only_runs, aux_only_checks, [*gate_only_statuses, {"context": "deploy/preview", "state": "pending"}]),
            (aux_only_runs, aux_only_checks, [*gate_only_statuses, {"context": "deploy/preview", "state": "error"}]),
        ):
            self.assertFalse(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=[], runner=_mk_runner(bad_runs, bad_checks, bad_statuses)))
        self.assertFalse(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=("",), runner=_mk_runner([], [], [])))
        # codex:16c7a790bbb257fdcfcd & codex:c7b8ba01e60792e7812e: parse_p2_cap_json distinguishes omitted ci_workflows (None -> fail closed) from explicit [] (() -> zero-CI graduation).
        base_cfg = config.load_config(STARTER_CFG)
        emitted_zero = json.loads(p2_gate_bridge.p2_cap_json_from_config(base_cfg, ci_workflows=()))
        emitted_cond = json.loads(p2_gate_bridge.p2_cap_json_from_config(base_cfg, ci_workflows=None))
        self.assertEqual(emitted_zero["ci_workflows"], [])
        self.assertNotIn("ci_workflows", emitted_cond)
        self.assertIsNone(p2_gate_bridge.parse_p2_cap_json('{"p2_round_limit":6}')[2])  # type: ignore[index]
        self.assertEqual(p2_gate_bridge.parse_p2_cap_json('{"p2_round_limit":6,"ci_workflows":[]}')[2], ())  # type: ignore[index]
        # codex:d0ad01398d26d7911189: When ci_workflows is omitted (None, e.g. conditional-only PR CI), fail closed while run evidence is missing (0 non-auxiliary PR runs), and allow graduation once >=1 PR-tied non-auxiliary CI run and its checks succeed.
        self.assertFalse(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=None, runner=_mk_runner([], [], [])))
        self.assertFalse(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=None, runner=_mk_runner(aux_only_runs, aux_only_checks, gate_only_statuses)))
        self.assertTrue(p2_gate_bridge._gh_check_ci_passed(REPO, h2, pr_number=22, ci_workflows=None, runner=_mk_runner(ref_runs, ref_checks, [])))
        # End-to-end graduation with omitted ci_workflows fails closed on 0 CI runs and graduates cleanly once conditional PR CI runs & succeeds; explicit ci_workflows: [] graduates cleanly on 0 CI runs.
        comments6, diffs6 = _rounds_fixture(6)
        omitted_ci_cfg = json.dumps({"p2_round_limit": 6, "p2_limit_require_owner": False, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision"})
        with mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_mk_runner(aux_only_runs, aux_only_checks, gate_only_statuses)):
            self.assertIsNone(p2_gate_bridge.evaluate_and_graduate_from_gate(
                repo=REPO, pr_number=22, head_sha=_sha(6), lanes=LANES, required_lanes=LANES, comments=comments6, labels={"claude-audit-done"},
                trusted_comment_author=lambda _ln, a, _b, _cid, _s: a in {"codex-audit-bot", "claude-audit-bot"},
                p2_cap_json=omitted_ci_cfg, io=_FakeIO(open_issue=None, next_issue=611), compare_heads=lambda _r, p, c: diffs6.get((p, c)),
            ))
        cond_io, cond_posts = _FakeIO(open_issue=None, next_issue=613), []
        with mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_mk_runner(ref_runs, ref_checks, [])):
            dec_cond = p2_gate_bridge.evaluate_and_graduate_from_gate(
                repo=REPO, pr_number=22, head_sha=_sha(6), lanes=LANES, required_lanes=LANES, comments=comments6, labels={"claude-audit-done"},
                trusted_comment_author=lambda _ln, a, _b, _cid, _s: a in {"codex-audit-bot", "claude-audit-bot"},
                p2_cap_json=omitted_ci_cfg, io=cond_io, compare_heads=lambda _r, p, c: diffs6.get((p, c)),
                post_pr_comment=lambda _r, _p, b: cond_posts.append(b), pr_changed_files=("src/app.py",),
            )
        assert dec_cond is not None
        self.assertEqual((dec_cond.gate_state, dec_cond.action, dec_cond.followup_issue_ref, len(cond_posts)), ("success", "graduated", f"{REPO}#613", 1))
        zero_ci_cfg = json.dumps({"ci_workflows": [], "p2_round_limit": 6, "p2_limit_require_owner": False, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision"})
        zero_io, zero_posts = _FakeIO(open_issue=None, next_issue=612), []
        with mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_mk_runner(aux_only_runs, aux_only_checks, gate_only_statuses)):
            dec_zero = p2_gate_bridge.evaluate_and_graduate_from_gate(
                repo=REPO, pr_number=22, head_sha=_sha(6), lanes=LANES, required_lanes=LANES, comments=comments6, labels={"claude-audit-done"},
                trusted_comment_author=lambda _ln, a, _b, _cid, _s: a in {"codex-audit-bot", "claude-audit-bot"},
                p2_cap_json=zero_ci_cfg, io=zero_io, compare_heads=lambda _r, p, c: diffs6.get((p, c)),
                post_pr_comment=lambda _r, _p, b: zero_posts.append(b), pr_changed_files=("src/app.py",),
            )
        assert dec_zero is not None
        self.assertEqual((dec_zero.gate_state, dec_zero.action, dec_zero.followup_issue_ref, len(zero_posts)), ("success", "graduated", f"{REPO}#612", 1))

    def test_v114_default_fail_closed_ci_discovery_concurrency_and_protected_checkin(self) -> None:
        from code_mower import decisions as cm_decisions
        base_cfg = config.load_config(STARTER_CFG)
        # 1-2. #1288 items 2 & 5 + #1284 item 2: default ci_workflows=None; branches:[main]/branches-ignore required; push/tags-ignore fails closed.
        self.assertNotIn("ci_workflows", json.loads(p2_gate_bridge.p2_cap_json_from_config(base_cfg)))
        self.assertEqual((p2_gate_bridge._gha_branches_match(["*", "!main", "*"], "main"), p2_gate_bridge._gha_branches_match(["*", "!main"], "main")), (True, False))
        comments, diffs, head, cfg_json = *_rounds_fixture(6), _sha(6), p2_gate_bridge.p2_cap_json_from_config(base_cfg, owner_decision_label="owner-decision", ci_workflows=())
        def trust(_ln: object, a: str, _b: str, _cid: object, _s: str | None) -> bool:
            return a in {"codex-audit-bot", "claude-audit-bot", "github-actions[bot]"}
        live_pr, deleted_ids, post_calls2 = [], [], []
        gkw: dict[str, object] = dict(repo=REPO, pr_number=880, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_json, io=_FakeIO(open_issue=None, next_issue=901), compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, _s: True)
        dec_race = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**gkw, "pr_number": 875, "io": _FakeIO(open_issue=None, next_issue=900)}, post_pr_comment=lambda _r, _p, b: (live_pr.extend([{"id": 700, "user": {"login": "github-actions[bot]"}, "body": b}, {"id": 701, "user": {"login": "github-actions[bot]"}, "body": b}]), 701)[1], list_pr_comments=lambda _r, _p: list(live_pr), delete_pr_comment=lambda _r, cid: deleted_ids.append(cid), pr_changed_files=("src/app.py",))  # type: ignore[arg-type]
        dec_race2 = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**gkw, "pr_number": 875, "io": _FakeIO(open_issue=900, author="github-actions[bot]")}, post_pr_comment=lambda _r, _p, b: (post_calls2.append(b), 702)[1], list_pr_comments=lambda _r, _p: list(live_pr[:1]), pr_changed_files=("src/app.py",))  # type: ignore[arg-type]
        self.assertEqual((dec_race.action if dec_race else None, deleted_ids, dec_race2.action if dec_race2 else None, post_calls2, p2_gate_bridge._run_matches_pr({"pull_requests": [{"number": 875, "base": {"ref": "main"}}]}, 875, expected_base_ref="main"), p2_gate_bridge._run_matches_pr({"pull_requests": [{"number": 875, "base": {"ref": "dev"}}]}, 875, expected_base_ref="main"), p2_gate_bridge._run_matches_pr({"pull_requests": [{"number": 875}]}, 875, expected_base_ref="main"), config.protected_paths_from_config(base_cfg), config.validate_config({**base_cfg, "audit": {**base_cfg["audit"], "protected_paths": [".github/workflows/", "infra/"]}}), bool(config.validate_config({**base_cfg, "audit": {**base_cfg["audit"], "protected_paths": ["../escape"]}})), config.matched_protected_paths(("src/app.py", ".github/workflows/ci.yml", "code-mower.yml", "CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS", ".code-mower/AGENT_RULES.md", "tests/code-mower.yml"))), ("graduated", [701], "graduated", [], True, False, False, config.DEFAULT_PROTECTED_PATHS, [], True, (".code-mower/AGENT_RULES.md", ".github/CODEOWNERS", ".github/workflows/ci.yml", "CODEOWNERS", "code-mower.yml", "docs/CODEOWNERS")))
        chk_io, chk_posts, chk_labels, call_order, sa_lbls, fail_lbls, no_ov_posts, rb_del, rec_lbls, rm_lbls = gkw["io"], [], [], [], [], [], [], [], [], []
        dec_prot = p2_gate_bridge.evaluate_and_graduate_from_gate(**gkw, post_pr_comment=lambda _r, _p, b: (call_order.append("comment"), chk_posts.append(b))[1], add_pr_label=lambda _r, _p, lbl: (call_order.append(f"label:{lbl}"), chk_labels.append(lbl))[1], needs_owner_label="needs-owner", pr_changed_files=("src/app.py", ".github/workflows/code-mower.yml"))  # type: ignore[arg-type]
        p2_gate_bridge.evaluate_and_graduate_from_gate(**gkw, post_pr_comment=lambda *_a: None, add_pr_label=lambda _r, _p, lbl: sa_lbls.append(lbl), pr_changed_files=(".github/workflows/ci.yml",))  # type: ignore[arg-type]
        p2_gate_bridge.evaluate_and_graduate_from_gate(**gkw, post_pr_comment=lambda _r, _p, b: no_ov_posts.append(b), add_pr_label=lambda *_a: None, gate_override_label="", pr_changed_files=(".github/workflows/ci.yml",))  # type: ignore[arg-type]
        self.assertRaises(RuntimeError, p2_gate_bridge.evaluate_and_graduate_from_gate, **gkw, post_pr_comment=lambda *_a: (_ for _ in ()).throw(RuntimeError("boom")), add_pr_label=lambda _r, _p, lbl: fail_lbls.append(lbl), needs_owner_label="needs-owner", pr_changed_files=(".github/workflows/ci.yml",))
        self.assertRaises(RuntimeError, p2_gate_bridge.evaluate_and_graduate_from_gate, **gkw, post_pr_comment=lambda *_a: 777, delete_pr_comment=lambda _r, cid: rb_del.append(cid), add_pr_label=lambda *_a: (_ for _ in ()).throw(RuntimeError("lbl fail")), needs_owner_label="needs-owner", pr_changed_files=(".github/workflows/ci.yml",))
        body = chk_posts[0]
        self.assertEqual((dec_prot.gate_state if dec_prot else None, dec_prot.action if dec_prot else None, chk_labels, call_order, sa_lbls, fail_lbls, rb_del, "--add-label" in no_ov_posts[0], chk_io.comments, f"<!-- CODE_MOWER_P2_OWNER_CHECKIN: head_sha={head} -->" in body and "resolved across rounds: 5" in body and "CODE_MOWER_DECISION" in body and "gate:override" in body and "codex:00000006" in body and cm_decisions.DECISION_MARKER_RE.search(body) is None), ("pending", "owner_checkin_needed", ["owner-decision", "needs-owner"], ["comment", "label:owner-decision", "label:needs-owner"], ["owner-decision"], [], [], False, {}, True))
        chk_cmt, bot_ev = [{"id": 990, "user": {"login": "github-actions[bot]"}, "created_at": "2026-04-01T16:00:00Z", "body": body}], [{"event": "labeled", "created_at": "2026-04-01T16:00:02Z", "label": {"name": "needs-owner"}, "actor": {"login": "github-actions[bot]"}}]
        reused_ev = [*bot_ev, {"event": "unlabeled", "created_at": "2026-04-01T16:05:00Z", "label": {"name": "needs-owner"}, "actor": {"login": "octocat"}}, {"event": "labeled", "created_at": "2026-04-01T16:06:00Z", "label": {"name": "needs-owner"}, "actor": {"login": "github-actions[bot]"}}]
        self.assertEqual((p2_gate_bridge.is_bot_p2_checkin_hold(chk_cmt, bot_ev, head_sha=head, needs_owner_label="needs-owner", owner_decision_label="owner-decision", labels={"needs-owner", "owner-decision"}, trusted_authors=("github-actions[bot]",)), p2_gate_bridge.is_bot_p2_checkin_hold([*chk_cmt, {"id": 991, "user": {"login": "github-actions[bot]"}, "created_at": "2026-04-01T16:30:00Z", "body": body.replace(head, _sha(7))}], bot_ev, head_sha=_sha(7), needs_owner_label="needs-owner", owner_decision_label="owner-decision", labels={"needs-owner", "owner-decision"}, trusted_authors=("github-actions[bot]",)), p2_gate_bridge.is_bot_p2_checkin_hold(chk_cmt, [{"event": "labeled", "created_at": "2026-04-01T15:59:00Z", "label": {"name": "needs-owner"}, "actor": {"login": "github-actions[bot]"}}], head_sha=head, needs_owner_label="needs-owner", owner_decision_label="owner-decision", labels={"needs-owner", "owner-decision"}, trusted_authors=("github-actions[bot]",)), p2_gate_bridge.is_bot_p2_checkin_hold(chk_cmt, reused_ev, head_sha=head, needs_owner_label="needs-owner", owner_decision_label="owner-decision", labels={"needs-owner", "owner-decision"}, trusted_authors=("github-actions[bot]",))), ((True, True), (True, True), (False, False), (False, False)))
        dec_prot2 = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**gkw, "labels": {"claude-audit-done", "owner-decision"}}, post_pr_comment=lambda _r, _p, b: chk_posts.append(b), list_pr_comments=lambda _r, _p: [p2_gate_bridge.FollowupIssueComment(body, "github-actions[bot]", 990, "2026-04-01T16:00:00Z")], add_pr_label=lambda _r, _p, lbl: rec_lbls.append(lbl), needs_owner_label="needs-owner", pr_changed_files=(".github/workflows/code-mower.yml",), events=[])  # type: ignore[arg-type]
        p2_gate_bridge.evaluate_and_graduate_from_gate(**{**gkw, "comments": [*comments, *chk_cmt]}, post_pr_comment=lambda *_a: None, add_pr_label=lambda _r, _p, lbl: rm_lbls.append(lbl), needs_owner_label="needs-owner", pr_changed_files=(".github/workflows/code-mower.yml",), events=reused_ev)  # type: ignore[arg-type]
        bd = [0]
        self.assertEqual((dec_prot2.gate_state if dec_prot2 else None, len(chk_posts), rec_lbls, rm_lbls, p2_gate_bridge.evaluate_and_graduate_from_gate(**{**gkw, "pr_number": 875, "p2_cap_json": p2_gate_bridge.p2_cap_json_from_config(base_cfg, owner_decision_label="owner-decision", ci_workflows=(".github/workflows/ci.yml",), ci_default_branches=("main",)), "io": _FakeIO(open_issue=900, author="github-actions[bot]")}, post_pr_comment=lambda *_a: None, pr_changed_files=("src/app.py",), pr_base_ref="release/v1"), p2_gate_bridge.evaluate_and_graduate_from_gate(**gkw, fetch_pr_files=lambda _r, _p: None), p2_gate_bridge._gh_list_pr_files(REPO, 880, head_sha=head, base_sha=_sha(1), runner=lambda c, _s, _t: subprocess.CompletedProcess(c, 0, json.dumps({"merge_base_commit": {"sha": _sha(1)}, "files": [{"filename": "src/new.py", "previous_filename": ".github/workflows/old.yml"}]}), "")), p2_gate_bridge._gh_list_pr_files(REPO, 880, head_sha=head, runner=lambda c, _s, _t: subprocess.CompletedProcess(c, 0, json.dumps({"head": {"sha": head}, "base": {"sha": _sha(1) if (bd.__setitem__(0, bd[0] + 1) or bd[0] == 1) else _sha(2), "ref": "main"}} if "/pulls/880" in c[-1] and "/files" not in c[-1] else [[{"filename": "src/a.py"}]]), "")), p2_gate_bridge._gh_list_pr_files(REPO, 880, runner=lambda c, _s, _t: subprocess.CompletedProcess(c, 0, "", "")), p2_gate_bridge._gh_list_pr_files(REPO, 880, runner=lambda c, _s, _t: subprocess.CompletedProcess(c, 0, json.dumps([[{"filename": f"f{i}.py"} for i in range(3000)]]), ""))), ("pending", 1, ["needs-owner"], ["owner-decision"], None, None, (".github/workflows/old.yml", "src/new.py"), None, None, None))  # type: ignore[arg-type]

    def test_gate_publisher_config_and_grok_build_defaults(self) -> None:
        base_cfg = config.load_config(STARTER_CFG)
        self.assertEqual((config.gate_publisher_from_config(base_cfg), config.gate_publisher_from_config({**base_cfg, "gate": {"publisher": "cloud_app"}}), config.gate_publisher_from_config({**base_cfg, "gate": {"publisher": "actions"}}), config.gate_publisher_from_config({**base_cfg, "gate": {}}), config.validate_config({**base_cfg, "gate": {"publisher": "cloud_app"}}), config.validate_config({**base_cfg, "gate": {"publisher": "actions"}})), ("actions", "cloud_app", "actions", "actions", [], []))
        for bad_gate in ("cloud_app", {"publisher": "bogus"}, {"publisher": None}, {"unknown": "x"}):
            self.assertTrue(bool(config.validate_config({**base_cfg, "gate": bad_gate})), bad_gate)
            self.assertRaises(ValueError, config.gate_publisher_from_config, {**base_cfg, "gate": bad_gate})
        gb_cfg = {**base_cfg, "builder_identity": {**base_cfg["builder_identity"], "fix_round_mentions": {**base_cfg["builder_identity"]["fix_round_mentions"], "grok-build": "@Build"}, "trailers": {**base_cfg["builder_identity"]["trailers"], "CODE_MOWER_BUILDER:grok-build": "grok-build", "CODE_MOWER_BUILDER:grok_build": "cursor"}}}
        self.assertEqual(config.validate_config(gb_cfg), [])

    def test_v115_shadow_gate_exclusion_pending_ci_and_checkin_ref_guards(self) -> None:
        raw_cfg = config.load_config(STARTER_CFG)
        base_cfg = {**raw_cfg, "audit": {**raw_cfg["audit"], "p2_round_limit": 6}}
        comments, diffs, head = *_rounds_fixture(6), _sha(6)
        def trust(_ln: object, a: str, _b: str, _cid: object, _s: str | None) -> bool:
            return a in {"codex-audit-bot", "claude-audit-bot", "github-actions[bot]"}
        def _mk_ci_runner(runs: list[dict], checks: list[dict], statuses: list[dict], *, refs: tuple[str, str, str] | None = None):
            h_sha, b_sha, b_ref = refs or (head, _sha(1), "main")
            def _run(cmd: Sequence[str], _s: str | None, _t: float) -> subprocess.CompletedProcess[str]:
                ep = cmd[-1]
                body = {"total_count": len(runs), "workflow_runs": runs} if "/actions/runs" in ep else ({"total_count": len(checks), "check_runs": checks} if "/check-runs" in ep else ({"total_count": len(statuses), "statuses": statuses} if "/status" in ep else ({"head": {"sha": h_sha}, "base": {"sha": b_sha, "ref": b_ref}} if "/pulls/" in ep else {})))
                return subprocess.CompletedProcess(cmd, 0, json.dumps(body), "")
            return _run
        ok_run = [{"id": 10, "workflow_id": 1, "check_suite_id": 100, "name": "CI", "event": "pull_request", "path": ".github/workflows/ci.yml", "pull_requests": [{"number": 42, "base": {"ref": "main"}}], "status": "completed", "conclusion": "success"}]
        ok_chk = [{"id": 10, "name": "test", "status": "completed", "conclusion": "success", "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 100}}]
        pend_run, pend_chk, fail_run, skip_run = [{**ok_run[0], "status": "in_progress", "conclusion": None}], [{**ok_chk[0], "status": "in_progress", "conclusion": None}], [{**ok_run[0], "status": "completed", "conclusion": "failure"}], [{**ok_run[0], "status": "completed", "conclusion": "skipped"}]
        shadow_statuses, shadow_pend, custom_shadow = [{"context": "code-mower/gate", "state": "failure"}, {"context": "code-mower/gate-shadow", "state": "failure"}, {"context": "ci/lint", "state": "success"}], [{"context": "code-mower/gate-shadow", "state": "pending"}, {"context": "ci/lint", "state": "success"}], [{"context": "code-mower/custom-shadow", "state": "failure"}, {"context": "ci/lint", "state": "success"}]
        shadow_chk = [*ok_chk, {"id": 11, "name": "code-mower/gate-shadow", "status": "completed", "conclusion": "failure", "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 101}}]

        # 1. #1300: code-mower/gate-shadow (and configurable shadow_gate_context) excluded from CI checks/statuses; real failures/pending preserved.
        ci_st = p2_gate_bridge._gh_check_ci_state
        with mock.patch.dict(os.environ, {"GITHUB_WORKFLOW_REF": "", "GITHUB_WORKFLOW_SHA": ""}, clear=False):
            self.assertEqual((p2_gate_bridge._gh_check_ci_passed(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(ok_run, shadow_chk, shadow_statuses)), ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(ok_run, ok_chk, shadow_pend)), p2_gate_bridge._gh_check_ci_passed(REPO, head, pr_number=42, shadow_gate_context="code-mower/custom-shadow", ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(ok_run, ok_chk, custom_shadow)), p2_gate_bridge._gh_check_ci_passed(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(ok_run, ok_chk, custom_shadow)), ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(pend_run, pend_chk, shadow_statuses)), ci_st(REPO, head, pr_number=42, ci_workflows=None, runner=_mk_ci_runner(pend_run, pend_chk, shadow_statuses)), ci_st(REPO, head, pr_number=42, ci_workflows=None, watched_ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(pend_run, pend_chk, shadow_statuses)), ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(ok_run, ok_chk, [*shadow_statuses, {"context": "Vercel", "state": "pending"}])), ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(fail_run, pend_chk, [{"context": "Vercel", "state": "pending"}])), ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_ci_runner(skip_run, ok_chk, [{"context": "Vercel", "state": "pending"}]))), (True, "passed", True, False, "pending", "failed", "pending", "failed", "failed", "failed"))

        cfg_ci = p2_gate_bridge.p2_cap_json_from_config(base_cfg, owner_decision_label="owner-decision", ci_workflows=(".github/workflows/ci.yml",))
        grad_io, grad_posts = _FakeIO(open_issue=None, next_issue=910), []
        with mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_mk_ci_runner(ok_run, shadow_chk, shadow_statuses)):
            dec_shadow = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_ci, io=grad_io, compare_heads=lambda _r, p, c: diffs.get((p, c)), post_pr_comment=lambda _r, _p, b: grad_posts.append(b), pr_changed_files=("src/app.py",))
        self.assertEqual((dec_shadow.gate_state if dec_shadow else None, dec_shadow.action if dec_shadow else None, len(grad_posts)), ("success", "graduated", 1))
        # 2. #1300 pending state: Round 6/6 with only HEAD CI pending returns pending/ci_pending_on_head without mutating issues/comments; failed prior round or failed HEAD stays None.
        pend_io, pend_posts = _FakeIO(open_issue=None, next_issue=911), []
        dec_pend = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_ci, io=pend_io, compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, s: "pending" if s == head else "passed", post_pr_comment=lambda _r, _p, b: pend_posts.append(b), pr_changed_files=("src/app.py",))
        owner_cfg = p2_gate_bridge.p2_cap_json_from_config({**base_cfg, "audit": {**base_cfg["audit"], "p2_limit_require_owner": True}}, owner_decision_label="owner-decision", ci_workflows=(".github/workflows/ci.yml",))
        dec_pend_od = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=owner_cfg, io=pend_io, compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, s: "pending" if s == head else "passed", post_pr_comment=lambda _r, _p, b: pend_posts.append(b), pr_changed_files=("src/app.py",))
        dec_pend_prot = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_ci, io=pend_io, compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, s: "pending" if s == head else "passed", pr_changed_files=(".github/workflows/ci.yml",))
        dec_pend_short = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_ci, io=pend_io, compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, s: "failed" if s == _sha(5) else ("pending" if s == head else "passed"), pr_changed_files=("src/app.py",))
        pend_drift_calls = [0]
        dec_pend_stale = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_ci, io=pend_io, compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, s: "pending" if s == head else "passed", pr_base_ref="main", pr_base_sha=_sha(1), fetch_pr_files=lambda _r, _p: ("src/app.py",), fetch_pr_refs=lambda _r, _p: (head, _sha(1) if (pend_drift_calls.__setitem__(0, pend_drift_calls[0] + 1) or pend_drift_calls[0] == 1) else _sha(2), "main"))
        assert dec_pend is not None and dec_pend_od is not None and dec_pend_prot is not None and dec_pend_stale is not None
        self.assertEqual((dec_pend.gate_state, dec_pend.action, "waiting for CI before auto-graduation" in dec_pend.gate_description, dec_pend_od.gate_state, "owner decision" in dec_pend_od.gate_description, "owner check-in" in dec_pend_prot.gate_description, pend_posts, pend_io.comments, dec_pend_short, dec_pend_stale.gate_state, dec_pend_stale.action), ("pending", "ci_pending_on_head", True, "pending", True, True, [], {}, None, "skip", "stale_refs"))
        # 3. #1159: Same-head base change guards, stale file-list fetch, and pre-label ref recheck.
        cfg_zero = p2_gate_bridge.p2_cap_json_from_config(base_cfg, owner_decision_label="owner-decision", ci_workflows=())
        base_kw: dict[str, object] = dict(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_zero, io=_FakeIO(open_issue=None, next_issue=912), compare_heads=lambda _r, p, c: diffs.get((p, c)), check_ci_passed=lambda _r, _s: True, needs_owner_label="needs-owner")
        posts_v1, lbls_v1, posts_main, lbls_main, posts_bc, lbls_bc, posts_bc2 = [], [], [], [], [], [], []
        p2_gate_bridge.evaluate_and_graduate_from_gate(**base_kw, pr_base_ref="release/v1", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), post_pr_comment=lambda _r, _p, b: (posts_v1.append(b), 801)[1], add_pr_label=lambda _r, _p, lbl: lbls_v1.append(lbl))  # type: ignore[arg-type]
        prior_cmt = [{"id": 801, "user": {"login": "github-actions[bot]"}, "created_at": "2026-04-01T16:00:00Z", "body": posts_v1[0]}]
        prior_evs = [{"event": "labeled", "created_at": "2026-04-01T16:00:02Z", "label": {"name": "needs-owner"}, "actor": {"login": "github-actions[bot]"}}, {"event": "unlabeled", "created_at": "2026-04-01T16:05:00Z", "label": {"name": "needs-owner"}, "actor": {"login": "octocat"}}, {"event": "unlabeled", "created_at": "2026-04-01T16:05:00Z", "label": {"name": "owner-decision"}, "actor": {"login": "octocat"}}]
        dec_new_base = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "comments": [*comments, *prior_cmt]}, pr_base_ref="main", pr_base_sha=_sha(2), pr_changed_files=(".github/workflows/ci.yml",), events=prior_evs, post_pr_comment=lambda _r, _p, b: (posts_main.append(b), 802)[1], add_pr_label=lambda _r, _p, lbl: lbls_main.append(lbl))  # type: ignore[arg-type]
        bc_evs = [*prior_evs[:1], {"event": "base_ref_changed", "created_at": "2026-04-01T16:00:00Z"}]
        p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "comments": [*comments, *prior_cmt]}, pr_base_ref="release/v1", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), events=[*prior_evs, {"event": "base_ref_changed", "created_at": "2026-04-01T16:00:00Z"}], post_pr_comment=lambda _r, _p, b: (posts_bc.append(b), 803)[1], add_pr_label=lambda _r, _p, lbl: lbls_bc.append(lbl))  # type: ignore[arg-type]
        fresh_bc_cmt = {"id": 803, "user": {"login": "github-actions[bot]"}, "created_at": "2026-04-01T16:00:00Z", "body": posts_bc[0]}
        p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "comments": [*comments, *prior_cmt, fresh_bc_cmt]}, pr_base_ref="release/v1", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), events=[*prior_evs, {"event": "base_ref_changed", "created_at": "2026-04-01T16:00:00Z"}], post_pr_comment=lambda _r, _p, b: (posts_bc2.append(b), 807)[1], add_pr_label=lambda *_a: None)  # type: ignore[arg-type]
        self.assertEqual((dec_new_base.action if dec_new_base else None, len(posts_main), lbls_main, len(posts_bc), posts_bc2, lbls_bc, p2_gate_bridge.is_bot_p2_checkin_hold(prior_cmt, bc_evs, head_sha=head, needs_owner_label="needs-owner", owner_decision_label="owner-decision", labels={"needs-owner", "owner-decision"}, trusted_authors=("github-actions[bot]",)), p2_gate_bridge.is_bot_p2_checkin_hold([*prior_cmt, fresh_bc_cmt], bc_evs, head_sha=head, needs_owner_label="needs-owner", owner_decision_label="owner-decision", labels={"needs-owner", "owner-decision"}, trusted_authors=("github-actions[bot]",))), ("owner_checkin_needed", 1, ["owner-decision", "needs-owner"], 1, [], ["owner-decision", "needs-owner"], (True, False), (True, True)))
        # Unscoped legacy check-in comment never suppresses a fresh scoped check-in; merge_base_sha binds scope token; malformed base_ref_changed fails closed; live-events mode fetches REST base_ref_changed; pinned GITHUB_WORKFLOW_SHA gates pending CI.
        leg_posts, bad_bc_posts, rw_posts, rw_lbls, live_sc_posts, live_sc_lbls = [], [], [], [], [], []
        legacy_cmt = [{"id": 804, "user": {"login": "github-actions[bot]"}, "created_at": "2026-04-01T16:00:00Z", "body": "\n".join(ln for ln in posts_v1[0].splitlines() if p2_gate_bridge.P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX not in ln) + "\n"}]
        p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "comments": [*comments, *legacy_cmt]}, pr_base_ref="release/v1", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), events=prior_evs, post_pr_comment=lambda _r, _p, b: (leg_posts.append(b), 805)[1], add_pr_label=lambda *_a: None)  # type: ignore[arg-type]
        mb_res = (p2_gate_bridge._gh_list_pr_files_with_merge_base(REPO, 42, head_sha=head, base_sha=_sha(2), runner=lambda c, _s, _t: subprocess.CompletedProcess(c, 0, json.dumps({"merge_base_commit": {"sha": _sha(1)}, "files": [{"filename": ".github/workflows/ci.yml"}]}), "")), p2_gate_bridge._gh_list_pr_files_with_merge_base(REPO, 42, head_sha=head, base_sha=_sha(2), runner=lambda c, _s, _t: subprocess.CompletedProcess(c, 0, json.dumps({"files": [{"filename": ".github/workflows/ci.yml"}]}) if "/compare/" in c[-1] else "", "")))
        dec_bad_bc = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "comments": [*comments, *prior_cmt]}, pr_base_ref="release/v1", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), events=[{"event": "base_ref_changed", "created_at": "not-a-date"}], post_pr_comment=lambda _r, _p, b: (bad_bc_posts.append(b), 806)[1], add_pr_label=lambda *_a: None)  # type: ignore[arg-type]
        live_io, live_lbls = _FakeIO(open_issue=None, next_issue=913, author="github-actions[bot]"), []
        with mock.patch.object(p2_gate_bridge, "_gh_list_issue_events", return_value=[{"event": "base_ref_changed", "created_at": "2026-04-01T16:10:00Z"}]):
            p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "io": live_io, "comments": [*comments, *prior_cmt]}, pr_base_ref="release/v1", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), events=prior_evs, add_pr_label=lambda _r, _p, lbl: live_lbls.append(lbl))  # type: ignore[arg-type]
        with mock.patch.object(p2_gate_bridge, "_gh_list_pr_files_with_merge_base", return_value=((".github/workflows/ci.yml",), _sha(2))):
            p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "comments": [*comments, *prior_cmt]}, pr_base_ref="release/v1", pr_base_sha=_sha(2), events=prior_evs, post_pr_comment=lambda _r, _p, b: (rw_posts.append(b), 809)[1], add_pr_label=lambda _r, _p, lbl: rw_lbls.append(lbl))  # type: ignore[arg-type]
            p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "comments": [*comments, {"id": 809, "user": {"login": "github-actions[bot]"}, "created_at": "2026-04-01T16:00:00Z", "body": rw_posts[0].replace(" bc=0 ", " ")}]}, pr_base_ref="release/v1", pr_base_sha=_sha(2), events=prior_evs, post_pr_comment=lambda _r, _p, b: (live_sc_posts.append(b), 812)[1], add_pr_label=lambda _r, _p, lbl: live_sc_lbls.append(lbl))  # type: ignore[arg-type]
        import base64
        _mk_wf_runner = lambda y, rs: (lambda inner: (lambda cmd, s, t: subprocess.CompletedProcess(cmd, 0, json.dumps({"type": "file", "encoding": "base64", "content": base64.b64encode(y.encode()).decode()}), "") if "/contents/.github/workflows/code-mower-gate.yml?ref=" in cmd[-1] else inner(cmd, s, t)))(_mk_ci_runner(rs, pend_chk, shadow_statuses))  # noqa: E731
        wf_env = {"GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/code-mower-gate.yml@refs/heads/main", "GITHUB_WORKFLOW_SHA": _sha(1), "GITHUB_WORKSPACE": ""}
        with mock.patch.dict(os.environ, wf_env, clear=False):
            wf_ok = (p2_gate_bridge._watched_workflows_from_active_gate(REPO, run_cmd=_mk_wf_runner("on:\n  workflow_run:\n    workflows: [\"CI\"]\njobs: {}\n", pend_run)), ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_wf_runner("on:\n  workflow_run:\n    workflows: [\"CI\"]\njobs: {}\n", pend_run)), ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=_mk_wf_runner("on:\n  workflow_run:\n    workflows: [\"CI\"]\njobs: {}\n", [{**pend_run[0], "name": "Other"}])), p2_gate_bridge._watched_workflows_from_active_gate(REPO, run_cmd=_mk_wf_runner("on:\n  workflow_run:\n    workflows: [\"CI\"]\n    branches: [main]\njobs: {}\n", pend_run)), p2_gate_bridge._watched_workflows_from_active_gate(REPO, run_cmd=lambda c, _s, _t: (_ for _ in ()).throw(subprocess.TimeoutExpired(c, 1.0))), ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), runner=lambda c, s, t: (_ for _ in ()).throw(AssertionError("unexpected lookup")) if "/contents/" in c[-1] else _mk_ci_runner(ok_run, ok_chk, shadow_statuses)(c, s, t)))
        with mock.patch.dict(os.environ, {**wf_env, "GITHUB_WORKFLOW_SHA": ""}, clear=False):
            self.assertEqual((len(leg_posts), mb_res, dec_bad_bc, bad_bc_posts, len(live_io.comments.get(42, ())), live_lbls, len(rw_posts), rw_lbls, live_sc_posts, live_sc_lbls, wf_ok, p2_gate_bridge._watched_workflows_from_active_gate(REPO)), (1, (((".github/workflows/ci.yml",), _sha(1)), None), None, [], 1, ["owner-decision", "needs-owner"], 1, ["owner-decision", "needs-owner"], [], [], (("CI",), "pending", "failed", (), (), "passed"), ()))
        dec_stale_files = p2_gate_bridge.evaluate_and_graduate_from_gate(**base_kw, pr_base_ref="main", pr_base_sha=_sha(1), fetch_pr_files=lambda _r, _p: None, fetch_pr_refs=lambda _r, _p: (head, _sha(2), "main"))  # type: ignore[arg-type]
        ref_calls, race_lbls, race_dels, od_calls, od_lbls, od_dels = [0], [], [], [0], [], []
        dec_lbl_race = p2_gate_bridge.evaluate_and_graduate_from_gate(**base_kw, pr_base_ref="main", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), fetch_pr_refs=lambda _r, _p: (head if (ref_calls.__setitem__(0, ref_calls[0] + 1) or ref_calls[0] == 1) else _sha(7), _sha(1), "main"), post_pr_comment=lambda _r, _p, _b: 810, delete_pr_comment=lambda _r, cid: race_dels.append(cid), add_pr_label=lambda _r, _p, lbl: race_lbls.append(lbl))  # type: ignore[arg-type]
        dec_od_race = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**base_kw, "p2_cap_json": owner_cfg}, pr_base_ref="main", pr_base_sha=_sha(1), pr_changed_files=("src/app.py",), fetch_pr_refs=lambda _r, _p: (head, _sha(1) if (od_calls.__setitem__(0, od_calls[0] + 1) or od_calls[0] == 1) else _sha(2), "main"), post_pr_comment=lambda _r, _p, _b: 811, delete_pr_comment=lambda _r, cid: od_dels.append(cid), add_pr_label=lambda _r, _p, lbl: od_lbls.append(lbl))  # type: ignore[arg-type]
        self.assertEqual((dec_stale_files.gate_state if dec_stale_files else None, dec_stale_files.action if dec_stale_files else None, dec_lbl_race.gate_state if dec_lbl_race else None, dec_lbl_race.action if dec_lbl_race else None, race_lbls, race_dels, dec_od_race.gate_state if dec_od_race else None, dec_od_race.action if dec_od_race else None, od_lbls, od_dels), ("skip", "stale_refs", "skip", "stale_refs", [], [810], "skip", "stale_refs", [], [811]))

    def test_v116_force_push_checkin_and_events_timeline_1321(self) -> None:
        seen_urls, (comments6, diffs6), cfg_zero, trust, p1, fp_io, fp_lbls = [], _rounds_fixture(6), p2_gate_bridge.p2_cap_json_from_config(config.load_config(STARTER_CFG), owner_decision_label="owner-decision", ci_workflows=()), (lambda _ln, a, _b, _cid, _s: a in {"codex-audit-bot", "claude-audit-bot"}), [], _FakeIO(open_issue=None, next_issue=952, author="github-actions[bot]"), []
        p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=_sha(6), lanes=LANES, required_lanes=LANES, comments=comments6, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_zero, io=_FakeIO(open_issue=None, next_issue=950), compare_heads=lambda _r, p, c: diffs6.get((p, c)), check_ci_passed=lambda _r, _s: True, needs_owner_label="needs-owner", pr_base_ref="main", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), post_pr_comment=lambda _r, _p, b: (p1.append(b), 951)[1], add_pr_label=lambda *_a: None)
        prior_ci, fp_evs = [{"id": 951, "user": {"login": "github-actions[bot]"}, "created_at": "2026-04-01T16:00:00Z", "body": p1[0]}], [{"event": "labeled", "created_at": "2026-04-01T16:00:02Z", "label": {"name": "needs-owner"}, "actor": {"login": "github-actions[bot]"}}, {"event": "base_ref_force_pushed", "created_at": "2026-04-01T16:10:00Z"}]
        with mock.patch.object(p2_gate_bridge, "_gh_list_issue_events", return_value=fp_evs):
            p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=_sha(6), lanes=LANES, required_lanes=LANES, comments=[*comments6, *prior_ci], labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg_zero, io=fp_io, compare_heads=lambda _r, p, c: diffs6.get((p, c)), check_ci_passed=lambda _r, _s: True, needs_owner_label="needs-owner", pr_base_ref="main", pr_base_sha=_sha(1), pr_changed_files=(".github/workflows/ci.yml",), add_pr_label=lambda _r, _p, lbl: fp_lbls.append(lbl))
        self.assertEqual((p2_gate_bridge._gh_list_issue_events(REPO, 42, runner=lambda c, _s, _t: (seen_urls.append(c[-1]), subprocess.CompletedProcess(c, 0, json.dumps([[{"event": "base_ref_force_pushed", "created_at": "2026-04-01T16:10:00Z"}]]), ""))[1]), seen_urls, p2_gate_bridge.is_bot_p2_checkin_hold(prior_ci, fp_evs, head_sha=_sha(6), needs_owner_label="needs-owner", owner_decision_label="owner-decision", labels={"needs-owner", "owner-decision"}, trusted_authors=("github-actions[bot]",)), len(fp_io.comments.get(42, ())), "bc=1 " in fp_io.comments[42][0].body, fp_lbls), ([{"event": "base_ref_force_pushed", "created_at": "2026-04-01T16:10:00Z"}], [f"repos/{REPO}/issues/42/timeline?per_page=100"], (True, False), 1, True, ["owner-decision", "needs-owner"]))

    def test_v230_conditional_ci_discovery_and_evaluation_1284(self) -> None:
        base_cfg = config.load_config(STARTER_CFG)
        with tempfile.TemporaryDirectory() as tmp:
            root, wf = Path(tmp), Path(tmp) / ".github/workflows"
            wf.mkdir(parents=True)
            for fn, txt in (
                ("ci.yml", "name: Fast CI\non:\n  pull_request:\njobs: {}\n"),
                ("backend.yml", "name: Backend CI\non:\n  pull_request:\n    branches: [main]\n    paths: ['backend/**']\njobs: {}\n"),
                ("docs-ign.yml", "name: App CI\non:\n  pull_request:\n    paths-ignore: ['docs/**']\njobs: {}\n"),
                ("rel.yml", "name: Release CI\non:\n  pull_request:\n    branches: ['release/*']\njobs: {}\n"),
            ):
                (wf / fn).write_text(txt, encoding="utf-8")
            uncond = init._discover_pr_ci_workflows(root, unconditional_only=True, return_paths=True)
            cond, complete = init._discover_conditional_pr_ci_workflows(root, default_branches=("main",))
            self.assertEqual((uncond, cond, complete), ((".github/workflows/ci.yml",), ({"branches": ["main"], "path": ".github/workflows/backend.yml", "paths": ["backend/**"]}, {"path": ".github/workflows/docs-ign.yml", "paths_ignore": ["docs/**"]}, {"branches": ["release/*"], "path": ".github/workflows/rel.yml"}), True))

        head = _sha(6)
        cond_be = [{"path": ".github/workflows/backend.yml", "branches": ["main"], "paths": ["backend/**"]}]
        cond_pair = [{"path": ".github/workflows/docs.yml", "paths": ["docs/**"]}, {"path": ".github/workflows/app.yml", "paths": ["src/**"]}]
        cond_rel = [{"path": ".github/workflows/rel.yml", "branches": ["release/*"]}]
        def _mk_runner(runs: list[dict], checks: list[dict], *, pr_files: list[dict] | None = None, files_rc: int = 0, base_ref: str = "main"):
            def _run(cmd: Sequence[str], _s: str | None, _t: float) -> subprocess.CompletedProcess[str]:
                ep = cmd[-1]
                if "/pulls/42/files" in ep:
                    return subprocess.CompletedProcess(cmd, files_rc, json.dumps([pr_files]) if files_rc == 0 and pr_files is not None else "", "err" if files_rc else "")
                if "/compare/" in ep:
                    return subprocess.CompletedProcess(cmd, files_rc, json.dumps({"merge_base_commit": {"sha": _sha(1)}, "files": pr_files}) if files_rc == 0 and pr_files is not None else "", "")
                body = {"total_count": len(runs), "workflow_runs": runs} if "/actions/runs" in ep else ({"total_count": len(checks), "check_runs": checks} if "/check-runs" in ep else ({"total_count": 0, "statuses": []} if "/status" in ep else ({"head": {"sha": head}, "base": {"sha": _sha(1), "ref": base_ref}} if "/pulls/42" in ep else {})))
                return subprocess.CompletedProcess(cmd, 0, json.dumps(body), "")
            return _run

        fast_run = {"id": 1, "workflow_id": 1, "check_suite_id": 100, "name": "Fast CI", "event": "pull_request", "path": ".github/workflows/ci.yml", "pull_requests": [{"number": 42, "base": {"ref": "main"}}], "status": "completed", "conclusion": "success"}
        fast_chk = {"id": 1, "name": "fast", "status": "completed", "conclusion": "success", "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 100}}
        be_ok_run, be_ok_chk = {**fast_run, "id": 2, "workflow_id": 2, "check_suite_id": 200, "name": "Backend CI", "path": ".github/workflows/backend.yml"}, {**fast_chk, "id": 2, "name": "be", "check_suite": {"id": 200}}
        be_pend_run, be_pend_chk = {**be_ok_run, "status": "in_progress", "conclusion": None}, {**be_ok_chk, "status": "in_progress", "conclusion": None}
        docs_ok_run, docs_ok_chk = {**fast_run, "id": 3, "workflow_id": 3, "check_suite_id": 300, "name": "Docs CI", "path": ".github/workflows/docs.yml"}, {**fast_chk, "id": 3, "name": "docs", "check_suite": {"id": 300}}
        app_ok_run, app_ok_chk = {**fast_run, "id": 4, "workflow_id": 4, "check_suite_id": 400, "name": "App CI", "path": ".github/workflows/app.yml"}, {**fast_chk, "id": 4, "name": "app", "check_suite": {"id": 400}}
        rel_fast_run = {**fast_run, "pull_requests": [{"number": 42, "base": {"ref": "release/v1"}}]}
        rel_ok_run, rel_ok_chk = {**rel_fast_run, "id": 5, "workflow_id": 5, "check_suite_id": 500, "name": "Release CI", "path": ".github/workflows/rel.yml"}, {**fast_chk, "id": 5, "name": "rel", "check_suite": {"id": 500}}
        ci_st = p2_gate_bridge._gh_check_ci_state
        with mock.patch.dict(os.environ, {"GITHUB_WORKFLOW_REF": "", "GITHUB_WORKFLOW_SHA": ""}, clear=False):
            # Applicable slow conditional workflow blocks premature pass when only fast check succeeded; pending while running; passes when both succeed; non-applicable does not block.
            self.assertEqual((
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_be, expected_base_ref="main", pr_changed_files=("backend/api.py",), runner=_mk_runner([fast_run], [fast_chk])),
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_be, expected_base_ref="main", pr_changed_files=("backend/api.py",), runner=_mk_runner([fast_run, be_pend_run], [fast_chk, be_pend_chk])),
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_be, expected_base_ref="main", pr_changed_files=("backend/api.py",), runner=_mk_runner([fast_run, be_ok_run], [fast_chk, be_ok_chk])),
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_be, expected_base_ref="main", pr_changed_files=("frontend/app.tsx",), runner=_mk_runner([fast_run], [fast_chk])),
                # Conditional-only repo (ci_workflows=None): fast docs.yml cannot pass while applicable app.yml hasn't succeeded.
                ci_st(REPO, head, pr_number=42, ci_workflows=None, conditional_ci_workflows=cond_pair, expected_base_ref="main", pr_changed_files=("docs/a.md", "src/a.py"), runner=_mk_runner([docs_ok_run], [docs_ok_chk])),
                ci_st(REPO, head, pr_number=42, ci_workflows=None, conditional_ci_workflows=cond_pair, expected_base_ref="main", pr_changed_files=("docs/a.md", "src/a.py"), runner=_mk_runner([docs_ok_run, app_ok_run], [docs_ok_chk, app_ok_chk])),
                # Truncated (>=3000) or unavailable PR file list fails closed.
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_be, expected_base_ref="main", runner=_mk_runner([fast_run], [fast_chk], pr_files=[{"filename": f"f{i}.py"} for i in range(3000)])),
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_be, expected_base_ref="main", runner=_mk_runner([fast_run], [fast_chk], files_rc=1)),
                # Branch-filtered conditional workflow requires matching base_ref and fails closed when base_ref is missing.
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_rel, expected_base_ref="release/v1", runner=_mk_runner([rel_fast_run], [fast_chk], base_ref="release/v1")),
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_rel, expected_base_ref="release/v1", runner=_mk_runner([rel_fast_run, rel_ok_run], [fast_chk, rel_ok_chk], base_ref="release/v1")),
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_rel, expected_base_ref="main", runner=_mk_runner([fast_run], [fast_chk])),
                ci_st(REPO, head, pr_number=42, ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_rel, expected_base_ref=None, runner=_mk_runner([fast_run], [fast_chk])),
            ), ("failed", "pending", "passed", "passed", "failed", "passed", "failed", "failed", "failed", "passed", "passed", "failed"))

        # End-to-end evaluate_and_graduate_from_gate: blocks on missing conditional workflow (current OR historical SHA), ci_discovery_incomplete, reusable CALLER_CONFIG_PATH discovery, or unavailable file list; graduates when non-applicable or all succeed.
        comments6, diffs6 = _rounds_fixture(6)
        cfg6 = {**base_cfg, "audit": {**base_cfg["audit"], "p2_round_limit": 6}}
        trust = lambda _ln, a, _b, _cid, _s: a in {"codex-audit-bot", "claude-audit-bot"}  # noqa: E731
        cond_cfg = p2_gate_bridge.p2_cap_json_from_config(cfg6, owner_decision_label="owner-decision", ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_be)
        inc_cfg = p2_gate_bridge.p2_cap_json_from_config(cfg6, owner_decision_label="owner-decision", ci_workflows=(".github/workflows/ci.yml",), ci_discovery_incomplete=True)
        ev_kw: dict[str, object] = dict(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments6, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cond_cfg, compare_heads=lambda _r, p, c: diffs6.get((p, c)), post_pr_comment=lambda *_a: 1, pr_base_ref="main", pr_base_sha=_sha(1))
        with mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_mk_runner([fast_run], [fast_chk], pr_files=[{"filename": "frontend/app.tsx"}])):
            dec_blk = p2_gate_bridge.evaluate_and_graduate_from_gate(**ev_kw, io=_FakeIO(open_issue=None, next_issue=960), pr_changed_files=("backend/api.py",))  # type: ignore[arg-type]
            dec_trunc = p2_gate_bridge.evaluate_and_graduate_from_gate(**ev_kw, io=_FakeIO(open_issue=None, next_issue=961), fetch_pr_files=lambda _r, _p: None)  # type: ignore[arg-type]
            dec_skip = p2_gate_bridge.evaluate_and_graduate_from_gate(**ev_kw, io=_FakeIO(open_issue=None, next_issue=962), pr_changed_files=("frontend/app.tsx",))  # type: ignore[arg-type]
            dec_inc = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**ev_kw, "p2_cap_json": inc_cfg}, io=_FakeIO(open_issue=None, next_issue=964), pr_changed_files=("frontend/app.tsx",))  # type: ignore[arg-type]
        def _hist_missing_runner(cmd: Sequence[str], s: str | None, t: float) -> subprocess.CompletedProcess[str]:
            ep = cmd[-1]
            if "/actions/runs" in ep and f"head_sha={_sha(5)}" in ep:
                return _mk_runner([fast_run], [fast_chk])(cmd, s, t)
            return _mk_runner([fast_run, be_ok_run], [fast_chk, be_ok_chk], pr_files=[{"filename": "backend/api.py"}])(cmd, s, t)
        with mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_hist_missing_runner):
            dec_hist_blk = p2_gate_bridge.evaluate_and_graduate_from_gate(**ev_kw, io=_FakeIO(open_issue=None, next_issue=965))  # type: ignore[arg-type]
        with mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_mk_runner([fast_run, be_ok_run], [fast_chk, be_ok_chk], pr_files=[{"filename": "backend/api.py"}])):
            dec_both = p2_gate_bridge.evaluate_and_graduate_from_gate(**ev_kw, io=_FakeIO(open_issue=None, next_issue=963), pr_changed_files=("backend/api.py",))  # type: ignore[arg-type]
        with tempfile.TemporaryDirectory() as rtmp:
            rroot = Path(rtmp)
            (rroot / ".github/workflows").mkdir(parents=True)
            (rroot / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
            (rroot / ".github/workflows/ci.yml").write_text("name: Fast CI\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            (rroot / ".github/workflows/backend.yml").write_text("name: Backend CI\non:\n  pull_request:\n    paths: ['backend/**']\njobs: {}\n", encoding="utf-8")
            (rroot / ".github/workflows/main-only.yml").write_text("name: Main Only\non:\n  pull_request:\n    branches: [main]\njobs: {}\n", encoding="utf-8")
            reusable_cfg = p2_gate_bridge.p2_cap_json_from_config(base_cfg, owner_decision_label="owner-decision", ci_workflows=(".github/workflows/ci.yml",))
            with mock.patch.dict(os.environ, {"CALLER_CONFIG_PATH": str(rroot / "code-mower.yml"), "CALLER_DEFAULT_BRANCH": "main"}, clear=False), mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_mk_runner([fast_run], [fast_chk], pr_files=[{"filename": "frontend/app.tsx"}])):
                dec_reusable_blk = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**ev_kw, "p2_cap_json": reusable_cfg}, io=_FakeIO(open_issue=None, next_issue=966), pr_changed_files=("backend/api.py",))  # type: ignore[arg-type]
                dec_reusable_br_blk = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**ev_kw, "p2_cap_json": reusable_cfg, "pr_base_ref": None, "pr_base_sha": None}, fetch_pr_refs=lambda _r, _p: (head, _sha(1), "main"), io=_FakeIO(open_issue=None, next_issue=967), pr_changed_files=("frontend/app.tsx",))  # type: ignore[arg-type]
        self.assertEqual((dec_blk, dec_trunc, dec_inc, dec_hist_blk, dec_reusable_blk, dec_reusable_br_blk, dec_skip.action if dec_skip else None, dec_both.action if dec_both else None), (None, None, None, None, None, None, "graduated", "graduated"))
        # Single-lane convergence through github_actions p2_gate_bridge at 3 rounds (< p2_round_limit=6); owner mode stays None.
        comments3, diffs3 = _rounds_fixture(3)
        cfg6_json = json.dumps({"p2_round_limit": 6, "p2_limit_require_owner": False, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision"})
        cfg6_owner = json.dumps({"p2_round_limit": 6, "p2_limit_require_owner": True, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision"})
        dec_sl3 = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=_sha(3), lanes=LANES, required_lanes=LANES, comments=comments3, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg6_json, io=_FakeIO(open_issue=None, next_issue=970), compare_heads=lambda _r, p, c: diffs3.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda *_a: 1, pr_changed_files=("src/app.py",))
        dec_sl3_owner = p2_gate_bridge.evaluate_and_graduate_from_gate(repo=REPO, pr_number=42, head_sha=_sha(3), lanes=LANES, required_lanes=LANES, comments=comments3, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cfg6_owner, io=_FakeIO(open_issue=None, next_issue=971), compare_heads=lambda _r, p, c: diffs3.get((p, c)), check_ci_passed=lambda _r, _s: True, post_pr_comment=lambda *_a: 1, pr_changed_files=("src/app.py",))
        assert dec_sl3 is not None
        self.assertEqual((dec_sl3.gate_state, dec_sl3.action, dec_sl3.counted_rounds, dec_sl3.limit, dec_sl3_owner), ("success", "graduated", 3, 3, None))

if __name__ == "__main__":
    unittest.main()
