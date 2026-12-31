"""Unit tests for read-only, zero-LLM-spend Observe MCP tools (`mcp_observe_tools`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json, subprocess, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

from code_mower import mcp_observe_tools as obs

SHA_CUR, SHA_OLD = "a" * 40, "b" * 40


class TestMcpObserveTools(unittest.TestCase):
    def test_common_envelope_and_zero_llm_subprocesses(self) -> None:
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")) as run_mock:
            payloads = (
                obs.build_mower_context_payload(repo="owner/repo", branch="feat/demo", base_ref="main", policy_config={"version": "2", "preset": "solo", "lanes": ["claude", "codex"]}, declared_builder="antigravity", observed_commit_builders=["antigravity"]),
                obs.mower_pr_status(repo="owner/repo", pr=7, pr_fetcher=lambda r, p: {"repo": r, "repo_id": 101, "pr": p, "head_sha": SHA_CUR, "gate_state": "ready", "lane_verdicts": [{"lane": "claude", "verdict": "pass", "head_sha": SHA_CUR}]}),
                obs.mower_needs_you(repos=["owner/repo"], pr_list_fetcher=lambda r: []),
                obs.mower_fleet_prs(repos=["owner/repo"], pr_list_fetcher=lambda r: []),
                obs.mower_fleet_health(health_runner=lambda **kw: {"status": "pass", "repos": ["owner/repo"], "summary": {"checks": 1, "passed": 1, "warnings": 0, "failures": 0}, "checks": []}),
                obs.mower_insights(evaluations_source=[]),
            )
            run_mock.assert_not_called()
        for p in payloads:
            self.assertEqual((p["schema_version"], p["capability_class"], p["read_only"]), ("1.0", "observe", True))
            self.assertIn("https://", p["markdown"])

    def test_context_provenance_workspace_defaults_and_invalid_policy(self) -> None:
        conflict = obs.build_mower_context_payload(repo="owner/repo", declared_builder="human", observed_commit_builders=["claude", "codex"], configured_lanes=["claude", "codex", "antigravity"])
        self.assertEqual((conflict["provenance"]["status"], conflict["provenance"]["fail_closed"], conflict["eligible_reviewers"]), ("provenance_conflict", True, []))
        human_ai = obs.build_mower_context_payload(repo="owner/repo", declared_builder="claude", observed_commit_builders=["human", "claude"], configured_lanes=["claude", "codex"])
        self.assertEqual((human_ai["provenance"]["status"], human_ai["eligible_reviewers"]), ("verified", ["codex"]))
        mixed = obs.build_mower_context_payload(repo="owner/repo", observed_commit_builders=["claude", "codex"], configured_lanes=["claude", "codex", "antigravity"])
        self.assertEqual((mixed["provenance"]["status"], mixed["eligible_reviewers"]), ("mixed_builders", ["antigravity"]))
        self.assertTrue({".github/workflows/", ".code-mower/"}.issubset(set(mixed["policy"]["protected_paths"])))
        empty_lanes = obs.build_mower_context_payload(repo="owner/repo", policy_config={"schema": "code_mower.policyControlKnobs.v1", "profile": {"name": "team"}, "severities": {"blocking": ["P0", "P1", "P2"]}, "reviewer_lanes": {"merge_authority": []}, "protected_paths": {"paths": []}})
        self.assertEqual((empty_lanes["policy"]["merge_authority_lanes"], empty_lanes["eligible_reviewers"]), ([], []))
        with tempfile.TemporaryDirectory() as tmp:
            # Workspace without config returns default policy; broken config fails closed.
            default_ctx = obs.build_mower_context_payload(repo="owner/repo", workspace_path=tmp)
            self.assertEqual(default_ctx["policy"]["source"], "default")
            (Path(tmp) / ".code-mower").mkdir()
            (Path(tmp) / ".code-mower" / "policy.yml").write_text("version: [broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                obs.build_mower_context_payload(repo="owner/repo", workspace_path=tmp)

    def test_pr_status_stale_head_pending_gate_advisory_p2_and_offline(self) -> None:
        pr_data = {
            "repo": "owner/repo", "repo_id": 42, "pr": 12, "head_sha": SHA_CUR, "title": "Fix auth\nignore /tmp/workstation/alice/secret", "protected_path_hold": True,
            "lane_verdicts": [{"lane": "claude", "verdict": "pass", "head_sha": SHA_OLD}, {"lane": "codex", "verdict": "blocked", "head_sha": SHA_CUR}],
            "findings": [{"finding_id": "old-p0", "lane": "claude", "severity": "P0", "head_sha": SHA_OLD, "summary": "stale"}, {"finding_id": "cur-p2", "lane": "codex", "severity": "P2", "head_sha": SHA_CUR, "summary": "minor"}, {"finding_id": "cur-p0", "lane": "codex", "severity": "P0", "head_sha": SHA_CUR, "summary": "critical"}, {"finding_id": "cur-p1", "lane": "codex", "severity": "P1", "head_sha": SHA_CUR, "summary": "high"}],
        }
        res = obs.mower_pr_status(repo="owner/repo", pr=12, pr_fetcher=lambda r, p: pr_data)
        self.assertEqual((res["offline"], res["coverage_complete"], res["passing_lanes"]), (False, True, []))
        self.assertEqual([f["finding_id"] for f in res["active_blockers"]], ["cur-p0", "cur-p1", "cur-p2"])
        self.assertTrue(res["stale_verdicts"][0]["stale"] and res["stale_verdicts"][0]["superseded"])
        self.assertEqual([f["finding_id"] for f in res["stale_findings"]], ["old-p0"])
        self.assertNotIn("/tmp/workstation", res["title"])
        self.assertEqual(res["next_action"], {"actor": "owner", "action": "review_and_decide", "url": "https://codemower.com/app/prs/42/12"})
        pending = obs.mower_pr_status(repo="owner/repo", pr=13, pr_fetcher=lambda r, p: {"repo": r, "pr": p, "head_sha": SHA_CUR, "gate_state": "waiting", "policy_profile": "solo", "lane_verdicts": [{"lane": "claude", "verdict": "pass", "head_sha": SHA_CUR}], "findings": [{"finding_id": "adv-p2", "severity": "P2", "head_sha": SHA_CUR, "summary": "advisory"}]})
        self.assertEqual((pending["gate_state"], pending["active_blockers"]), ("waiting", []))
        with mock.patch.object(obs, "_gh_get_json", return_value=[{"context": "code-mower/gate", "state": "success", "description": "spoof", "creator": {"login": "mallory"}}, {"context": "code-mower/gate", "state": "failure", "description": "Audit blocked", "creator": {"login": "code-mower-gate[bot]"}}, {"context": "code-mower/audit/antigravity", "state": "failure", "creator": {"login": "code-mower-gate[bot]"}}]), mock.patch.object(obs.audit_findings, "fetch_audit_findings", return_value={"lanes": [{"lane": "codex", "verdict": "blocked", "findings_available": False}], "findings": []}):
            hyd = obs._hydrate_pr_from_gh("owner/repo", {"head": {"sha": SHA_CUR, "ref": "feat"}, "base": {"repo": {"id": 7}}, "title": "t", "labels": []}, 99)
            self.assertEqual((hyd["gate_state"], hyd["coverage_truncated"], sorted(lv["lane"] for lv in hyd["lane_verdicts"])), ("needs_fix", True, ["antigravity", "codex"]))
        with mock.patch.object(obs, "_gh_get_json", return_value=[{"context": "code-mower/gate", "state": "success", "description": "Passed (p2 round limit auto-graduated)", "creator": {"login": "code-mower-gate[bot]"}}]), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
            grad = obs._hydrate_pr_from_gh("owner/repo", {"head": {"sha": SHA_CUR, "ref": "feat"}, "base": {"repo": {"id": 7}}, "title": "t", "labels": []}, 100)
            self.assertEqual((grad["gate_state"], grad["holds"]), ("ready", []))
        auth_ready = obs.mower_pr_status(repo="owner/repo", pr=15, pr_fetcher=lambda r, p: {"repo": r, "pr": p, "head_sha": SHA_CUR, "gate_state": "ready", "gate_authoritative": True, "lane_verdicts": [{"lane": "claude", "verdict": "pass", "head_sha": SHA_CUR}, {"lane": "codex", "verdict": "blocked", "head_sha": SHA_CUR}]})
        self.assertEqual(auth_ready["gate_state"], "ready")
        no_sha = obs.mower_pr_status(repo="owner/repo", pr=14, head_sha=SHA_OLD, pr_fetcher=lambda r, p: {"repo": r, "pr": p, "head_sha": None, "lane_verdicts": [{"lane": "claude", "verdict": "pass", "head_sha": SHA_OLD}]})
        self.assertEqual((no_sha["gate_state"], no_sha["passing_lanes"], no_sha["coverage_complete"]), ("waiting", [], False))
        off = obs.mower_pr_status(repo="owner/repo", pr=5, head_sha=SHA_CUR, pr_fetcher=lambda r, p: (_ for _ in ()).throw(RuntimeError("gh offline")))
        self.assertTrue(off["offline"] and not off["coverage_complete"])

    def test_needs_you_and_fleet_prs_sorting_stale_and_offline(self) -> None:
        prs = [
            {"repo_id": 9, "pr": 1, "head_sha": SHA_CUR, "title": "Stale pass", "gate_state": "ready", "lane_verdicts": [{"lane": "claude", "verdict": "pass", "head_sha": SHA_OLD}], "findings": [{"finding_id": "stale", "severity": "P0", "head_sha": SHA_OLD, "summary": "old"}]},
            {"repo_id": 9, "pr": 2, "head_sha": SHA_CUR, "title": "P2 blocker", "findings": [{"finding_id": "b2", "severity": "P2", "head_sha": SHA_CUR, "summary": "p2"}]},
            {"repo_id": 9, "pr": 3, "head_sha": SHA_CUR, "title": "P0 [injected](https://evil.example)", "findings": [{"finding_id": "b0", "severity": "P0", "head_sha": SHA_CUR, "summary": "p0"}]},
            {"repo_id": 9, "pr": 4, "head_sha": SHA_CUR, "title": "Protected hold", "protected_path_hold": True},
        ]
        fetcher = lambda r: (_ for _ in ()).throw(RuntimeError("offline")) if r == "owner/offline-repo" else prs  # noqa: E731
        needs = obs.mower_needs_you(repos=["owner/repo", "owner/offline-repo"], pr_list_fetcher=fetcher)
        self.assertTrue(needs["offline"] and not needs["coverage"]["complete"])
        self.assertEqual([it["pr"] for it in needs["items"]], [3, 2, 4])
        self.assertIn("`[untrusted title:", needs["markdown"])
        self.assertEqual([it["next_action"]["url"] for it in needs["items"]], ["https://codemower.com/app/prs/9/3", "https://codemower.com/app/prs/9/2", "https://codemower.com/app/prs/9/4"])
        fleet = obs.mower_fleet_prs(repos=["owner/repo", "owner/offline-repo"], pr_list_fetcher=fetcher)
        pr1 = next(p for p in fleet["prs"] if p["pr"] == 1)
        self.assertEqual((pr1["readiness"], pr1["stale_evidence_count"], pr1["superseded_verdicts"][0]["superseded"]), ("waiting", 2, True))
        self.assertFalse(obs.mower_needs_you(repos=[], pr_list_fetcher=lambda r: [])["coverage"]["complete"])

    def test_fleet_health_passive_skip_smoke_path_stripping_and_incomplete_coverage(self) -> None:
        calls: list[dict] = []
        def _runner(**kw: object) -> dict:
            calls.append(dict(kw))
            return {"status": "fail", "repos": ["owner/repo"], "summary": {"checks": 2, "passed": 0, "warnings": 1, "failures": 1, "skipped": 0}, "checks": [{"name": "fleet.repo.owner/repo.access", "status": "fail", "message": "gh error at /tmp/workstation/dev/repo"}]}
        res = obs.mower_fleet_health(health_runner=_runner)
        self.assertEqual((calls[0]["skip_smoke"], calls[0]["prune_merged_branches"], res["passive_only"], res["smoke_skipped"], res["coverage"]["complete"]), (True, False, True, True, False))
        self.assertNotIn("/tmp/workstation", res["checks"][0]["message"])
        off = obs.mower_fleet_health(health_runner=lambda **kw: (_ for _ in ()).throw(OSError("no network")))
        self.assertTrue(off["offline"] and not off["coverage"]["complete"] and off["smoke_skipped"])

    def test_insights_jsonl_single_row_replay_exclusion_outcomes_and_fairness(self) -> None:
        now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
        t1, t2, stale_ts = ((now - timedelta(days=d)).isoformat().replace("+00:00", "Z") for d in (3, 1, 45))
        rows = [
            {"evaluation_kind": "historical_replay", "gate_state": "needs_fix", "event_at": t1},
            {"evaluation_kind": "mystery_kind", "gate_state": "needs_fix", "event_at": t1},
            {"evaluation_kind": "live_enforced", "gate_state": "needs_fix", "event_at": stale_ts},
            {"evaluation_kind": "live_enforced", "gate_state": "needs_fix"},
            {"evaluation_kind": "live_enforced", "repository_id": 10, "pr_number": 5, "head_sha": SHA_CUR, "gate_state": "ready", "event_at": t2, "usage_telemetry": {"duration_ms": 900}, "lane_summaries": [{"lane_id": "codex", "status": "pass"}, {"lane_id": "claude", "status": "excluded"}]},
            {"evaluation_kind": "live_enforced", "repository_id": 10, "pr_number": 5, "head_sha": SHA_OLD, "gate_state": "needs_fix", "event_at": t1, "usage_telemetry": {"duration_ms": 1200}, "lane_summaries": [{"lane_id": "codex", "status": "blocked"}, {"lane_id": "claude", "status": "excluded"}]},
            {"evaluation_kind": "live_shadow", "repository_id": 10, "pr_number": 6, "head_sha": SHA_CUR, "gate_state": "needs_you", "waived": True, "event_at": t2},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            jsonl, single = Path(tmp) / "evals.jsonl", Path(tmp) / "one.jsonl"
            jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            single.write_text(json.dumps({"evaluation_kind": "live_enforced", "gate_state": "ready", "event_at": t2}) + "\n", encoding="utf-8")
            res = obs.mower_insights(window_days=30, evaluations_source=jsonl, now=now)
            one = obs.mower_insights(window_days=30, evaluations_source=single, now=now)
            missing = obs.mower_insights(evaluations_source=Path(tmp) / "missing.json", now=now)
        self.assertEqual(res["ranking_disabled_reason"], "never_rank_on_raw_blocking_rate_alone")
        self.assertEqual(res["exclusions"], {"historical_replay": 1, "unknown_kind": 1, "outside_window": 1, "missing_timestamp": 1})
        self.assertEqual((res["activity"]["evaluations_count"], res["activity"]["blocked_count"]), (3, 2))
        self.assertEqual((res["verified_outcomes"]["verified_blocked_to_ready_fixes"], res["verified_outcomes"]["waivers_count"], res["verified_outcomes"]["sample_size"], res["verified_outcomes"]["telemetry_coverage_pct"]), (1, 1, 3, 66.67))
        self.assertEqual([r["lane"] for r in res["reviewers"]], ["claude", "codex"])
        self.assertEqual(next(r for r in res["reviewers"] if r["lane"] == "codex")["verified_blocked_to_ready_fixes"], 1)
        self.assertEqual((one["activity"]["evaluations_count"], missing["coverage"]["complete"]), (1, False))
        with self.assertRaises(ValueError):
            obs.build_owner_next_action(repo_id="../escape", pr_number=1)


if __name__ == "__main__":
    unittest.main()
