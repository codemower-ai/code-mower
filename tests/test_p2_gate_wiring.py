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

import yaml

from code_mower import agent_rules, audit_publication, config, init, p2_cap, p2_gate_bridge, p2_graduation, policy_profiles, upgrade

ROOT, REPO = Path(__file__).resolve().parents[1], "codemower-ai/code-mower"
STARTER_CFG, GATE_TMPL, GATE_WF, REUSABLE_WF = (ROOT / p for p in ("src/code_mower/templates/code-mower.example.yml", "src/code_mower/templates/workflows/code-mower-gate.yml.j2", ".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower-gate-reusable.yml"))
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

    def test_init_renders_p2_cap_json_ci_triggers_and_parser_fails_closed(self) -> None:
        base = config.load_config(STARTER_CFG)
        for patch, exp, exp_wfs, exp_checks in (
            ({}, {"ci_workflows": [".github/workflows/ci.yml"], "owner_decision_label": "owner-decision", "p2_followup_issue": "auto", "p2_limit_require_owner": False, "p2_round_limit": 6}, ["Code Mower Local CLI Audits", "Code Mower CI"], "read"),
            ({"p2_round_limit": None, "p2_limit_require_owner": True, "p2_followup_issue": 42}, {"owner_decision_label": "owner-decision", "p2_followup_issue": 42, "p2_limit_require_owner": True, "p2_round_limit": None}, ["Code Mower Local CLI Audits"], None),
            # codex:f18f283c649131b64345: critical-path escalation can still make P2 blocking under [P0, P1] or solo, so P2 cap remains available unless p2_round_limit is null.
            ({"blocker_severities": ["P0", "P1"]}, {"ci_workflows": [".github/workflows/ci.yml"], "owner_decision_label": "owner-decision", "p2_followup_issue": "auto", "p2_limit_require_owner": False, "p2_round_limit": 6}, ["Code Mower Local CLI Audits", "Code Mower CI"], "read"),
            ({"policy_profile": "solo"}, {"ci_workflows": [".github/workflows/ci.yml"], "owner_decision_label": "owner-decision", "p2_followup_issue": "auto", "p2_limit_require_owner": False, "p2_round_limit": 6}, ["Code Mower Local CLI Audits", "Code Mower CI"], "read"),
        ):
            plan = init.render_init_plan({**base, "audit": {**base["audit"], **patch}}, "recommended", repo_root=ROOT)
            entry = next(e for e in plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            parsed_wf = yaml.safe_load(init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), entry))
            self.assertEqual((json.loads(parsed_wf["env"]["CODE_MOWER_P2_CAP_JSON"]), (parsed_wf.get("on") or parsed_wf.get(True))["workflow_run"]["workflows"], parsed_wf["permissions"].get("checks")), (exp, exp_wfs, exp_checks))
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
            plan_dis = init.render_init_plan(p01_cfg, "recommended", repo_root=ROOT)
            wf_dis = yaml.safe_load(init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), next(e for e in plan_dis.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")))
            self.assertEqual((json.loads(wf_dis["env"]["CODE_MOWER_P2_CAP_JSON"]), (wf_dis.get("on") or wf_dis.get(True))["workflow_run"]["workflows"], wf_dis["permissions"].get("checks")), ({"owner_decision_label": "owner-decision", "p2_followup_issue": "auto", "p2_limit_require_owner": False, "p2_round_limit": None}, ["Code Mower Local CLI Audits"], None))
        # Thin/standalone discovery subscribes to all PR CI display names while requiring only distinct unconditional repo-relative paths in ci_workflows; checks token auto-enables only on >= v1.11.0 (not raw SHAs), preserves explicit SHA opt-in, auto-disables when blocker_severities omits P2, and merges on upgrade with existing secrets.
        with tempfile.TemporaryDirectory() as thin_tmp:
            troot = Path(thin_tmp)
            (troot / ".github/workflows").mkdir(parents=True)
            (troot / ".github/workflows/ci.yml").write_text("name: Repo CI\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/ci2.yml").write_text("name: Repo CI\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/unnamed.yml").write_text("on:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/docs.yml").write_text("name: Docs CI\non:\n  pull_request:\n    paths: ['docs/**']\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/rel.yml").write_text("name: Rel CI\non:\n  pull_request:\n    branches: [release/*]\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/lbl.yml").write_text("name: Label CI\non:\n  pull_request:\n    types: [labeled]\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/builder-provenance.yml").write_text("name: Builder Provenance\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/trailer-comment-labeler.yml").write_text("name: Trailer Labeler\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/private-standalone-shadow.yml").write_text("name: Private Shadow\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/code-mower-standalone-shadow.yml").write_text("name: Standalone Shadow\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            (troot / ".github/workflows/devin-audit-bridge.yml").write_text("name: Devin Bridge\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            std_plan = init.render_init_plan(base, "recommended", repo_root=troot)
            for aux_wf in ("builder-provenance.yml", "trailer-comment-labeler.yml", "code-mower-standalone-shadow.yml", "private-standalone-shadow.yml", "devin-audit-bridge.yml", "builder-lineage-producer.yml", "hosted-bridge.yml", "saas-reviewer-labeler.yml"):
                self.assertTrue(p2_gate_bridge._is_non_ci_code_mower_workflow({"path": f".github/workflows/{aux_wf}", "name": "Aux"}, (".github/workflows/ci.yml",)), aux_wf)
            for user_wf in ("dependency-audit-bridge.yml", "security-reviewer-labeler.yml", "release-validation.yml"):
                self.assertFalse(p2_gate_bridge._is_non_ci_code_mower_workflow({"path": f".github/workflows/{user_wf}", "name": "User CI"}, (".github/workflows/ci.yml",)), user_wf)
            std_entry = next(e for e in std_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            std_wf = yaml.safe_load(init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), std_entry))
            self.assertEqual(((std_wf.get("on") or std_wf.get(True))["workflow_run"]["workflows"], json.loads(std_wf["env"]["CODE_MOWER_P2_CAP_JSON"])["ci_workflows"]), (["Code Mower Local CLI Audits", "Repo CI", "Docs CI", "Label CI", "Rel CI", ".github/workflows/unnamed.yml"], [".github/workflows/ci.yml", ".github/workflows/ci2.yml", ".github/workflows/unnamed.yml"]))
            self.assertRaises(init.ConfigError, init.render_init_plan, base, "thin", repo_root=troot, reusable_gate_ref="v1.11.0")
            self.assertEqual(next(e for e in init.render_init_plan(base, "thin", repo_root=troot, reusable_gate_ref="v2.3.0").data["generated_files"] if e["path"] == ".github/workflows/code-mower.yml")["workflow_run_workflows_yaml"], '"Code Mower Local CLI Audits", "Repo CI", "Docs CI", "Label CI", "Rel CI", ".github/workflows/unnamed.yml"')
            for cwf in ("docs.yml", "rel.yml"):
                (troot / ".github/workflows" / cwf).unlink()
            thin_v110, thin_v111, thin_sha, thin_off, thin_p01, thin_team_nop2 = (init.render_init_plan(base, "thin", repo_root=troot, reusable_gate_ref="v1.10.0"), init.render_init_plan(base, "thin", repo_root=troot, reusable_gate_ref="v1.11.0"), init.render_init_plan(base, "thin", repo_root=troot, reusable_gate_ref=_sha(9)), init.render_init_plan({**base, "audit": {**base["audit"], "p2_round_limit": None}}, "thin", repo_root=troot, reusable_gate_ref="v1.11.0"), init.render_init_plan({**base, "audit": {**base["audit"], "blocker_severities": ["P0", "P1"]}}, "thin", repo_root=troot, reusable_gate_ref="v1.11.0"), init.render_init_plan({**base, "audit": {**base["audit"], "policy_profile": "team", "blocker_severities": ["P0", "P1"]}}, "thin", repo_root=troot, reusable_gate_ref="v1.11.0"))
            e110, e111, esha, eoff, ep01, eteam = (next(e for e in p.data["generated_files"] if e["path"] == ".github/workflows/code-mower.yml") for p in (thin_v110, thin_v111, thin_sha, thin_off, thin_p01, thin_team_nop2))
            self.assertEqual((e110["workflow_run_workflows_yaml"], eoff["workflow_run_workflows_yaml"], ep01["workflow_run_workflows_yaml"], eteam["workflow_run_workflows_yaml"]), ('"Code Mower Local CLI Audits", "Repo CI", "Label CI", ".github/workflows/unnamed.yml"', '"Code Mower Local CLI Audits"', '"Code Mower Local CLI Audits", "Repo CI", "Label CI", ".github/workflows/unnamed.yml"', '"Code Mower Local CLI Audits", "Repo CI", "Label CI", ".github/workflows/unnamed.yml"'))
            self.assertTrue("CODE_MOWER_GATE_CHECKS_TOKEN" not in e110["rendered_secrets_block"] and "CODE_MOWER_GATE_CHECKS_TOKEN" in e111["rendered_secrets_block"] and "CODE_MOWER_GATE_CHECKS_TOKEN" not in esha["rendered_secrets_block"] and "CODE_MOWER_GATE_CHECKS_TOKEN" not in eoff["rendered_secrets_block"] and "CODE_MOWER_GATE_CHECKS_TOKEN" in ep01["rendered_secrets_block"] and "CODE_MOWER_GATE_CHECKS_TOKEN" in eteam["rendered_secrets_block"])
            self.assertEqual((json.loads(p2_gate_bridge.p2_cap_json_from_config({**base, "audit": {**base["audit"], "policy_profile": "team", "blocker_severities": ["P0", "P1"]}}))["p2_round_limit"], json.loads(p2_gate_bridge.p2_cap_json_from_config({**base, "audit": {**base["audit"], "policy_profile": "solo"}}))["p2_round_limit"]), (6, 6))
            sha_opt_wf = agent_rules.render_thin_gate_caller_workflow(reusable_ref=_sha(9), secrets_map={"CODE_MOWER_GATE_CHECKS_TOKEN": "${{ secrets.CUSTOM_CHECKS }}"})
            upg_wf = agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.11.0", secrets_map={"CODE_MOWER_GATE_AUTOMERGE_TOKEN": "${{ secrets.CUSTOM_AM }}"}, include_checks_token=True)
            bad_v110_wf = agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.11.0", include_checks_token=True).replace("v1.11.0", "v1.10.0")
            self.assertTrue("CODE_MOWER_GATE_CHECKS_TOKEN: ${{ secrets.CUSTOM_CHECKS }}" in sha_opt_wf and not agent_rules.detect_thin_gate_caller(sha_opt_wf)["invalid_secrets"] and "CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CUSTOM_AM }}" in upg_wf and "CODE_MOWER_GATE_CHECKS_TOKEN: ${{ secrets.CODE_MOWER_GATE_CHECKS_TOKEN }}" in upg_wf and agent_rules.detect_thin_gate_caller(bad_v110_wf)["invalid_secrets"])  # type: ignore[index]
        # Unicode/emoji custom owner-decision labels round-trip cleanly; unsafe/whitespace-padded labels and invalid ci_workflows fail closed.
        emoji_json = p2_gate_bridge.p2_cap_json_from_config(base, owner_decision_label="🚦 owner decision")
        self.assertEqual(p2_gate_bridge.parse_p2_cap_json(emoji_json)[1], "🚦 owner decision")  # type: ignore[index]
        for bad in (None, "", "{bad", "[]", "{}", '{"p2_round_limit":0}', '{"p2_round_limit":true}', '{"p2_round_limit":6,"p2_limit_require_owner":"yes"}', '{"p2_round_limit":6,"owner_decision_label":"bad\\nlbl"}', '{"p2_round_limit":6,"owner_decision_label":" leading"}', '{"p2_round_limit":6,"owner_decision_label":"bad$lbl"}', '{"p2_round_limit":6,"ci_workflows":"CI"}', '{"p2_round_limit":6,"ci_workflows":[""]}'):
            self.assertIsNone(p2_gate_bridge.parse_p2_cap_json(bad))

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
        # Standalone and reusable gates both grant checks: read and CODE_MOWER_GATE_APP_SLUG, and check in-flight status across required|blocked grad_lanes; reusable gate also supports opt-in read-only checks token.
        for wf in (GATE_TMPL, GATE_WF):
            txt = wf.read_text(encoding="utf-8")
            self.assertTrue("evaluate_and_graduate_from_gate" in txt and "checks: read" in txt and "in_flight_lanes(grad_lanes)" in txt and "CODE_MOWER_GATE_APP_SLUG:" in txt and "edited, synchronize" in txt and "bot_checkin_hold" in txt and "needs_owner_label=owner_label" in txt)
        reusable_txt = REUSABLE_WF.read_text(encoding="utf-8")
        reusable_parsed = yaml.safe_load(reusable_txt)
        reusable_steps = reusable_parsed["jobs"]["gate"]["steps"]
        ci_checks_step = next(s for s in reusable_steps if s.get("id") == "ci-checks-token")
        self.assertTrue("grad_in_flight" in reusable_txt and reusable_parsed["permissions"].get("checks") == "read" and "CODE_MOWER_GATE_CHECKS_TOKEN" in (reusable_parsed.get("on") or reusable_parsed.get(True))["workflow_call"]["secrets"] and ci_checks_step.get("continue-on-error") is True and ci_checks_step["with"]["permission-checks"] == "read" and reusable_steps[-1]["env"]["CODE_MOWER_CHECKS_READ_TOKEN"] == "${{ steps.ci-checks-token.outputs.token || secrets.CODE_MOWER_GATE_CHECKS_TOKEN || '' }}" and reusable_steps[-1]["env"]["CODE_MOWER_GATE_APP_SLUG"] == "${{ steps.app-token.outputs.app-slug || '' }}")
        self.assertIn("Code Mower CI", GATE_WF.read_text(encoding="utf-8"))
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
        comments2, _ = _rounds_fixture(2)
        with tempfile.TemporaryDirectory() as tmp:
            td, bin_dir = Path(tmp), Path(tmp) / "bin"
            bin_dir.mkdir()
            plan = init.render_init_plan(config.load_config(STARTER_CFG), "recommended")
            init.apply_init_plan(plan, td)
            for helper in ("tools/audit_labeler_lib.py", "tools/audit_publication.py", "tools/builder_lineage.py", "tools/context_review.py", "tools/file_locks.py"):
                self.assertTrue((td / helper).is_file(), helper)
            for retired in ("tools/decisions.py", "tools/p2_cap.py", "tools/p2_graduation.py", "tools/p2_gate_bridge.py"):
                self.assertFalse((td / retired).exists(), retired)
            run_text = next(s for s in yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))["jobs"]["gate"]["steps"] if s.get("name") == "Publish Code Mower gate status")["run"]
            py_script = run_text.split('python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n', 1)[1].split("\nPY\n", 1)[0]
            for fn, obj in (("labels.json", [[{"name": "claude-audit-done"}, {"name": "codex-audit-blocked"}]]), ("comments.json", [comments2]), ("events.json", []), ("runs.json", []), ("pr.json", {"number": 1252, "head": {"ref": "feat/p2", "sha": h2}, "base": {"repo": {"full_name": REPO}}, "user": {"login": "dev"}, "labels": [{"name": "claude-audit-done"}, {"name": "codex-audit-blocked"}], "commits": 2})):
                (td / fn).write_text(json.dumps(obj), encoding="utf-8")
            gh_bin = bin_dir / "gh"
            gh_bin.write_text(f"#!{sys.executable}\nimport json, sys\na = sys.argv[1:]\n"
                              "if a[:2] == ['issue', 'list']: print('[{\"number\":77}]')\n"
                              f"elif a[0] == 'api' and '/compare/' in a[-1]: print(json.dumps({{'status':'ahead','merge_base_commit':{{'sha':'{h1}'}},'files':[{{'filename':'src/f1.py','status':'modified'}}]}}))\n"
                              "elif a[0] == 'api' and '/actions/runs' in a[-1]: print(json.dumps({'total_count':1,'workflow_runs':[{'id':1,'workflow_id':1,'check_suite_id':100,'name':'Code Mower CI','event':'pull_request','path':'.github/workflows/ci.yml','pull_requests':[{'number':1252,'base':{'ref':'main'}}],'status':'completed','conclusion':'success'}]}))\n"
                              "elif a[0] == 'api' and '/status' in a[-1]: print(json.dumps({'total_count':0,'statuses':[]}))\n"
                              "elif a[0] == 'api' and '/check-runs' in a[-1]: print(json.dumps({'total_count':1,'check_runs':[{'id':1,'name':'ci','status':'completed','conclusion':'success','app':{'id':15368,'slug':'github-actions'},'check_suite':{'id':100}}]}))\n"
                              f"elif a[0] == 'api' and a[-1].endswith('/pulls/1252'): print(json.dumps({{'head':{{'sha':'{h2}'}},'base':{{'sha':'{h1}','ref':'main'}}}}))\n"
                              "elif a[0] == 'api' and '/pulls/1252/files' in a[-1]: print(json.dumps([[{'filename':'src/f1.py'}]]))\n"
                              "elif a[0] == 'api' and 'POST' in a: print(json.dumps({'id':555}))\n"
                              "else: print('[]')\n", encoding="utf-8")
            gh_bin.chmod(0o755)
            clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            base_env = {**clean_env, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "GITHUB_REPOSITORY": REPO, "PR_NUMBER": "1252", "HEAD_SHA": h2, "CODE_MOWER_GATE_LANES_JSON": json.dumps(LANES), "CODE_MOWER_AUTHOR_EXCLUSION_JSON": '{"enabled":false}', "CODE_MOWER_P2_CAP_JSON": json.dumps({"ci_workflows": [".github/workflows/ci.yml"], "p2_round_limit": 2, "p2_limit_require_owner": False, "p2_followup_issue": "auto", "owner_decision_label": "owner-decision"}), "AUDIT_RUNS_FETCH_FAILED": "false", "XDG_RUNTIME_DIR": str(td)}
            args = [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, ''); {py_script}", *(str(td / fn) for fn in ("labels.json", "comments.json", "events.json", "pr.json", "runs.json"))]
            ok = subprocess.run(args, cwd=td, env=base_env, text=True, capture_output=True, check=False)
            fail_runs = subprocess.run(args, cwd=td, env={**base_env, "AUDIT_RUNS_FETCH_FAILED": "true"}, text=True, capture_output=True, check=False)
            fail_disabled = subprocess.run(args, cwd=td, env={**base_env, "CODE_MOWER_P2_CAP_JSON": ""}, text=True, capture_output=True, check=False)
            self.assertEqual((ok.returncode, fail_runs.returncode, fail_disabled.returncode), (0, 0, 0), msg=ok.stderr + fail_runs.stderr + fail_disabled.stderr)
            self.assertTrue("gate_state=success" in ok.stdout and "P0/P1 clean; P2 cap 2/2 reached (logged to #77)" in ok.stdout and "gate_state=failure" in fail_runs.stdout and "gate_state=failure" in fail_disabled.stdout)
            # Verify the REAL generated standalone tools/ bundle imports cleanly under python -I without vendored tools/decisions.py or tools/p2_*.py, resolving decisions/p2_gate_bridge from installed code_mower.
            real_imp = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, ''); from code_mower import decisions, p2_gate_bridge; from tools import audit_labeler_lib, trailer_comment_labeler; recs = decisions.collect_decision_records_from_comments([{'user':{'login':'owner'},'body':'<!-- CODE_MOWER_DECISION: id=D1 scope=finding finding_id=codex:00000001 by=owner -->'}], authorities=('owner',)); assert len(recs) == 1 and recs[0].id == 'D1' and p2_gate_bridge.cm_decisions is decisions and audit_labeler_lib.code_mower_decisions is decisions and trailer_comment_labeler.code_mower_decisions is decisions"], cwd=td, env=clean_env, text=True, capture_output=True, check=False)
            self.assertEqual(real_imp.returncode, 0, msg=real_imp.stderr)
            # Unmodified v1.10.0 and v1.11.0 standalone gates upgrade cleanly without --replace-workflows, and tools/lanes/lineage-producer.sh preserves 0o755.
            (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
            (td / ".github/workflows/ci.yml").write_text("name: Repo CI\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            priors = dict(upgrade._reconstruct_prior_workflow_templates("code-mower-gate.yml.j2", GATE_TMPL.read_text(encoding="utf-8"), upgrade._load_workflow_baselines(ROOT, ROOT / "src/code_mower")))
            gate_entry = next(e for e in init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            for prior_ver in ("v1.10.0", "v1.11.0"):
                (td / ".github/workflows/code-mower-gate.yml").write_text(init._render_workflow_template(priors[prior_ver], gate_entry), encoding="utf-8")
                rep, rc = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
                upgraded_gate = (td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8")
                self.assertTrue(rc == 0 and not any(m.get("path") == ".github/workflows/code-mower-gate.yml" for m in rep.get("manual_review", ())) and '"Repo CI"' in upgraded_gate and ".github/workflows/ci.yml" in upgraded_gate and "CODE_MOWER_GATE_APP_SLUG" in upgraded_gate, msg=f"failed upgrade from {prior_ver}: {rep}")
            self.assertEqual((td / "tools/lanes/lineage-producer.sh").stat().st_mode & 0o777, 0o755)
            # Upgrading a v1.11.0 gate (with default checks: read) after disabling P2 (via p2_round_limit: null or blocker_severities when no path policy escalates P2) drops obsolete checks: read cleanly, while preserving a genuine custom permission edit.
            v1110_default_gate = init._render_workflow_template(priors["v1.11.0"], gate_entry)
            with mock.patch.object(policy_profiles, "DEFAULT_CRITICAL_REGULATED_PATH_PROFILES", {}):
                (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace('  # blocker_severities: ["P0", "P1", "P2"]', '  blocker_severities: ["P0", "P1"]'), encoding="utf-8")
                (td / ".github/workflows/code-mower-gate.yml").write_text(v1110_default_gate, encoding="utf-8")
                rep_drop, rc_drop = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
                dropped_perms = yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))["permissions"]
                self.assertTrue(rc_drop == 0 and "checks" not in dropped_perms and not rep_drop.get("preserved_overrides"), msg=f"expected obsolete checks: read dropped cleanly: {rep_drop}")
                (td / ".github/workflows/code-mower-gate.yml").write_text(v1110_default_gate.replace("  statuses: write\n", "  packages: read\n  statuses: write\n", 1), encoding="utf-8")
                rep_cust, rc_cust = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
                cust_perms = yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))["permissions"]
                self.assertTrue(rc_cust == 0 and cust_perms.get("packages") == "read" and cust_perms.get("checks") == "read", msg=f"expected custom permissions preserved: {rep_cust}")
            # Re-enabling P2 cap on a P2-disabled standalone gate cleanly restores checks: read, CI triggers, and CODE_MOWER_P2_CAP_JSON, while preserving genuine custom permissions.
            disabled_gate = (td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8").replace("  packages: read\n", "").replace("  checks: read\n", "")
            (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
            (td / ".github/workflows/code-mower-gate.yml").write_text(disabled_gate, encoding="utf-8")
            rep_reen, rc_reen = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
            reen_wf = yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))
            self.assertTrue(rc_reen == 0 and reen_wf["permissions"].get("checks") == "read" and "Repo CI" in (reen_wf.get("on") or reen_wf.get(True))["workflow_run"]["workflows"] and json.loads(reen_wf["env"]["CODE_MOWER_P2_CAP_JSON"])["p2_round_limit"] == 6 and not rep_reen.get("preserved_overrides"), msg=f"re-enable failed: {rep_reen}")
            (td / ".github/workflows/code-mower-gate.yml").write_text(disabled_gate.replace("  statuses: write\n", "  packages: read\n  statuses: write\n", 1), encoding="utf-8")
            rep_reen_c, rc_reen_c = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
            reen_c_wf = yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))
            self.assertTrue(rc_reen_c == 0 and reen_c_wf["permissions"].get("packages") == "read" and reen_c_wf["permissions"].get("checks") == "read" and json.loads(reen_c_wf["env"]["CODE_MOWER_P2_CAP_JSON"])["p2_round_limit"] == 6, msg=f"re-enable custom perms failed: {rep_reen_c}")
            # An unmodified v1.11.0 gate that had discovered private-standalone-shadow.yml upgrades cleanly and drops it from CI discovery.
            (td / ".github/workflows/private-standalone-shadow.yml").write_text("name: Private Shadow\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            v1110_entry_shadow = next(e for e in init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            v1110_shadow_gate = init._render_workflow_template(priors["v1.11.0"], {**v1110_entry_shadow, "p2_cap_enabled": True, "p2_cap_json": v1110_entry_shadow["v1110_p2_cap_json"], "workflow_run_workflows_yaml": v1110_entry_shadow["v1110_workflow_run_workflows_yaml"]})
            self.assertIn("private-standalone-shadow.yml", v1110_shadow_gate)
            (td / ".github/workflows/code-mower-gate.yml").write_text(v1110_shadow_gate, encoding="utf-8")
            rep_sh, rc_sh = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
            sh_gate = (td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8")
            self.assertTrue(rc_sh == 0 and "private-standalone-shadow.yml" not in sh_gate and "Private Shadow" not in sh_gate and ".github/workflows/ci.yml" in sh_gate, msg=f"v1.11.0 shadow upgrade failed: {rep_sh}")
            # Disabling P2 via p2_round_limit: null (or blocker_severities when path escalations are absent) on a current gate in a repo with private-standalone-shadow.yml matches current-p2-enabled cleanly without manual review.
            for cfg_from, cfg_to, gate_src, clear_crit in (
                ('  # blocker_severities: ["P0", "P1", "P2"]', '  blocker_severities: ["P0", "P1"]', sh_gate, True),
                ("  # p2_round_limit: 6", "  p2_round_limit: null", sh_gate, False),
                ("  # p2_round_limit: 6", "  p2_round_limit: null", sh_gate.replace('\\"p2_round_limit\\":6', '\\"p2_round_limit\\":3'), False),
            ):
                (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
                (td / ".github/workflows/code-mower-gate.yml").write_text(gate_src, encoding="utf-8")
                (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace(cfg_from, cfg_to), encoding="utf-8")
                ctx_mgr = mock.patch.object(policy_profiles, "DEFAULT_CRITICAL_REGULATED_PATH_PROFILES", {}) if clear_crit else contextlib.nullcontext()
                with ctx_mgr:
                    rep_cur_dis, rc_cur_dis = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
                cur_dis_wf = yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))
                self.assertTrue(rc_cur_dis == 0 and not rep_cur_dis.get("manual_review") and "checks" not in cur_dis_wf["permissions"] and json.loads(cur_dis_wf["env"]["CODE_MOWER_P2_CAP_JSON"])["p2_round_limit"] is None, msg=f"current-p2-enabled disable ({cfg_to}) failed: {rep_cur_dis}")
            # Explicit checks: read added to an already P2-disabled standalone gate is preserved on upgrade.
            explicit_checks_gate = (td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8").replace("permissions:\n  actions: read\n", "permissions:\n  actions: read\n  checks: read\n", 1)
            (td / ".github/workflows/code-mower-gate.yml").write_text(explicit_checks_gate, encoding="utf-8")
            rep_exp_chk, rc_exp_chk = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
            exp_chk_perms = yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))["permissions"]
            self.assertTrue(rc_exp_chk == 0 and exp_chk_perms.get("checks") == "read", msg=f"expected explicit checks: read preserved on P2-disabled gate: {rep_exp_chk}")
            # Hand-edited p2_limit_require_owner: true in a standalone gate MUST raise UpgradeError for manual review (never silently overwritten to false), both when P2 stays enabled and when disabling P2.
            custom_owner_gate = sh_gate.replace('\\"p2_limit_require_owner\\":false', '\\"p2_limit_require_owner\\":true')
            for cfg_text in (STARTER_CFG.read_text(encoding="utf-8"), STARTER_CFG.read_text(encoding="utf-8").replace("  # p2_round_limit: 6", "  p2_round_limit: null")):
                (td / "code-mower.yml").write_text(cfg_text, encoding="utf-8")
                (td / ".github/workflows/code-mower-gate.yml").write_text(custom_owner_gate, encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError) as req_ctx:
                    upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
                self.assertTrue("CODE_MOWER_P2_CAP_JSON" in str(req_ctx.exception) and '\\"p2_limit_require_owner\\":true' in (td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"), msg=f"custom p2_limit_require_owner was silently overwritten: {req_ctx.exception}")
            # When disabling P2 via blocker_severities (without path escalation) while audit.p2_round_limit remains numeric (6), a hand-edited workflow limit (9) MUST be rejected rather than silently overwritten.
            with mock.patch.object(policy_profiles, "DEFAULT_CRITICAL_REGULATED_PATH_PROFILES", {}):
                (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace('  # blocker_severities: ["P0", "P1", "P2"]', '  blocker_severities: ["P0", "P1"]'), encoding="utf-8")
                (td / ".github/workflows/code-mower-gate.yml").write_text(sh_gate.replace('\\"p2_round_limit\\":6', '\\"p2_round_limit\\":9'), encoding="utf-8")
                with self.assertRaises(upgrade.UpgradeError) as lim_ctx:
                    upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
                self.assertTrue("CODE_MOWER_P2_CAP_JSON" in str(lim_ctx.exception) and '\\"p2_round_limit\\":9' in (td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))
            # Converting an unmodified v1.11.0 standalone gate (that included private-standalone-shadow.yml) to a thin reusable caller succeeds and drops Private Shadow, while genuinely custom CODE_MOWER_P2_CAP_JSON is still rejected; when P2 is disabled, both current and legacy unmodified enabled standalone gates convert cleanly.
            (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
            (td / ".github/workflows/code-mower-gate.yml").write_text(v1110_shadow_gate, encoding="utf-8")
            thin_plan = init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td, reusable_gate_ref="v1.11.1")
            thin_gate = next(e["rendered_text"] for e in thin_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertTrue('"Repo CI"' in thin_gate and "Private Shadow" not in thin_gate)
            with mock.patch.object(policy_profiles, "DEFAULT_CRITICAL_REGULATED_PATH_PROFILES", {}):
                (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace('  # blocker_severities: ["P0", "P1", "P2"]', '  blocker_severities: ["P0", "P1"]'), encoding="utf-8")
                for src_gate in (sh_gate, v1110_shadow_gate):
                    (td / ".github/workflows/code-mower-gate.yml").write_text(src_gate, encoding="utf-8")
                    dis_thin = next(e["rendered_text"] for e in init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td, reusable_gate_ref="v1.11.1").data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
                    self.assertTrue('"Repo CI"' not in dis_thin and "Private Shadow" not in dis_thin and "CODE_MOWER_GATE_CHECKS_TOKEN" not in dis_thin)
            (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
            (td / ".github/workflows/code-mower-gate.yml").write_text(v1110_shadow_gate.replace('\\"p2_round_limit\\":6', '\\"p2_round_limit\\":9'), encoding="utf-8")
            with self.assertRaises(init.ConfigError):
                init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td, reusable_gate_ref="v1.11.1")
            # codex:259fb3ea9f5fb259f031: Converting a legacy v1.11.1/v1.11.2 standalone gate (p2_round_limit: null under blocker_severities: [P0, P1] or solo) to a thin reusable caller succeeds cleanly, while hand-edited values are still rejected.
            legacy_p01_disabled_gate = sh_gate.replace(
                '\\"ci_workflows\\":[\\".github/workflows/ci.yml\\"],\\"owner_decision_label\\":\\"owner-decision\\",\\"p2_followup_issue\\":\\"auto\\",\\"p2_limit_require_owner\\":false,\\"p2_round_limit\\":6',
                '\\"owner_decision_label\\":\\"owner-decision\\",\\"p2_followup_issue\\":\\"auto\\",\\"p2_limit_require_owner\\":false,\\"p2_round_limit\\":null',
            )
            for cfg_patch in ('  blocker_severities: ["P0", "P1"]', "  policy_profile: solo"):
                (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace('  # blocker_severities: ["P0", "P1", "P2"]', cfg_patch), encoding="utf-8")
                (td / ".github/workflows/code-mower-gate.yml").write_text(legacy_p01_disabled_gate, encoding="utf-8")
                conv_plan = init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td, reusable_gate_ref="v1.11.1")
                self.assertTrue(any(e["path"] == ".github/workflows/code-mower-gate.yml" for e in conv_plan.data["generated_files"]))
            (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace('  # blocker_severities: ["P0", "P1", "P2"]', '  blocker_severities: ["P0", "P1"]'), encoding="utf-8")
            (td / ".github/workflows/code-mower-gate.yml").write_text(legacy_p01_disabled_gate.replace('\\"p2_limit_require_owner\\":false', '\\"p2_limit_require_owner\\":true'), encoding="utf-8")
            with self.assertRaises(init.ConfigError):
                init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td, reusable_gate_ref="v1.11.1")
            # Zero-CI standalone gate upgrading from legacy v1.11.2 (omitted ci_workflows) cleanly populates explicit ci_workflows: [] and converts to thin cleanly.
            (td / ".github/workflows/ci.yml").unlink()
            (td / ".github/workflows/private-standalone-shadow.yml").unlink()
            (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
            zero_entry = next(e for e in init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual(json.loads(zero_entry["p2_cap_json"])["ci_workflows"], [])
            legacy_zero_gate = init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), {**zero_entry, "p2_cap_json": json.dumps({"owner_decision_label": "owner-decision", "p2_followup_issue": "auto", "p2_limit_require_owner": False, "p2_round_limit": 6}, separators=(",", ":"), sort_keys=True)})
            (td / ".github/workflows/code-mower-gate.yml").write_text(legacy_zero_gate, encoding="utf-8")
            rep_z, rc_z = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
            z_wf = yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))
            self.assertTrue(rc_z == 0 and not rep_z.get("manual_review") and json.loads(z_wf["env"]["CODE_MOWER_P2_CAP_JSON"])["ci_workflows"] == [], msg=f"zero-CI legacy upgrade failed: {rep_z}")
            (td / ".github/workflows/code-mower-gate.yml").write_text(legacy_zero_gate, encoding="utf-8")
            z_thin_plan = init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td, reusable_gate_ref="v1.11.1")
            self.assertTrue(any(e["path"] == ".github/workflows/code-mower-gate.yml" for e in z_thin_plan.data["generated_files"]))
            # codex:3280026304ec7fbf6584: Standalone gate generated before literal .yml@ discovery was fixed upgrades cleanly for both ci_workflows and workflow_run.workflows.
            (td / ".github/workflows/code-mower-gate.yml@integration.yml").write_text("name: Gate Integration\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            lit_entry = next(e for e in init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn(".github/workflows/code-mower-gate.yml@integration.yml", json.loads(lit_entry["p2_cap_json"])["ci_workflows"])
            pre_fix_lit_gate = init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), {**lit_entry, "p2_cap_json": json.dumps({"owner_decision_label": "owner-decision", "p2_followup_issue": "auto", "p2_limit_require_owner": False, "p2_round_limit": 6}, separators=(",", ":"), sort_keys=True), "workflow_run_workflows_yaml": '"Code Mower Local CLI Audits"'})
            (td / ".github/workflows/code-mower-gate.yml").write_text(pre_fix_lit_gate, encoding="utf-8")
            rep_lit, rc_lit = upgrade.run_upgrade(repo=td, profile="recommended", no_actionlint=True)
            lit_wf = yaml.safe_load((td / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))
            self.assertTrue(rc_lit == 0 and not rep_lit.get("manual_review") and ".github/workflows/code-mower-gate.yml@integration.yml" in json.loads(lit_wf["env"]["CODE_MOWER_P2_CAP_JSON"])["ci_workflows"] and "Gate Integration" in (lit_wf.get("on") or lit_wf.get(True))["workflow_run"]["workflows"], msg=f"pre-fix .yml@ upgrade failed: {rep_lit}")
            (td / ".github/workflows/code-mower-gate.yml").write_text(pre_fix_lit_gate, encoding="utf-8")
            lit_thin_plan = init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td, reusable_gate_ref="v1.11.1")
            self.assertTrue(any(e["path"] == ".github/workflows/code-mower-gate.yml" and '"Gate Integration"' in e["rendered_text"] for e in lit_thin_plan.data["generated_files"]))
            # codex:43aa165f29e440c3a979: Converting a pre-fix standalone gate (with Repo CI trigger + omitted .yml@ workflow) to a thin reusable caller with p2_round_limit: null treats the legacy CI trigger as standard (drops Repo CI cleanly).
            (td / ".github/workflows/ci.yml").write_text("name: Repo CI\non:\n  pull_request:\njobs: {}\n", encoding="utf-8")
            lit_ci_entry = next(e for e in init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            pre_fix_lit_ci_gate = init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), {**lit_ci_entry, "p2_cap_json": lit_ci_entry["legacy_ref_p2_cap_json"], "workflow_run_workflows_yaml": lit_ci_entry["legacy_ref_workflow_run_workflows_yaml"]})
            (td / ".github/workflows/code-mower-gate.yml").write_text(pre_fix_lit_ci_gate, encoding="utf-8")
            (td / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace("  # p2_round_limit: 6", "  p2_round_limit: null"), encoding="utf-8")
            lit_dis_thin = next(e["rendered_text"] for e in init.render_init_plan(config.load_config(td / "code-mower.yml"), "recommended", repo_root=td, reusable_gate_ref="v1.11.1").data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertTrue('"Repo CI"' not in lit_dis_thin and '"Gate Integration"' not in lit_dis_thin)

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
        # codex:16c7a790bbb257fdcfcd & codex:c7b8ba01e60792e7812e: parse_p2_cap_json distinguishes omitted ci_workflows (None -> fail closed) from explicit [] (() -> zero-CI graduation); init emits [] ONLY for truly zero-CI repos and omits ci_workflows when conditional/paths-filtered CI exists.
        base_cfg = config.load_config(STARTER_CFG)
        emitted_zero = json.loads(p2_gate_bridge.p2_cap_json_from_config(base_cfg, ci_workflows=()))
        emitted_cond = json.loads(p2_gate_bridge.p2_cap_json_from_config(base_cfg, ci_workflows=None))
        self.assertEqual(emitted_zero["ci_workflows"], [])
        self.assertNotIn("ci_workflows", emitted_cond)
        with tempfile.TemporaryDirectory() as cond_tmp:
            croot = Path(cond_tmp)
            (croot / ".github/workflows").mkdir(parents=True)
            # Truly zero CI workflows -> explicit ci_workflows: []
            z_entry = next(e for e in init.render_init_plan(base_cfg, "recommended", repo_root=croot).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual(json.loads(z_entry["p2_cap_json"])["ci_workflows"], [])
            # Sole CI workflow with paths: filter -> ci_workflows omitted (fail closed), even if its display name collides with "Code Mower Local CLI Audits".
            (croot / ".github/workflows/docs.yml").write_text("name: Code Mower Local CLI Audits\non:\n  pull_request:\n    paths: ['docs/**']\njobs: {}\n", encoding="utf-8")
            c_entry = next(e for e in init.render_init_plan(base_cfg, "recommended", repo_root=croot).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            c_parsed = json.loads(c_entry["p2_cap_json"])
            self.assertNotIn("ci_workflows", c_parsed)
            self.assertIsNone(p2_gate_bridge.parse_p2_cap_json(c_entry["p2_cap_json"])[2])  # type: ignore[index]
            # codex:a2d57af217293362e23c: Legacy standalone gate on conditional-only PR CI repo that previously had ci_workflows: [] converts to reusable thin caller and upgrades cleanly to the fail-closed omitted-ci_workflows payload.
            (croot / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
            (croot / ".github/workflows/docs.yml").write_text("name: Docs CI\non:\n  pull_request:\n    paths: ['docs/**']\njobs: {}\n", encoding="utf-8")
            c_entry2 = next(e for e in init.render_init_plan(config.load_config(croot / "code-mower.yml"), "recommended", repo_root=croot).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            legacy_cond_empty_gate = init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), {**c_entry2, "p2_cap_json": json.dumps({**json.loads(c_entry2["p2_cap_json"]), "ci_workflows": []}, separators=(",", ":"), sort_keys=True)})
            (croot / ".github/workflows/code-mower-gate.yml").write_text(legacy_cond_empty_gate, encoding="utf-8")
            cond_thin = init.render_init_plan(config.load_config(croot / "code-mower.yml"), "recommended", repo_root=croot, reusable_gate_ref="v1.11.1")
            self.assertTrue(any(e["path"] == ".github/workflows/code-mower-gate.yml" for e in cond_thin.data["generated_files"]))
            rep_cond, rc_cond = upgrade.run_upgrade(repo=croot, profile="recommended", no_actionlint=True)
            cond_wf = yaml.safe_load((croot / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))
            self.assertTrue(rc_cond == 0 and not rep_cond.get("manual_review") and "ci_workflows" not in json.loads(cond_wf["env"]["CODE_MOWER_P2_CAP_JSON"]), msg=f"conditional-only legacy upgrade failed: {rep_cond}")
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
        # 1-2. #1288 items 2 & 5 + #1284 item 2: default ci_workflows=None; branches:[main]/branches-ignore required; push/tags-ignore fails closed; tag-only stays [].
        self.assertNotIn("ci_workflows", json.loads(p2_gate_bridge.p2_cap_json_from_config(base_cfg)))
        with tempfile.TemporaryDirectory() as tmp:
            root, wf = Path(tmp), Path(tmp) / ".github/workflows"
            wf.mkdir(parents=True)
            def _gate_p2(cfg_obj: dict[str, object]) -> dict[str, object]:
                return json.loads(next(e for e in init.render_init_plan(cfg_obj, "recommended", repo_root=root).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")["p2_cap_json"])
            for fn, txt in (("ci.yml", "name: Main CI\non:\n  pull_request:\n    branches: [main]\njobs: {}\n"), ("neg.yml", "name: Neg CI\non:\n  pull_request:\n    branches: ['*', '!main']\njobs: {}\n"), ("ign.yml", "name: Ign CI\non:\n  pull_request:\n    branches-ignore: [gh-pages]\njobs: {}\n")):
                (wf / fn).write_text(txt, encoding="utf-8")
            p2_main = _gate_p2(base_cfg)
            (wf / "glob.yml").write_text("name: Glob CI\non:\n  pull_request:\n    branches: ['release/[0-9]*']\njobs: {}\n", encoding="utf-8")
            self.assertEqual((p2_main["ci_workflows"], p2_main["ci_default_branches"], p2_gate_bridge._gha_branches_match(["*", "!main", "*"], "main"), p2_gate_bridge._gha_branches_match(["*", "!main"], "main"), _gate_p2(base_cfg)["ci_workflows"]), ([".github/workflows/ci.yml", ".github/workflows/ign.yml"], ["main"], True, False, [".github/workflows/ci.yml", ".github/workflows/ign.yml"]))
            [(wf / fn).unlink() for fn in ("glob.yml", "ign.yml")]
            self.assertEqual(_gate_p2({**base_cfg, "repositories": [{"slug": REPO, "default_branch": "master"}]})["ci_workflows"], [".github/workflows/neg.yml"])
            [(wf / fn).unlink() for fn in ("ci.yml", "neg.yml")]
            (wf / "push-ci.yml").write_text("name: Push CI\non:\n  push:\n    tags-ignore: ['v*']\njobs: {}\n", encoding="utf-8")
            self.assertNotIn("ci_workflows", _gate_p2(base_cfg))
            (wf / "push-ci.yml").write_text("name: Tag Release\non:\n  push:\n    tags: ['v*']\njobs: {}\n", encoding="utf-8")
            self.assertEqual(_gate_p2(base_cfg)["ci_workflows"], [])
        self.assertIn("format('live-pr-{0}', inputs.pr_number || github.event.pull_request.number", REUSABLE_WF.read_text(encoding="utf-8"))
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

    def test_gate_publisher_config_grok_build_defaults_and_reusable_deferral(self) -> None:
        base_cfg = config.load_config(STARTER_CFG)
        self.assertEqual((config.gate_publisher_from_config(base_cfg), config.gate_publisher_from_config({**base_cfg, "gate": {"publisher": "cloud_app"}}), config.gate_publisher_from_config({**base_cfg, "gate": {"publisher": "actions"}}), config.gate_publisher_from_config({**base_cfg, "gate": {}}), config.validate_config({**base_cfg, "gate": {"publisher": "cloud_app"}}), config.validate_config({**base_cfg, "gate": {"publisher": "actions"}})), ("actions", "cloud_app", "actions", "actions", [], []))
        for bad_gate in ("cloud_app", {"publisher": "bogus"}, {"publisher": None}, {"unknown": "x"}):
            self.assertTrue(bool(config.validate_config({**base_cfg, "gate": bad_gate})), bad_gate)
            self.assertRaises(ValueError, config.gate_publisher_from_config, {**base_cfg, "gate": bad_gate})
        from code_mower import agent_rules
        gb_lanes, gb_ov = init._parse_builder_lanes("grok-build"), init._builder_mention_overrides("grok-build")
        gb_plan = init.render_init_plan({**base_cfg, "builder_identity": {**base_cfg["builder_identity"], "fix_round_mentions": {}}}, "recommended", builders=gb_lanes, builder_mention_overrides=gb_ov)
        gb_fix_wf = next(e for e in gb_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-fix-round-dispatch.yml")
        thin_plan = init.render_init_plan({**base_cfg, "gate": {"publisher": "cloud_app"}}, "thin", source_kind="packaged_starter", reusable_gate_ref="v1.14.0")
        for fn, args, kw in ((init.render_init_plan, ({**base_cfg, "gate": {"publisher": "cloud_app"}}, "thin"), {"source_kind": "packaged_starter", "reusable_gate_ref": "v1.11.0"}), (init.render_init_plan, ({**base_cfg, "gate": {"publisher": "cloud_app"}}, "recommended"), {}), (agent_rules.render_thin_gate_caller_workflow, (), {"reusable_ref": "v1.11.0", "gate_publisher": "cloud_app"})):
            self.assertRaises((config.ConfigError, ValueError), fn, *args, **kw)
        gb_cfg = {**base_cfg, "builder_identity": {**base_cfg["builder_identity"], "fix_round_mentions": {**base_cfg["builder_identity"]["fix_round_mentions"], "grok-build": "@Build"}, "trailers": {**base_cfg["builder_identity"]["trailers"], "CODE_MOWER_BUILDER:grok-build": "grok-build", "CODE_MOWER_BUILDER:grok_build": "cursor"}}}
        self.assertEqual((gb_lanes, gb_ov, gb_plan.data["builder_loop"]["lanes"][0]["mention"], next(r["mention"] for r in json.loads(gb_fix_wf["fix_round_rules_json"]) if r["builder_lane"] == "cursor"), next(e for e in thin_plan.data["generated_files"] if e["path"] == "code-mower.yml")["config_data"]["gate"], config.validate_config(gb_cfg), agent_rules.detect_thin_gate_caller(agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.14.0", gate_publisher="cloud_app"))["gate_publisher"]), (("cursor",), {"cursor": "@Build"}, "@Build", "@Build", {"publisher": "cloud_app"}, [], "cloud_app"))
        reusable = yaml.safe_load(REUSABLE_WF.read_text(encoding="utf-8"))
        eval_step = reusable["jobs"]["gate"]["steps"][-1]
        self.assertEqual(("gate_publisher" in (reusable.get("on") or reusable.get(True))["workflow_call"]["inputs"], eval_step["env"]["INPUT_GATE_PUBLISHER"], eval_step["env"]["CODE_MOWER_GATE_PUBLISHER"]), (True, "${{ inputs.gate_publisher }}", "${{ vars.CODE_MOWER_GATE_PUBLISHER || '' }}"))
        py_script = eval_step["run"].split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            (bin_dir := (td := Path(tmp)) / "bin").mkdir()
            gh_log, gh_bin, cfg_file = td / "gh.log", bin_dir / "gh", td / "code-mower.yml"
            gh_bin.write_text(f"#!{sys.executable}\nimport json, os, sys\nopen({str(gh_log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\nif sys.argv[-1].endswith('/pulls/42'): print(json.dumps({{'head':{{'sha':'{_sha(9)}'}},'auto_merge':{{'merge_method':'squash'}} if os.environ.get('TEST_AM')=='1' else None}})); sys.exit(0)\nif '/labels' in sys.argv[-1]: print('[[]]'); sys.exit(0)\nif '--disable-auto' in sys.argv or 'statuses/' in ' '.join(sys.argv): sys.exit(0)\nsys.exit(99)\n", encoding="utf-8")
            gh_bin.chmod(0o755)
            cfg_file.write_text("version: 1\ngate:\n  publisher: cloud_app\n", encoding="utf-8")
            base_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "PYTHONPATH": str(ROOT / "src"), "GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "1", "CALLER_CONFIG_PATH": str(cfg_file), "INPUT_PR_NUMBER": "42", "INPUT_GATE_PUBLISHER": "", "CODE_MOWER_GATE_PUBLISHER": ""}
            for extra in ({}, {"CALLER_CONFIG_PATH": str(td / "missing.yml"), "CODE_MOWER_GATE_PUBLISHER": "cloud_app"}, {"CALLER_CONFIG_PATH": str(td / "missing.yml"), "INPUT_GATE_PUBLISHER": "cloud_app"}):
                res = subprocess.run([sys.executable, "-c", py_script], env={**base_env, **extra}, capture_output=True, text=True, check=False)
                self.assertEqual((res.returncode, "Deferred to Hosted Cloud Gate" in res.stdout, "statuses/" in (gh_log.read_text(encoding="utf-8") if gh_log.exists() else "")), (0, True, False), extra)
            am_res, old_res = subprocess.run([sys.executable, "-c", py_script], env={**base_env, "TEST_AM": "1"}, capture_output=True, text=True, check=False), subprocess.run([sys.executable, "-c", "import code_mower.config as _c\ndelattr(_c, 'gate_publisher_from_config')\ndelattr(_c, 'parse_gate_publisher')\n" + py_script], env=base_env, capture_output=True, text=True, check=False)
            am_log = gh_log.read_text(encoding="utf-8")
            bad_res, ov_res = (subprocess.run([sys.executable, "-c", py_script], env={**base_env, **ex}, capture_output=True, text=True, check=False) for ex in ({"INPUT_GATE_PUBLISHER": "bogus"}, {"INPUT_GATE_PUBLISHER": "actions", "INPUT_PR_NUMBER": ""}))
            self.assertEqual((am_res.returncode, "--disable-auto" in am_log, "statuses/" in am_log, old_res.returncode, "Deferred to Hosted Cloud Gate" in old_res.stdout, bad_res.returncode, "state=failure" in gh_log.read_text(encoding="utf-8"), ov_res.returncode, "No PR number available" in ov_res.stdout), (0, True, False, 0, True, 1, True, 0, True))

    def test_v115_shadow_gate_exclusion_pending_ci_and_checkin_ref_guards(self) -> None:
        base_cfg = config.load_config(STARTER_CFG)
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

    def test_v115_protected_checkin_fallthrough_base_edit_invalidation_and_automerge_1301(self) -> None:
        import base64
        import hashlib
        import re as _re
        import textwrap
        dogfood_cfg, lbl_env = config.load_config(ROOT / "code-mower.yml"), yaml.safe_load((ROOT / ".github/workflows/code-mower-agent-pr-labeler.yml").read_text(encoding="utf-8"))["env"]
        cursor_rule = next(r for r in json.loads(lbl_env["CODE_MOWER_AGENT_PR_RULES_JSON"]) if r["builder_lane"] == "cursor")
        self.assertEqual((config.validate_config(dogfood_cfg), dogfood_cfg["builder_identity"]["labels"]["builder:grok-build"], dogfood_cfg["builder_identity"]["authors"]["grok-build[bot]"], dogfood_cfg["builder_identity"]["branch_prefixes"]["grok-build/"], dogfood_cfg["builder_identity"]["trailers"]["CODE_MOWER_BUILDER:grok-build"], cursor_rule["branch_prefixes"], cursor_rule["builder_labels"], json.loads(lbl_env["CODE_MOWER_AGENT_PR_AUTHORS_JSON"])["grok-build[bot]"]), ([], "cursor", "cursor", "cursor", "cursor", ["cursor/", "grok-build/"], ["builder:cursor", "builder:grok-bot", "builder:grok-build"], "cursor"))
        for wf_p in (GATE_TMPL, GATE_WF, REUSABLE_WF):
            [compile(textwrap.dedent(b), str(wf_p), "exec") for b in _re.findall(r"<<'PY'\n(.*?)\n\s*PY\b", wf_p.read_text(encoding="utf-8"), _re.S)]
        head, py_script = _sha(9), next(s for s in yaml.safe_load(GATE_WF.read_text(encoding="utf-8"))["jobs"]["gate"]["steps"] if s.get("name") == "Publish Code Mower gate status")["run"].split('python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n', 1)[1].split("\nPY\n", 1)[0]
        pass_cmts = [{"id": 10, "created_at": "2026-12-14T10:00:00Z", "user": {"login": "codex-audit-bot"}, "body": f"Codex Audit - PASS\nHead SHA: `{head}`\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"}, {"id": 11, "created_at": "2026-12-14T10:01:00Z", "user": {"login": "claude-audit-bot"}, "body": f"Claude Audit - PASS\nHead SHA: `{head}`\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"}]
        base_env = {**os.environ, "GITHUB_ACTIONS": "", "GITHUB_EVENT_PATH": "", "PYTHONPATH": str(ROOT / "src"), "GITHUB_REPOSITORY": REPO, "HEAD_SHA": head, "PR_NUMBER": "42", "CODE_MOWER_GATE_LANES_JSON": json.dumps([{"id": "codex", "author_lane": "codex", "display_name": "Codex", "done": "codex-audit-done", "blocked": "codex-audit-blocked", "bot_authors": "codex-audit-bot", "authors_env": "CODEX_BOT_AUTHORS"}, {"id": "claude_audit", "author_lane": "claude", "display_name": "Claude", "done": "claude-audit-done", "blocked": "claude-audit-blocked", "bot_authors": "claude-audit-bot", "authors_env": "CLAUDE_AUDIT_BOT_AUTHORS"}]), "CODE_MOWER_AUTHOR_EXCLUSION_JSON": '{"enabled":false}', "CODE_MOWER_P2_CAP_JSON": '{"p2_round_limit":6,"owner_decision_label":"owner-decision"}', "CODE_MOWER_OWNER_LOGIN": "owner", "CODE_MOWER_GATE_OVERRIDE_LABEL": "gate:override", "CODE_MOWER_OWNER_LABEL": "needs-owner"}
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            def _eval(labels: list[dict[str, str]], comments: list[dict[str, object]], events: list[dict[str, object]], extra_env: dict[str, str] | None = None, updated_at: str = "2026-12-14T10:05:00Z", runs: list[dict[str, object]] | None = None) -> str:
                for fn, obj in (("l.json", [labels]), ("c.json", [comments]), ("e.json", [events]), ("p.json", {"number": 42, "updated_at": updated_at, "head": {"ref": "feat/x", "sha": head}, "base": {"ref": "main", "sha": _sha(1), "repo": {"full_name": REPO}}, "user": {"login": "dev"}, "labels": labels, "commits": 1}), ("r.json", runs or [])):
                    (td / fn).write_text(json.dumps(obj), encoding="utf-8")
                return subprocess.run([sys.executable, "-c", py_script, *(str(td / f) for f in ("l.json", "c.json", "e.json", "p.json", "r.json"))], env={**base_env, **(extra_env or {})}, capture_output=True, text=True, check=True).stdout
            chk_out = _eval([{"name": "codex-audit-done"}, {"name": "claude-audit-done"}, {"name": "needs-owner"}, {"name": "owner-decision"}], [*pass_cmts, {"id": 12, "created_at": "2026-12-14T10:02:00Z", "user": {"login": "github-actions[bot]"}, "body": f"<!-- CODE_MOWER_P2_OWNER_CHECKIN: head_sha={head} -->\nCheck-in"}], [{"event": "labeled", "created_at": "2026-12-14T10:02:05Z", "label": {"name": "needs-owner"}, "actor": {"login": "github-actions[bot]"}}])
            base_ev_out = _eval([{"name": "codex-audit-done"}, {"name": "claude-audit-done"}], pass_cmts, [{"event": "base_ref_force_pushed", "created_at": "2026-12-14T10:05:00Z"}], runs=[{"run": {"id": 99, "status": "in_progress", "created_at": "2026-12-14T10:04:00Z", "path": ".github/workflows/codex-audit.yml", "head_sha": head, "pull_requests": [{"number": 42}]}, "jobs": [], "jobs_fetch_failed": False}])
            edit_ev_out, fresh_out = _eval([{"name": "codex-audit-done"}, {"name": "claude-audit-done"}], pass_cmts, [], {"EVENT_BASE_CHANGED": "true"}), _eval([{"name": "codex-audit-done"}, {"name": "claude-audit-done"}], [*pass_cmts, {**pass_cmts[0], "id": 20, "created_at": "2026-12-14T10:06:00Z"}, {**pass_cmts[1], "id": 21, "created_at": "2026-12-14T10:06:05Z"}], [{"event": "base_ref_changed", "created_at": "2026-12-14T10:05:00Z"}])
            def _mk_de(bsha: str) -> str:
                return f"{base64.urlsafe_b64encode(raw := json.dumps({'schema_version': 'code_mower.deltaEnvelope.v1', 'base_sha': bsha, 'head_sha': head, 'created_at': '2026-12-14T10:06:00Z'}, separators=(',', ':')).encode('utf-8')).decode('ascii')}.{hashlib.sha256(raw).hexdigest()}"
            (bin_dir := td / "rbin").mkdir()
            rlog, rgh, rcfg = td / "rgh.log", bin_dir / "gh", td / "code-mower.yml"
            rgh.write_text(f"#!{sys.executable}\nimport sys\ns = ' '.join(sys.argv)\nprint('ahead\\t2026-12-14T10:05:30Z\\t1\\t1\\t0' if f'compare/{_sha(7)}...{_sha(1)}' in s else ('ahead\\t2026-12-14T09:00:00Z\\t1\\t1\\t0' if f'compare/{_sha(6)}...{_sha(1)}' in s else 'behind\\t\\t0\\t0\\t1'))\n", encoding="utf-8")
            rgh.chmod(0o755)
            late_pub_out = _eval([{"name": "codex-audit-done"}, {"name": "claude-audit-done"}], [{**pass_cmts[0], "id": 22, "created_at": "2026-12-14T10:06:00Z", "body": pass_cmts[0]["body"] + "\n<!-- CODE_MOWER_AUDIT_PUBLICATION: {\"created_at\":1797242640} -->"}, {**pass_cmts[1], "id": 23, "created_at": "2026-12-14T10:06:05Z", "body": pass_cmts[1]["body"] + f"\n<!-- CODE_MOWER_DELTA_ENVELOPE: {_mk_de(_sha(8))} -->"}], [{"event": "base_ref_changed", "created_at": "2026-12-14T10:05:00Z"}], {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"})
            ff_ok_out, ff_old_out = (_eval([{"name": "codex-audit-done"}, {"name": "claude-audit-done"}], [{**pass_cmts[0], "id": 24, "created_at": "2026-12-14T10:06:00Z", "body": pass_cmts[0]["body"] + f"\n<!-- CODE_MOWER_DELTA_ENVELOPE: {_mk_de(s)} -->"}, {**pass_cmts[1], "id": 25, "created_at": "2026-12-14T10:06:05Z"}], [{"event": "base_ref_changed", "created_at": "2026-12-14T10:05:00Z"}], {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}) for s in (_sha(7), _sha(6)))
            stale_ov_out, fresh_ov_out = _eval([{"name": "gate:override"}], pass_cmts, [{"event": "committed", "sha": head}, {"event": "labeled", "created_at": "2026-12-14T10:02:00Z", "label": {"name": "gate:override"}, "actor": {"login": "owner"}}, {"event": "base_ref_changed", "created_at": "2026-12-14T10:05:00Z"}]), _eval([{"name": "gate:override"}], pass_cmts, [{"event": "committed", "sha": head}, {"event": "base_ref_changed", "created_at": "2026-12-14T10:05:00Z"}, {"event": "labeled", "created_at": "2026-12-14T10:06:00Z", "label": {"name": "gate:override"}, "actor": {"login": "owner"}}], {"EVENT_BASE_CHANGED": "true"}, updated_at="2026-12-14T10:05:00Z")
            self.assertTrue("gate_state=pending" in chk_out and "needs-owner: waiting on owner" in chk_out and "gate_state=pending" in base_ev_out and "base branch changed; waiting for audit: Codex, Claude" in base_ev_out and "base_rearm_ctx=" in base_ev_out and '"needs": "needs-codex-audit"' in base_ev_out and '"in_flight": false' in base_ev_out and "gate_state=pending" in edit_ev_out and "gate_state=success" in fresh_out and "gate_state=pending" in late_pub_out and "Codex, Claude" in late_pub_out and "gate_state=success" in ff_ok_out and "gate_state=pending" in ff_old_out and "gate_state=failure" in stale_ov_out and "is stale for current head" in stale_ov_out and "gate_state=success" in fresh_ov_out and "owner gate override" in fresh_ov_out)
            reusable_txt, thin_txt = REUSABLE_WF.read_text(encoding="utf-8"), (ROOT / "src/code_mower/templates/workflows/code-mower-thin.yml.j2").read_text(encoding="utf-8")
            self.assertTrue("edited, synchronize" in thin_txt and "elif bot_checkin_hold:" in reusable_txt and "EVENT_BASE_CHANGED:" in reusable_txt and "BASE_REF_FORCE_PUSHED_EVENT" in reusable_txt and "Auto-merge requires label" in reusable_txt and "_rearm_base_changed_labels" in reusable_txt and "trusted_comment_author=trusted_verdict_author" in reusable_txt and "trusted_comment_author=trusted_verdict_author" in GATE_WF.read_text(encoding="utf-8"))
            r_script = yaml.safe_load(reusable_txt)["jobs"]["gate"]["steps"][-1]["run"].split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
            rgh.write_text(f"#!{sys.executable}\nimport json, sys\nopen({str(rlog)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\nif sys.argv[-1].endswith('/pulls/42'): print(json.dumps({{'head':{{'sha':{head!r}}},'auto_merge':{{'merge_method':'squash'}}}})); sys.exit(0)\nif '/labels' in sys.argv[-1]: print('[[]]'); sys.exit(0)\nif '--disable-auto' in sys.argv: sys.stderr.write('HTTP 403\\n'); sys.exit(1)\nsys.exit(0)\n", encoding="utf-8")
            rcfg.write_text("version: 1\ngate:\n  publisher: cloud_app\n", encoding="utf-8")
            r_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "PYTHONPATH": str(ROOT / "src"), "GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": "1", "CALLER_CONFIG_PATH": str(rcfg), "INPUT_PR_NUMBER": "42", "INPUT_GATE_PUBLISHER": "", "CODE_MOWER_GATE_PUBLISHER": ""}
            for tok, want_st in (("", "state=pending"), ("tok-1", "state=failure")):
                rlog.unlink(missing_ok=True)
                r_res = subprocess.run([sys.executable, "-c", r_script], env={**r_env, "CODE_MOWER_GATE_AUTOMERGE_TOKEN": tok}, capture_output=True, text=True, check=False)
                self.assertTrue(r_res.returncode == 1 and want_st in (logged := rlog.read_text(encoding="utf-8")) and "Auto-merge requires label code-mower:auto-merge" in logged, (tok, logged))
            (rcfg_full := td / "code-mower-cloud.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace("merge_authority_excludes_author: true", "merge_authority_excludes_author: false\ngate:\n  publisher: cloud_app"), encoding="utf-8")
            rgh.write_text(f"#!{sys.executable}\nimport json, os, sys\nopen({str(rlog)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\na = sys.argv[1:]\nif a[-1].endswith('/pulls/42'): print(json.dumps({{'number':42,'updated_at':'2026-12-14T10:05:00Z','head':{{'ref':'feat/x','sha':{head!r}}},'base':{{'ref':'main','sha':{_sha(2)!r} if open({str(rlog)!r}).read().count('/pulls/42') > 1 else {_sha(1)!r},'repo':{{'full_name':{REPO!r}}}}},'user':{{'login':'dev'}},'labels':[{{'name':'codex-audit-done'}},{{'name':'claude-audit-done'}}],'commits':1,'auto_merge':None}})); sys.exit(0)\nif '/labels' in a[-1]: print(json.dumps([[{{'name':'codex-audit-done'}},{{'name':'claude-audit-done'}}]])); sys.exit(0)\nif '/comments' in a[-1]: print(json.dumps({json.dumps(pass_cmts)})); sys.exit(0)\nif a[:2] == ['api', 'graphql']: print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':{{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'BaseRefChangedEvent','createdAt':'2026-12-14T10:05:00Z'}}]}}}}}}}}}})); sys.exit(0)\nif '/actions/runs' in a[-1]: print(json.dumps({{'total_count':0,'workflow_runs':[]}})); sys.exit(0)\nif '--remove-label' in a and 'claude-audit-done' in a and os.environ.get('FAIL_RM') == '1': sys.exit(1)\nsys.exit(0)\n", encoding="utf-8")
            for pub_mode, fail_rm, want_rc, want_st in (("actions", "1", 0, "state=pending"), ("cloud_app", "0", 0, ""), ("cloud_app", "1", 1, "state=failure")):
                rlog.unlink(missing_ok=True)
                bc_res = subprocess.run([sys.executable, "-c", r_script], env={**r_env, "CALLER_CONFIG_PATH": str(rcfg_full), "INPUT_GATE_PUBLISHER": pub_mode, "EVENT_BASE_CHANGED": "true", "FAIL_RM": fail_rm}, capture_output=True, text=True, check=False)
                bc_log = rlog.read_text(encoding="utf-8")
                self.assertTrue(bc_res.returncode == want_rc and ((want_st in bc_log) if want_st else ("/statuses/" not in bc_log)) and "--remove-label codex-audit-done" in bc_log and "--add-label needs-codex-audit" in bc_log and (("--add-label needs-claude-audit" in bc_log) is (fail_rm == "0")), (pub_mode, fail_rm, bc_res.stderr, bc_log))

    def test_v116_source_run_cutoff_control_comments_and_force_push_checkin_1321(self) -> None:
        from code_mower import audit_publication, context_review
        head, gate_step = _sha(9), next(s for s in yaml.safe_load(GATE_WF.read_text(encoding="utf-8"))["jobs"]["gate"]["steps"] if s.get("name") == "Publish Code Mower gate status")["run"]
        py_script, rearm_script, r_script = gate_step.split('python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n', 1)[1].split("\nPY\n", 1)[0], gate_step.split('python3 - "${base_rearm_ctx}" <<\'PY\'', 1)[1].split("\n", 1)[1].split("\nPY\n", 1)[0], yaml.safe_load(REUSABLE_WF.read_text(encoding="utf-8"))["jobs"]["gate"]["steps"][-1]["run"].split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        def _pub(cid: int, lane: str, sid: int, pid: int, *, verdict: str = "PASS", created_at: str = "2026-12-14T10:06:05Z", base_ref: str | None = None) -> tuple[dict[str, object], dict[str, object]]:
            val: dict[str, object] = {"schema": audit_publication.SCHEMA, "repository_id": 101, "pr_number": 42, "head_sha_start": head, "head_sha_end": head, "lane": lane, "verdict": verdict, "created_at": 1797242760, "source_run_id": sid, "source_run_attempt": 1, "source_job_id": sid + 10, **({"base_ref": base_ref} if base_ref is not None else {})}
            run_obj = {"id": pid, "name": audit_publication.WORKFLOW_NAME, "path": audit_publication.WORKFLOW, "event": "repository_dispatch", "run_attempt": 1, "status": "completed", "conclusion": "success", "head_branch": "main", "head_sha": _sha(1), "created_at": "2026-12-14T10:06:00Z", "repository": {"id": 101, "full_name": REPO}, "head_repository": {"id": 101}}
            return ({"id": cid, "created_at": created_at, "user": {"login": "github-actions[bot]"}, "body": audit_publication.render(val, run_obj, cid)}, {f"/repos/{REPO}/actions/runs/{pid}": run_obj, f"/repos/{REPO}/actions/runs/{pid}/jobs?per_page=100": {"total_count": 1, "jobs": [{"id": pid + 1, "run_id": pid, "run_attempt": 1, "name": audit_publication.receipt_name(val, cid), "status": "completed", "conclusion": "success"}]}})
        (c_old, m_old), (c_new, m_new), (c_disp, m_disp), (c_blk, m_blk), (c_ctx, m_ctx), (c_opr, m_opr), (c_ohd, m_ohd), (c_onp, m_onp), (c_tr, m_tr), (c_err, m_err), (c_err_p, m_err_p), (c_att_err, _), (c_bad_ts, m_bad_ts), (c_pr_err, m_pr_err), (c_inc_pub, _), (c_bad_psha, m_bad_psha), (c_inc_jobs, m_inc_jobs), (c_bad_job, m_bad_job), (c_bad_pr, m_bad_pr), (c_bad_sha, m_bad_sha), (c_old_err, m_old_err), (c_sha, m_sha), (c_cmp_err, m_cmp_err), (c_cmp_bad, m_cmp_bad), (c_cl, m_cl) = (_pub(301, "codex", 700, 800), _pub(302, "codex", 701, 801), _pub(324, "codex", 715, 824), _pub(319, "codex", 701, 819, verdict="BLOCKED"), _pub(303, "codex", 702, 802), _pub(320, "codex", 711, 820), _pub(322, "codex", 713, 822), _pub(323, "codex", 714, 823), _pub(321, "codex", 712, 821, created_at="2026-12-14T10:07:00Z"), _pub(304, "codex", 703, 803, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(325, "codex", 703, 825, created_at="2026-12-14T10:07:00Z"), _pub(309, "codex", 701, 809, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(310, "codex", 707, 810, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(311, "codex", 701, 811, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z", base_ref="main"), _pub(313, "codex", 701, 813, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(318, "codex", 701, 818, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(315, "codex", 701, 815, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(316, "codex", 701, 816, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(314, "codex", 709, 814, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(317, "codex", 710, 817, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(308, "codex", 703, 808, created_at="2026-12-14T10:00:00Z"), _pub(306, "codex", 705, 805), _pub(307, "codex", 706, 806, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(312, "codex", 708, 812, verdict="BLOCKED", created_at="2026-12-14T10:07:00Z"), _pub(305, "claude", 704, 804))
        _sr = lambda i, t, wf=".github/workflows/codex-audit.yml", prs=None, ev="pull_request", hsha=head: {"id": i, "path": wf, "event": ev, "head_sha": hsha, "created_at": t, **({"pull_requests": [{"head": {"sha": head}, **p} for p in prs]} if prs is not None else {})}  # noqa: E731
        api_map: dict[str, object] = {f"/repos/{REPO}": {"id": 101, "full_name": REPO, "default_branch": "main"}, f"/repos/{REPO}/actions/runs/813": {"path": audit_publication.WORKFLOW, "created_at": "2026-12-14T10:06:00Z"}, f"/repos/{REPO}/actions/runs/700": _sr(700, "2026-12-14T10:00:00Z"), f"/repos/{REPO}/actions/runs/701": _sr(701, "2026-12-14T10:05:30Z"), f"/repos/{REPO}/actions/runs/715": _sr(715, "2026-12-14T10:05:30Z", prs=[], ev="repository_dispatch", hsha=_sha(1)), f"/repos/{REPO}/actions/runs/702": _sr(702, "2026-12-14T10:05:30Z", prs=[{"number": 42, "base": {"ref": "old-base", "sha": _sha(8)}}]), f"/repos/{REPO}/actions/runs/711": _sr(711, "2026-12-14T10:05:30Z", prs=[{"number": 999, "base": {"ref": "main", "sha": _sha(1)}}]), f"/repos/{REPO}/actions/runs/713": _sr(713, "2026-12-14T10:05:30Z", prs=[{"number": 42, "head": {"sha": _sha(3)}, "base": {"ref": "main", "sha": _sha(1)}}]), f"/repos/{REPO}/actions/runs/714": _sr(714, "2026-12-14T10:05:30Z", hsha=_sha(3)), f"/repos/{REPO}/actions/runs/712": _sr(712, "2026-12-14T10:05:30Z", prs=[{"number": 42, "base": {"ref": "main", "sha": _sha(4)}}]), f"/repos/{REPO}/actions/runs/704": _sr(704, "2026-12-14T10:05:35Z", ".github/workflows/claude-audit.yml"), f"/repos/{REPO}/actions/runs/705": _sr(705, "2026-12-14T10:05:30Z", prs=[{"number": 42, "base": {"ref": "main", "sha": _sha(8)}}]), f"/repos/{REPO}/actions/runs/706": _sr(706, "2026-12-14T10:05:30Z", prs=[{"number": 42, "base": {"ref": "main", "sha": _sha(7)}}]), f"/repos/{REPO}/actions/runs/707": _sr(707, "not-a-timestamp"), f"/repos/{REPO}/actions/runs/708": _sr(708, "2026-12-14T10:05:30Z", prs=[{"number": 42, "base": {"ref": "main", "sha": _sha(5)}}]), f"/repos/{REPO}/actions/runs/709": _sr(709, "2026-12-14T10:05:30Z", prs=[{"number": 42, "base": "malformed"}]), f"/repos/{REPO}/actions/runs/710": _sr(710, "2026-12-14T10:05:30Z", prs=[{"number": 42, "base": {"ref": "main", "sha": "not-a-sha"}}]), **m_old, **m_new, **m_disp, **m_blk, **m_ctx, **m_opr, **m_ohd, **m_onp, **m_tr, **m_err, **m_err_p, **m_bad_ts, **m_pr_err, **m_bad_psha, f"/repos/{REPO}/actions/runs/818": {**m_bad_psha[f"/repos/{REPO}/actions/runs/818"], "head_sha": "bad-sha"}, **m_inc_jobs, f"/repos/{REPO}/actions/runs/815/jobs?per_page=100": {"total_count": 2, "jobs": m_inc_jobs[f"/repos/{REPO}/actions/runs/815/jobs?per_page=100"]["jobs"]}, **m_bad_job, f"/repos/{REPO}/actions/runs/816/jobs?per_page=100": {"total_count": 1, "jobs": [{**m_bad_job[f"/repos/{REPO}/actions/runs/816/jobs?per_page=100"]["jobs"][0], "status": "in_progress", "conclusion": None}]}, **m_bad_pr, **m_bad_sha, **m_old_err, **m_sha, **m_cmp_err, **m_cmp_bad, **m_cl}
        gha_lanes = [{"id": "codex", "author_lane": "codex", "display_name": "Codex", "done": "codex-audit-done", "blocked": "codex-audit-blocked", "needs": "needs-codex-audit", "bot_authors": "github-actions[bot]", "authors_env": "CODEX_BOT_AUTHORS", "github_actions_workflows": audit_publication.WORKFLOW}, {"id": "claude_audit", "author_lane": "claude", "display_name": "Claude", "done": "claude-audit-done", "blocked": "claude-audit-blocked", "needs": "needs-claude-audit", "bot_authors": "github-actions[bot]", "authors_env": "CLAUDE_AUDIT_BOT_AUTHORS", "github_actions_workflows": audit_publication.WORKFLOW}]
        with tempfile.TemporaryDirectory() as tmp:
            td, bin_dir, rearm_log, fake_gh, cmts_file, gql_ok = (p := Path(tmp)), p / "bin", p / "rearm.log", p / "bin" / "gh", p / "live_cmts.json", json.dumps({"data": {"repository": {"pullRequest": {"timelineItems": {"pageInfo": {"hasPreviousPage": False, "startCursor": ""}, "nodes": [{"__typename": "BaseRefChangedEvent", "createdAt": "2026-12-14T10:05:00Z"}]}}}}})
            (bin_dir.mkdir(), (td / "api_map.json").write_text(json.dumps(api_map), encoding="utf-8"), (td / "sitecustomize.py").write_text("import io, json, os, urllib.error, urllib.request\nif (p := os.environ.get('CM_API_MAP')):\n    _m = json.load(open(p, encoding='utf-8'))\n    class _R(io.BytesIO):\n        def __enter__(self): return self\n        def __exit__(self, *a): return False\n    def _op(req, timeout=30):\n        u = req.full_url.replace('https://api.github.com', '')\n        if u not in _m: raise urllib.error.HTTPError(req.full_url, 500, 'err', {}, None)\n        return _R(json.dumps(_m[u]).encode('utf-8'))\n    urllib.request.urlopen = _op\n", encoding="utf-8"))
            (fake_gh.write_text(f"#!{sys.executable}\nimport json, os, sys\na = sys.argv[1:]\nopen({str(rearm_log)!r}, 'a').write(' '.join(a) + '\\n')\nif any('since=' in x for x in a): sys.exit(9)\nif any('compare/{_sha(8)}...{_sha(1)}' in x for x in a): print('behind\\t\\t0\\t0\\t1'); sys.exit(0)\nif any('compare/{_sha(4)}...{_sha(1)}' in x for x in a): print('ahead\\t2026-12-14T10:05:30Z\\t300\\t250\\t0'); sys.exit(0)\nif any('compare/{_sha(5)}...{_sha(1)}' in x for x in a): print('diverged\\t\\t0\\t0\\t0'); sys.exit(0)\nif any('compare/{_sha(7)}...{_sha(1)}' in x for x in a): sys.exit(1)\nif '--jq' in a and any('/pulls/42' in x for x in a): print({f'{head}\t{_sha(1)}\tmain'!r}); sys.exit(0)\nlbls = [{{'name': x}} for x in os.environ.get('CM_LIVE_LBLS', 'codex-audit-done').split(',') if x]\nif a[-1].endswith('/pulls/42'): print(json.dumps({{'number':42,'updated_at':'2026-12-14T10:05:00Z','head':{{'ref':'feat/x','sha':{head!r}}},'base':{{'ref':'main','sha':{_sha(1)!r},'repo':{{'full_name':{REPO!r}}}}},'user':{{'login':'dev'}},'labels':lbls,'commits':1,'auto_merge':None}})); sys.exit(0)\nif '/labels' in a[-1]: print(json.dumps([lbls])); sys.exit(0)\nif '/events' in a[-1]: print(os.environ.get('CM_LIVE_EVS', '[[]]')); sys.exit(0)\nif '/comments' in a[-1]: d = json.load(open({str(cmts_file)!r}, encoding='utf-8')); print(json.dumps([d] if '--slurp' in a else d)); sys.exit(0)\nif a[:2] == ['api', 'graphql']: print({gql_ok!r}); sys.exit(0)\nif '/actions/runs' in a[-1]: print(json.dumps({{'total_count':0,'workflow_runs':[]}})); sys.exit(0)\nsys.exit(0)\n", encoding="utf-8"), fake_gh.chmod(0o755))
            env_base = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "GITHUB_ACTIONS": "", "GITHUB_EVENT_PATH": "", "GH_TOKEN": "tok", "GITHUB_TOKEN": "tok", "CM_API_MAP": str(td / "api_map.json"), "PYTHONPATH": f"{td}:{ROOT / 'src'}", "GITHUB_REPOSITORY": REPO, "HEAD_SHA": head, "PR_NUMBER": "42", "CODE_MOWER_GATE_LANES_JSON": json.dumps(gha_lanes), "CODE_MOWER_AUTHOR_EXCLUSION_JSON": '{"enabled":false}', "CODE_MOWER_P2_CAP_JSON": '{"p2_round_limit":6,"owner_decision_label":"owner-decision"}', "CODE_MOWER_OWNER_LOGIN": "owner", "CODE_MOWER_GATE_OVERRIDE_LABEL": "gate:override", "CODE_MOWER_OWNER_LABEL": "needs-owner"}
            def _run_gate(cmts: list[dict[str, object]], extra_env: dict[str, str] | None = None, extra_lbls: list[dict[str, str]] | None = None) -> str:
                lbls = [{"name": "codex-audit-done"}, {"name": "claude-audit-done"}, *(extra_lbls or [])]
                [(td / fn).write_text(json.dumps(obj), encoding="utf-8") for fn, obj in (("l.json", [lbls]), ("c.json", [cmts]), ("e.json", [[{"event": "base_ref_changed", "created_at": "2026-12-14T10:05:00Z"}]]), ("p.json", {"number": 42, "updated_at": "2026-12-14T10:05:00Z", "head": {"ref": "feat/x", "sha": head}, "base": {"ref": "main", "sha": _sha(1), "repo": {"full_name": REPO}}, "user": {"login": "dev"}, "labels": lbls, "commits": 1}), ("r.json", []))]
                return subprocess.run([sys.executable, "-c", py_script, *(str(td / f) for f in ("l.json", "c.json", "e.json", "p.json", "r.json"))], env={**env_base, **(extra_env or {})}, capture_output=True, text=True, check=True).stdout
            out_old, out_new, out_disp, out_ctx, out_opr, out_ohd, out_onp, out_err, out_att, out_bts, out_pre, out_inc, out_bpsha, out_ij, out_bj, out_bpr, out_bsha, out_sha, out_cmp_err, out_cmp_bad = (_run_gate(cs) for cs in ([c_old, c_cl], [c_new, c_cl], [c_disp, c_cl], [c_ctx, c_cl], [c_opr, c_cl], [c_ohd, c_cl], [c_onp, c_cl], [c_new, c_err, c_cl], [c_new, c_att_err, c_cl], [c_new, c_bad_ts, c_cl], [c_new, c_pr_err, c_cl], [c_new, c_inc_pub, c_cl], [c_new, c_bad_psha, c_cl], [c_new, c_inc_jobs, c_cl], [c_new, c_bad_job, c_cl], [c_new, c_bad_pr, c_cl], [c_new, c_bad_sha, c_cl], [c_sha, c_cl], [c_new, c_cmp_err, c_cl], [c_new, c_cmp_bad, c_cl]))
            self.assertTrue("gate_state=pending" in out_old and "Codex" in out_old and "gate_state=success" in out_new and "gate_state=success" in out_disp and "unable to verify in-flight audit runs" in _run_gate([c_new, c_cl], {"AUDIT_RUNS_FETCH_FAILED": "true"}) and "gate_state=success" in _run_gate([c_new, c_err_p, c_cl], {"CODE_MOWER_AUTHOR_EXCLUSION_JSON": '{"enabled":true,"labels":{"builder:codex":"codex"}}'}, [{"name": "builder:codex"}]) and "unable to verify audit run after base change" in _run_gate([c_new, c_err, c_cl], {"CODE_MOWER_AUTHOR_EXCLUSION_JSON": '{"enabled":true,"labels":{"builder:codex":"codex"}}'}, [{"name": "builder:codex"}]) and "gate_state=failure" in _run_gate([c_blk, c_err, c_cl], {"CODE_MOWER_AUTHOR_EXCLUSION_JSON": '{"enabled":true,"labels":{"builder:codex":"codex"}}'}, [{"name": "builder:codex"}]) and all("gate_state=pending" in o for o in (out_ctx, out_opr, out_ohd, out_onp)) and all("gate_state=pending" in o and "unable to verify audit run after base change" in o for o in (out_err, out_att, out_bts, out_pre, out_inc, out_bpsha, out_ij, out_bj, out_bpr, out_bsha, out_cmp_err, out_cmp_bad)) and "gate_state=pending" in out_sha and "Codex" in out_sha)
            ctrl_val, rearm_ctx = {"revision": "a" * 32, "head": head, "required": False, "state": "available", "expires_at": "2099-01-01T00:00:00Z"}, json.dumps({"lanes": [{"id": "codex", "author_lane": "codex", "done": "codex-audit-done", "blocked": "codex-audit-blocked", "needs": "needs-codex-audit", "bot_authors": "codex-audit-bot,github-actions[bot]", "authors_env": "CODEX_BOT_AUTHORS", "github_actions_workflows": audit_publication.WORKFLOW, "in_flight": False}], "cutoff": 1797242700.0, "unparseable": False, "ev_bc": False, "base_sha": _sha(1), "base_ref": "main", "prev_base_sha": _sha(8), "auth": ["owner"], "ctx_req": False})
            ctrl_cmt, unbound_pass, bound_pass, unk_requeue = {"id": 1, "created_at": "2026-12-14T10:00:00Z", "user": {"login": "owner"}, "body": f"{context_review.INPUT_HEADER}\n{context_review.marker(ctrl_val)}\n"}, (up := {"id": 40, "created_at": "2026-12-14T10:06:00Z", "user": {"login": "codex-audit-bot"}, "body": f"Codex Audit - PASS\nHead SHA: `{head}`\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"}), {**up, "id": 41, "body": up["body"] + f"\n{context_review.marker(ctrl_val, review=True)}"}, {"id": 42, "created_at": "2026-12-14T10:06:10Z", "user": {"login": "codex-audit-bot"}, "body": f"Head SHA: `{head}`\n<!-- CODE_MOWER_AUDIT_REQUEUE: kind=unknown -->"}
            self.assertTrue("base_rearm_ctx=" in (out_unk_rearm := _run_gate([ctrl_cmt, bound_pass, unk_requeue, c_cl], {"CODE_MOWER_DECISION_AUTHORITIES": "owner", "CODEX_BOT_AUTHORS": "codex-audit-bot"})) and '"id": "codex"' in out_unk_rearm, out_unk_rearm)
            for live_c, want_add, want_rm, live_lbl in (([ctrl_cmt, unbound_pass], True, True, "codex-audit-done"), ([ctrl_cmt, bound_pass], False, False, "codex-audit-done"), ([ctrl_cmt, bound_pass, unk_requeue], False, True, "codex-audit-done"), ([c_old], True, True, "codex-audit-done"), ([c_old_err], True, True, "codex-audit-done"), ([c_new], False, False, "codex-audit-done"), ([c_blk, c_tr], True, False, "codex-audit-blocked")):
                (rearm_log.unlink(missing_ok=True), cmts_file.write_text(json.dumps(live_c), encoding="utf-8"), res := subprocess.run([sys.executable, "-c", rearm_script, rearm_ctx], env={**env_base, "CM_LIVE_LBLS": live_lbl}, capture_output=True, text=True, check=False))
                self.assertEqual((res.returncode, "--add-label needs-codex-audit" in (lg := rearm_log.read_text(encoding="utf-8") if rearm_log.exists() else ""), f"--remove-label {live_lbl}" in lg), (0, want_add, want_rm), res.stderr)
            _, r_common, pre_ev, post_ev, _rr = ((rcfg := td / "cm-reusable.yml").write_text(STARTER_CFG.read_text(encoding="utf-8").replace("merge_authority_excludes_author: true", "merge_authority_excludes_author: false").replace("authorities: []", "authorities:\n    - owner"), encoding="utf-8"), {**env_base, "GITHUB_RUN_ID": "1", "CALLER_CONFIG_PATH": str(rcfg), "INPUT_PR_NUMBER": "42", "INPUT_GATE_PUBLISHER": "actions"}, json.dumps([[{"event": "labeled", "created_at": "2026-12-14T10:00:00Z", "label": {"name": "needs-codex-audit"}}]]), json.dumps([[{"event": "labeled", "created_at": "2026-12-14T10:06:30Z", "label": {"name": "needs-codex-audit"}}]]), (lambda cmts, ex: (cmts_file.write_text(json.dumps(cmts), encoding="utf-8"), rearm_log.unlink(missing_ok=True), r := subprocess.run([sys.executable, "-c", r_script], env={**r_common, **ex}, capture_output=True, text=True, check=False), (r.returncode, r.stderr, rearm_log.read_text(encoding="utf-8")))[-1]))
            self.assertTrue((rs := (_rr([ctrl_cmt, unbound_pass], {"EVENT_BASE_CHANGED": "true", "INPUT_CODEX_AUDIT_BOT_AUTHORS": "codex-audit-bot"}), _rr([c_new, c_err, c_cl], {"EVENT_BASE_CHANGED": "true"}), _rr([ctrl_cmt, unbound_pass], {"EVENT_BASE_CHANGED": "false", "INPUT_CODEX_AUDIT_BOT_AUTHORS": "codex-audit-bot", "CM_LIVE_LBLS": "needs-codex-audit", "CM_LIVE_EVS": pre_ev}), _rr([ctrl_cmt, bound_pass, unk_requeue], {"EVENT_BASE_CHANGED": "false", "INPUT_CODEX_AUDIT_BOT_AUTHORS": "codex-audit-bot", "CM_LIVE_LBLS": "needs-codex-audit", "CM_LIVE_EVS": post_ev}), _rr([ctrl_cmt, unbound_pass], {"EVENT_BASE_CHANGED": "false", "INPUT_CODEX_AUDIT_BOT_AUTHORS": "codex-audit-bot", "CM_LIVE_LBLS": "needs-codex-audit"}))) and all(x[0] == 0 for x in rs) and "--add-label needs-codex-audit" in rs[0][2] and "state=pending" in rs[1][2] and "unable to verify audit run after base change" in rs[1][2] and "--remove-label needs-codex-audit" in rs[2][2] and "--add-label needs-codex-audit" in rs[2][2] and "--remove-label needs-codex-audit" not in rs[3][2] and "--add-label needs-codex-audit" not in rs[3][2] and "--remove-label needs-codex-audit" not in rs[4][2], rs)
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
            (root / "code-mower.yml").write_text(STARTER_CFG.read_text(encoding="utf-8"), encoding="utf-8")
            for fn, txt in (
                ("ci.yml", "name: Fast CI\non:\n  pull_request:\njobs: {}\n"),
                ("backend.yml", "name: Backend CI\non:\n  pull_request:\n    branches: [main]\n    paths: ['backend/**']\njobs: {}\n"),
                ("docs-ign.yml", "name: App CI\non:\n  pull_request:\n    paths-ignore: ['docs/**']\njobs: {}\n"),
                ("rel.yml", "name: Release CI\non:\n  pull_request:\n    branches: ['release/*']\njobs: {}\n"),
                ("lbl.yml", "name: Label Only\non:\n  pull_request:\n    types: [labeled]\njobs: {}\n"),
                ("greet.yml", "name: PR Greet\non:\n  pull_request:\n    types: [opened]\njobs: {}\n"),
            ):
                (wf / fn).write_text(txt, encoding="utf-8")
            (root / "tools").mkdir()
            (root / "tools/code_mower_standalone_pin.env").write_text('CODE_MOWER_STANDALONE_REF="v2.2.0"\n', encoding="utf-8")
            entry_old_rt = next(e for e in init.render_init_plan(base_cfg, "recommended", repo_root=root).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            (root / "tools/code_mower_standalone_pin.env").write_text('CODE_MOWER_STANDALONE_REF="v2.3.0"\n', encoding="utf-8")
            # Any foreign/partial local src/code_mower/p2_gate_bridge.py fails closed even with v2.3.0 pin; explicit v2.3.0 pin (without foreign bridge) or the active repo checkout passes.
            (root / "src/code_mower").mkdir(parents=True)
            (root / "src/code_mower/p2_gate_bridge.py").write_text("def parse_p2_cap_json(raw): return None\n", encoding="utf-8")
            self.assertEqual((json.loads(entry_old_rt["p2_cap_json"])["p2_round_limit"], init._standalone_runtime_supports_conditional_ci(root), init._standalone_runtime_supports_conditional_ci(ROOT), init._ref_supports_conditional_ci("v2.2.0"), init._ref_supports_conditional_ci(_sha(1)), init._ref_supports_conditional_ci("v2.3.0")), (None, False, True, False, False, True))
            (root / "src/code_mower/p2_gate_bridge.py").unlink()
            self.assertTrue(init._standalone_runtime_supports_conditional_ci(root))
            entry = next(e for e in init.render_init_plan(base_cfg, "recommended", repo_root=root).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            p2_data = json.loads(entry["p2_cap_json"])
            self.assertEqual((p2_data["p2_round_limit"], p2_data["ci_workflows"], p2_data["conditional_ci_workflows"]), (6, [".github/workflows/ci.yml"], [{"branches": ["main"], "path": ".github/workflows/backend.yml", "paths": ["backend/**"]}, {"path": ".github/workflows/docs-ign.yml", "paths_ignore": ["docs/**"]}, {"branches": ["release/*"], "path": ".github/workflows/rel.yml"}]))
            # init.render_init_plan standalone-to-thin accepts legacy pre-v2.3.0 payloads on >= v2.3.0; incompatible thin refs and hand-edited limits fail closed.
            legacy_p2 = json.dumps({k: v for k, v in p2_data.items() if k != "conditional_ci_workflows"}, separators=(",", ":"), sort_keys=True)
            for src_entry in ({**entry, "p2_cap_json": legacy_p2}, entry_old_rt):
                (wf / "code-mower-gate.yml").write_text(init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), src_entry), encoding="utf-8")
                self.assertTrue(any(e["path"] == ".github/workflows/code-mower-gate.yml" for e in init.render_init_plan(config.load_config(root / "code-mower.yml"), "recommended", repo_root=root, reusable_gate_ref="v2.3.0").data["generated_files"]))
            for bad_ref in ("v2.2.0", _sha(1)):
                self.assertRaises(init.ConfigError, init.render_init_plan, config.load_config(root / "code-mower.yml"), "recommended", repo_root=root, reusable_gate_ref=bad_ref)
            (wf / "code-mower-gate.yml").write_text(init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), {**entry, "p2_cap_json": legacy_p2.replace('"p2_round_limit":6', '"p2_round_limit":9')}), encoding="utf-8")
            self.assertRaises(init.ConfigError, init.render_init_plan, config.load_config(root / "code-mower.yml"), "recommended", repo_root=root, reusable_gate_ref="v2.3.0")
            # Incomplete discovery emits ci_discovery_incomplete: true AND p2_round_limit: null (fail-closed even on pre-v2.3.0 runtimes) and migrates cleanly.
            (wf / "bad-glob.yml").write_text("name: Bad\non:\n  pull_request:\n    paths: ['src/[a-z]*.py']\njobs: {}\n", encoding="utf-8")
            inc_entry = next(e for e in init.render_init_plan(base_cfg, "recommended", repo_root=root).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            inc_p2 = json.loads(inc_entry["p2_cap_json"])
            self.assertTrue(inc_p2.get("ci_discovery_incomplete") is True and inc_p2["p2_round_limit"] is None and inc_p2["ci_workflows"] == [".github/workflows/ci.yml"])
            for src_p2 in (inc_entry["p2_cap_json"], legacy_p2):
                (wf / "code-mower-gate.yml").write_text(init._render_workflow_template(GATE_TMPL.read_text(encoding="utf-8"), {**inc_entry, "p2_cap_json": src_p2}), encoding="utf-8")
                self.assertTrue(any(e["path"] == ".github/workflows/code-mower-gate.yml" for e in init.render_init_plan({**base_cfg, "audit": {**base_cfg["audit"], "p2_round_limit": None}}, "recommended", repo_root=root, reusable_gate_ref="v1.15.0").data["generated_files"]))
            # Unsupported/malformed sole workflow, padded pattern, broken YAML, or push-only fails closed (omits ci_workflows; never emits []).
            for bad_name, bad_txt in (
                ("bad-glob.yml", "name: Bad Glob\non:\n  pull_request:\n    paths: ['src/[a-z]*.py']\njobs: {}\n"),
                ("bad-pad.yml", "name: Bad Pad\non:\n  pull_request:\n    paths: [' docs/**']\njobs: {}\n"),
                ("bad-key.yml", "name: Bad Key\non:\n  pull_request:\n    unknown_key: true\njobs: {}\n"),
                ("bad-types.yml", "name: Bad Types\non:\n  pull_request:\n    types: [synchronize]\n    paths: ['src/**']\njobs: {}\n"),
                ("broken.yml", "name: [unclosed\n"),
                ("push-only.yml", "name: Push CI\non:\n  push:\n    branches: [main]\njobs: {}\n"),
            ):
                with tempfile.TemporaryDirectory() as btmp:
                    broot = Path(btmp)
                    (broot / ".github/workflows").mkdir(parents=True)
                    (broot / ".github/workflows" / bad_name).write_text(bad_txt, encoding="utf-8")
                    bp2 = json.loads(next(e for e in init.render_init_plan(base_cfg, "recommended", repo_root=broot).data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")["p2_cap_json"])
                    self.assertTrue("ci_workflows" not in bp2 and "conditional_ci_workflows" not in bp2 and (bp2.get("ci_discovery_incomplete") is True if bad_name != "push-only.yml" else "ci_discovery_incomplete" not in bp2), (bad_name, bp2))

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
        trust = lambda _ln, a, _b, _cid, _s: a in {"codex-audit-bot", "claude-audit-bot"}  # noqa: E731
        cond_cfg = p2_gate_bridge.p2_cap_json_from_config(base_cfg, owner_decision_label="owner-decision", ci_workflows=(".github/workflows/ci.yml",), conditional_ci_workflows=cond_be)
        inc_cfg = p2_gate_bridge.p2_cap_json_from_config(base_cfg, owner_decision_label="owner-decision", ci_workflows=(".github/workflows/ci.yml",), ci_discovery_incomplete=True)
        ev_kw: dict[str, object] = dict(repo=REPO, pr_number=42, head_sha=head, lanes=LANES, required_lanes=LANES, comments=comments6, labels={"claude-audit-done"}, trusted_comment_author=trust, p2_cap_json=cond_cfg, compare_heads=lambda _r, p, c: diffs6.get((p, c)), post_pr_comment=lambda *_a: 1, pr_base_ref="main", pr_base_sha=_sha(1))
        with mock.patch.object(p2_gate_bridge, "_runner_with_token", return_value=_mk_runner([fast_run], [fast_chk], pr_files=[{"filename": "frontend/app.tsx"}])):
            dec_blk = p2_gate_bridge.evaluate_and_graduate_from_gate(**ev_kw, io=_FakeIO(open_issue=None, next_issue=960), pr_changed_files=("backend/api.py",))  # type: ignore[arg-type]
            dec_trunc = p2_gate_bridge.evaluate_and_graduate_from_gate(**ev_kw, io=_FakeIO(open_issue=None, next_issue=961), fetch_pr_files=lambda _r, _p: None)  # type: ignore[arg-type]
            dec_skip = p2_gate_bridge.evaluate_and_graduate_from_gate(**ev_kw, io=_FakeIO(open_issue=None, next_issue=962), pr_changed_files=("frontend/app.tsx",))  # type: ignore[arg-type]
            dec_inc = p2_gate_bridge.evaluate_and_graduate_from_gate(**{**ev_kw, "p2_cap_json": inc_cfg}, io=_FakeIO(open_issue=None, next_issue=964), pr_changed_files=("frontend/app.tsx",))  # type: ignore[arg-type]
        def _hist_missing_runner(cmd: Sequence[str], s: str | None, t: float) -> subprocess.CompletedProcess[str]:
            ep = cmd[-1]
            if "/actions/runs" in ep and f"head_sha={_sha(3)}" in ep:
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

if __name__ == "__main__":
    unittest.main()
