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

    def test_reject_workflow_identities_as_authoritative_gate_creators(self) -> None:
        pr_obj = {"head": {"sha": SHA_CUR, "ref": "feat"}, "base": {"repo": {"id": 7}}, "title": "t", "labels": []}

        def _gh_wf_only(endpoint: str) -> object:
            if endpoint.endswith("/statuses?per_page=100"):
                return [
                    {"context": "code-mower/gate", "state": "success", "description": "Passed", "creator": {"login": "github-actions[bot]"}},
                    {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "github-actions[bot]"}},
                ]
            return {"check_runs": [
                {"id": 1, "name": "code-mower/audit/claude", "status": "completed", "conclusion": "success", "head_sha": SHA_CUR, "app": {"slug": "github-actions"}, "output": {"title": "PR #21 claude audit - pass"}},
                {"id": 2, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "success", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "creator": {"login": "github-actions[bot]"}, "output": {"title": "PR #21 codex audit - pass"}},
            ]}

        with mock.patch.object(obs, "_gh_get_json", side_effect=_gh_wf_only), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
            hyd = obs._hydrate_pr_from_gh("owner/repo", pr_obj, 21)
        self.assertEqual((hyd["gate_authoritative"], hyd["gate_state"], hyd["lane_verdicts"], hyd["coverage_truncated"]), (False, "waiting", [], True))

        def _gh_wf_spoof_over_cloud(endpoint: str) -> object:
            if endpoint.endswith("/statuses?per_page=100"):
                return [
                    {"context": "code-mower/gate", "state": "success", "description": "Spoofed pass", "creator": {"login": "github-actions[bot]"}},
                    {"context": "code-mower/gate", "state": "failure", "description": "Audit blocked", "creator": {"login": "code-mower-gate[bot]"}},
                ]
            return {"check_runs": []}

        with mock.patch.object(obs, "_gh_get_json", side_effect=_gh_wf_spoof_over_cloud), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
            hyd2 = obs._hydrate_pr_from_gh("owner/repo", pr_obj, 21)
        self.assertEqual((hyd2["gate_authoritative"], hyd2["gate_state"]), (True, "needs_fix"))

    def test_preserve_truncation_metadata_for_cached_findings(self) -> None:
        base_pr = lambda r, p: {"repo": r, "repo_id": 11, "pr": p, "head_sha": SHA_CUR, "lane_verdicts": []}  # noqa: E731
        f1 = {"finding_id": "codex:1", "severity": "P1", "summary": "bug 1", "file": "src/a.py"}
        f2 = {"finding_id": "codex:2", "severity": "P2", "summary": "bug 2", "file": "src/b.py"}

        def _cache_truncated(_repo: str, _pr: int, _sha: str, lane: str, **_kw: object) -> dict:
            if lane == "codex":
                return {"found": True, "verdict": "BLOCKED", "finding_count": 5, "findings_truncated": True, "findings": [f1, f2]}
            return {"found": False}

        with mock.patch.object(obs.mcp_server, "audit_verdict_get", side_effect=_cache_truncated):
            res = obs.mower_pr_status(repo="owner/repo", pr=30, pr_fetcher=base_pr, cache_root="/tmp/cache")
        self.assertEqual((res["coverage_complete"], res["coverage"], res["gate_state"]), (False, {"complete": False, "reason": "truncated"}, "needs_fix"))
        self.assertEqual([b["finding_id"] for b in res["active_blockers"]], ["codex:1", "codex:2"])
        self.assertEqual((res["lane_verdicts"][0]["findings_truncated"], res["lane_verdicts"][0]["finding_count"]), (True, 5))

        def _cache_count_mismatch(_repo: str, _pr: int, _sha: str, lane: str, **_kw: object) -> dict:
            if lane == "codex":
                return {"found": True, "verdict": "BLOCKED", "finding_count": 3, "findings_truncated": False, "findings": [f1]}
            if lane == "claude":
                return {"found": True, "verdict": "PASS", "finding_count": 0, "findings_truncated": False, "findings": []}
            return {"found": False}

        with mock.patch.object(obs.mcp_server, "audit_verdict_get", side_effect=_cache_count_mismatch):
            res2 = obs.mower_pr_status(repo="owner/repo", pr=31, pr_fetcher=base_pr, cache_root="/tmp/cache")
        self.assertFalse(res2["coverage_complete"])
        by_lane = {lv["lane"]: lv for lv in res2["lane_verdicts"]}
        self.assertEqual((by_lane["codex"]["findings_truncated"], by_lane["codex"]["finding_count"], by_lane["claude"]["findings_truncated"]), (True, 3, False))

        with mock.patch.object(obs.mcp_server, "audit_verdict_get", side_effect=lambda *a, **kw: {"found": True, "verdict": "BLOCKED", "finding_count": 0, "findings_truncated": False, "findings": []} if a[3] == "codex" else {"found": False}):
            res3 = obs.mower_pr_status(repo="owner/repo", pr=32, pr_fetcher=base_pr, cache_root="/tmp/cache")
        self.assertFalse(res3["coverage_complete"])
        self.assertTrue(res3["lane_verdicts"][0]["findings_truncated"])

        with mock.patch.object(obs.mcp_server, "audit_verdict_get", side_effect=obs.mcp_server.VerdictLookupError("INVALID_ARTIFACT", "corrupt")):
            res4 = obs.mower_pr_status(repo="owner/repo", pr=33, pr_fetcher=base_pr, cache_root="/tmp/cache")
        self.assertEqual((res4["coverage_complete"], res4["coverage"]["reason"]), (False, "truncated"))

        with mock.patch.object(obs.mcp_server, "audit_verdict_get", side_effect=obs.mcp_server.VerdictLookupError("PATH_TRAVERSAL", "bad path")):
            with self.assertRaises(obs.mcp_server.VerdictLookupError):
                obs.mower_pr_status(repo="owner/repo", pr=34, pr_fetcher=base_pr, cache_root="/tmp/cache")

    def test_check_run_requires_exact_head_sha_validation(self) -> None:
        base_cr = {"id": 10, "name": "code-mower/audit/claude", "status": "completed", "conclusion": "success", "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #40 claude audit - pass"}}
        self.assertFalse(obs._check_run_matches_pr(base_cr, 40, SHA_CUR))
        self.assertFalse(obs._check_run_matches_pr({**base_cr, "head_sha": None}, 40, SHA_CUR))
        self.assertFalse(obs._check_run_matches_pr({**base_cr, "head_sha": "not-a-sha"}, 40, SHA_CUR))
        self.assertFalse(obs._check_run_matches_pr({**base_cr, "head_sha": SHA_OLD}, 40, SHA_CUR))
        self.assertFalse(obs._check_run_matches_pr({**base_cr, "head_sha": SHA_CUR, "pull_requests": [{"number": 40, "head": {"sha": SHA_OLD}}]}, 40, SHA_CUR))
        self.assertTrue(obs._check_run_matches_pr({**base_cr, "head_sha": SHA_CUR, "pull_requests": [{"number": 40, "head": {"sha": SHA_CUR}}]}, 40, SHA_CUR))

        def _gh_missing_sha(endpoint: str) -> object:
            if endpoint.endswith("/statuses?per_page=100"):
                return []
            return {"check_runs": [base_cr, {**base_cr, "id": 11, "name": "code-mower/audit/codex", "head_sha": SHA_OLD, "output": {"title": "PR #40 codex audit - pass"}}]}

        with mock.patch.object(obs, "_gh_get_json", side_effect=_gh_missing_sha), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
            hyd = obs._hydrate_pr_from_gh("owner/repo", {"head": {"sha": SHA_CUR, "ref": "f"}, "base": {"repo": {"id": 5}}, "title": "t", "labels": []}, 40)
        self.assertEqual(hyd["lane_verdicts"], [])

    def test_current_cloud_gate_failures_override_cached_verdicts(self) -> None:
        table = "### Findings\n\n| ID | Severity | File | Line | Title |\n| --- | --- | --- | --- | --- |\n| codex:live1 | P1 | `src/gate.py` | 42 | Live cloud gate failure |"

        def _gh_cloud_fail(endpoint: str) -> object:
            if endpoint.endswith("/statuses?per_page=100"):
                return [{"context": "code-mower/gate", "state": "failure", "description": "Audit blocked", "creator": {"login": "code-mower-gate[bot]"}}]
            return {"check_runs": [
                {"id": 20, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "failure", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #50 codex audit - blocked", "summary": "PR #50 codex audit - blocked. Findings: 1. Digest: " + "0" * 64, "text": table}},
                {"id": 21, "name": "code-mower/audit/claude", "status": "in_progress", "conclusion": None, "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #50 claude audit - pending"}},
            ]}

        cached_af = {"lanes": [{"lane": "codex", "verdict": "PASS", "findings_available": True, "findings_truncated": False}, {"lane": "claude", "verdict": "PASS", "findings_available": True, "findings_truncated": False}], "findings": []}
        pr_obj = {"head": {"sha": SHA_CUR, "ref": "feat"}, "base": {"repo": {"id": 8}}, "title": "Live fail", "labels": []}
        with mock.patch.object(obs, "_gh_get_json", side_effect=_gh_cloud_fail), mock.patch.object(obs.audit_findings, "fetch_audit_findings", return_value=cached_af), mock.patch.object(obs.mcp_server, "audit_verdict_get", side_effect=lambda _r, _p, _s, ln, **_kw: {"found": True, "verdict": "PASS", "findings": [], "finding_count": 0, "findings_truncated": False} if ln in {"codex", "claude"} else {"found": False}):
            st = obs.mower_pr_status(repo="owner/repo", pr=50, pr_fetcher=lambda r, p: obs._hydrate_pr_from_gh(r, pr_obj, p, cache_root="/tmp/c"), cache_root="/tmp/c")
        self.assertEqual((st["gate_state"], st["passing_lanes"], st["blocking_lanes"], st["coverage_complete"]), ("needs_fix", [], ["codex"], True))
        self.assertEqual([(b["finding_id"], b["severity"], b["file"]) for b in st["active_blockers"]], [("codex:live1", "P1", "src/gate.py")])
        self.assertEqual({lv["lane"]: lv["verdict"] for lv in st["lane_verdicts"]}, {"codex": "blocked", "claude": "pending"})

        def _gh_status_fail(endpoint: str) -> object:
            if endpoint.endswith("/statuses?per_page=100"):
                return [{"context": "code-mower/audit/codex", "state": "failure", "creator": {"login": "code-mower-gate[bot]"}}]
            return {"check_runs": []}

        with mock.patch.object(obs, "_gh_get_json", side_effect=_gh_status_fail), mock.patch.object(obs.audit_findings, "fetch_audit_findings", return_value=cached_af):
            hyd = obs._hydrate_pr_from_gh("owner/repo", pr_obj, 50)
        self.assertEqual(({lv["lane"]: lv["verdict"] for lv in hyd["lane_verdicts"]}["codex"], hyd["coverage_truncated"]), ("blocked", True))

    def test_cloud_gate_blocking_findings_surface_in_owner_queue(self) -> None:
        table_full = "### Findings\n\n| ID | Severity | File | Line | Title | Fix Hint |\n| --- | --- | --- | --- | --- | --- |\n| codex:f2 | P2 | `src/b.py` | 20 | Minor bug | Fix B |\n| codex:f1 | P1 | `src/a.py` | 10 | Major bug | Fix A |\n| codex:f3 | P3 | `src/c.py` | 30 | Nit | - |"
        table_trunc = "### Findings\n\n| ID | Severity | File | Line | Title |\n| --- | --- | --- | --- | --- |\n| codex:t1 | P0 | `src/x.py` | 5 | Critical |\n\nShowing 1 of 4 findings (truncated)."

        def _run_hydrate(pr_num: int, gate_state_gh: str, cr: dict) -> dict:
            def _gh(endpoint: str) -> object:
                if endpoint.endswith("/statuses?per_page=100"):
                    return [{"context": "code-mower/gate", "state": gate_state_gh, "description": "Audit blocked" if gate_state_gh == "failure" else "Passed", "creator": {"login": "code-mower-gate[bot]"}}]
                return {"check_runs": [cr]}
            with mock.patch.object(obs, "_gh_get_json", side_effect=_gh), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
                return obs._hydrate_pr_from_gh("owner/repo", {"head": {"sha": SHA_CUR, "ref": "f"}, "base": {"repo": {"id": 9}}, "title": f"PR {pr_num}", "labels": []}, pr_num)

        pr_full = _run_hydrate(60, "failure", {"id": 1, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "failure", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #60 codex audit - blocked", "summary": "PR #60 codex audit - blocked. Findings: 3. Digest: " + "0" * 64, "text": table_full}})
        pr_trunc = _run_hydrate(61, "failure", {"id": 2, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "failure", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #61 codex audit - blocked", "summary": "PR #61 codex audit - blocked. Findings: 4. Digest: " + "0" * 64, "text": table_trunc}})
        pr_no_text = _run_hydrate(62, "failure", {"id": 3, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "timed_out", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #62 codex audit - blocked", "summary": "Timed out"}})
        pr_waived = _run_hydrate(63, "success", {"id": 4, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "failure", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #63 codex audit - blocked", "summary": "PR #63 codex audit - blocked. Findings: 3. Digest: " + "0" * 64, "text": table_full}})

        self.assertFalse(pr_full["coverage_truncated"])
        self.assertTrue(pr_trunc["coverage_truncated"] and pr_no_text["coverage_truncated"])
        needs_full = obs.mower_needs_you(repos=["owner/repo"], pr_list_fetcher=lambda _r: [pr_full, pr_waived])
        self.assertEqual((needs_full["coverage"]["complete"], [it["pr"] for it in needs_full["items"]]), (True, [60]))
        self.assertEqual((needs_full["items"][0]["highest_blocker_severity"], [b["finding_id"] for b in needs_full["items"][0]["active_blockers"]]), ("P1", ["codex:f1", "codex:f2"]))

        needs_all = obs.mower_needs_you(repos=["owner/repo"], pr_list_fetcher=lambda _r: [pr_full, pr_trunc, pr_no_text, pr_waived])
        self.assertEqual((needs_all["coverage"]["complete"], [it["pr"] for it in needs_all["items"]]), (False, [61, 60, 62]))
        self.assertEqual(needs_all["items"][0]["highest_blocker_severity"], "P0")
        self.assertIn("[blocked]", needs_all["markdown"])

    def test_preflight_hardening_finding_ids_identities_reruns_shared_head_and_cache(self) -> None:
        # 1. Real 20-hex Cloud Gate finding IDs stay unredacted and distinct even with same summary; hosted bot slugs accepted; distinct product lanes preserved.
        fid1, fid2 = "codex:95ee771037a105013aa6", "codex:3a82f96f5efc802ec77c"
        table = f"### Findings\n\n| ID | Severity | File | Line | Title |\n| --- | --- | --- | --- | --- |\n| {fid1} | P2 | `src/a.py` | 10 | Same summary |\n| {fid2} | P2 | `src/b.py` | 20 | Same summary |"
        summary_with_ref = f"PR #70 codex audit - blocked. Findings: 2. Digest: {'0' * 64}\n\nFollow-up to PR #1693 and PR #1708."
        pr_obj = {"head": {"sha": SHA_CUR, "ref": "f"}, "base": {"repo": {"id": 9}}, "title": "Hardening", "labels": []}

        def _gh_hardened(endpoint: str) -> object:
            if endpoint.endswith("/statuses?per_page=100"):
                return [{"context": "code-mower/gate", "state": "failure", "description": "Audit blocked", "creator": {"login": "code-mower-cloud-gate[bot]"}}]
            if endpoint.endswith("/check-runs?per_page=100"):
                return {"check_runs": [
                    {"id": 100, "name": "code-mower/audit/claude", "status": "completed", "conclusion": "success", "completed_at": "2026-12-31T12:00:00Z", "head_sha": SHA_CUR, "app": {"slug": "code-mower-app"}, "output": {"title": "PR #70 claude audit - pass"}},
                    {"id": 200, "name": "code-mower/audit/claude", "status": "queued", "conclusion": None, "started_at": None, "completed_at": None, "head_sha": SHA_CUR, "app": {"slug": "code-mower-app"}, "output": {"title": "PR #70 claude audit - pending"}},
                    {"id": 150, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "success", "head_sha": SHA_CUR, "app": {"slug": "code-mower-cloud-gate"}, "output": {"title": "PR #999 codex audit - pass"}},
                    {"id": 160, "name": "code-mower/audit/grok-bot", "status": "completed", "conclusion": "failure", "head_sha": SHA_CUR, "app": {"slug": "code-mower-cloud-gate"}, "output": {"title": "PR #70 grok-bot audit - blocked", "summary": "Blocked"}},
                    {"id": 161, "name": "code-mower/audit/cursor", "status": "completed", "conclusion": "success", "head_sha": SHA_CUR, "app": {"slug": "code-mower-cloud-gate"}, "output": {"title": "PR #70 cursor audit - pass"}},
                ]}
            if "check_name=code-mower%2Faudit%2Fcodex&filter=all" in endpoint:
                return {"check_runs": [
                    {"id": 140, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "failure", "head_sha": SHA_CUR, "app": {"slug": "code-mower-cloud-gate"}, "output": {"title": "PR #70 codex audit - blocked", "summary": summary_with_ref, "text": table}},
                ]}
            return {"check_runs": []}

        af_local = {
            "lanes": [
                {"lane": "claude", "verdict": "BLOCKED", "finding_count": 1, "findings_available": True, "findings_truncated": False},
                {"lane": "grok-bot", "verdict": "BLOCKED", "finding_count": 1, "findings_available": True, "findings_truncated": False},
                {"lane": "gemini", "verdict": "BLOCKED", "finding_count": 3, "findings_available": True, "findings_truncated": True},
            ],
            "findings": [
                {"lane": "claude", "finding_id": "claude:abcdef123456", "severity": "P1", "file": "src/c.py", "summary": "Pending rerun blocker"},
                {"lane": "grok-bot", "finding_id": "grok-bot:123456", "severity": "P2", "file": "src/g.py", "summary": "Old cached finding"},
                {"lane": "gemini", "finding_id": "gemini:123456", "severity": "P2", "file": "src/m.py", "summary": "Cached truncated"},
            ],
        }
        with mock.patch.object(obs, "_gh_get_json", side_effect=_gh_hardened), mock.patch.object(obs.audit_findings, "fetch_audit_findings", return_value=af_local) as af_mock:
            st = obs.mower_pr_status(repo="owner/repo", pr=70, pr_fetcher=lambda r, p: obs._hydrate_pr_from_gh(r, pr_obj, p))
        self.assertTrue(af_mock.call_args.kwargs.get("local_only"))
        by_lane = {lv["lane"]: lv for lv in st["lane_verdicts"]}
        self.assertEqual({k: v["verdict"] for k, v in by_lane.items()}, {"claude": "pending", "codex": "blocked", "grok-bot": "blocked", "cursor": "pass", "gemini": "blocked"})
        self.assertEqual((by_lane["codex"]["finding_count"], by_lane["gemini"]["finding_count"], by_lane["grok-bot"]["findings_truncated"]), (2, 3, True))
        blocker_ids = [b["finding_id"] for b in st["active_blockers"]]
        self.assertEqual(set(blocker_ids), {"claude:abcdef123456", fid1, fid2, "gemini:123456"})
        self.assertNotIn("grok-bot:123456", blocker_ids)
        self.assertEqual((st["passing_lanes"], st["coverage_complete"]), (["cursor"], False))

        # 2. Overlapping rerun (started_at precedence), stale gate success vs newer blocker, BLOCK cache verdict, total_count truncation, and pending additional-lane cached blockers.
        def _gh_overlap_and_stale_gate(endpoint: str) -> object:
            if endpoint.endswith("/statuses?per_page=100"):
                return [{"context": "code-mower/gate", "state": "success", "updated_at": "2026-12-31T12:00:00Z", "creator": {"login": "code-mower-gate[bot]"}}]
            return {"total_count": 3, "check_runs": [
                {"id": 10, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "success", "started_at": "2026-12-31T11:55:00Z", "completed_at": "2026-12-31T12:05:00Z", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #71 codex audit - pass"}},
                {"id": 11, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "failure", "started_at": "2026-12-31T12:01:00Z", "completed_at": "2026-12-31T12:04:00Z", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #71 codex audit - blocked", "summary": f"PR #71 codex audit - blocked. Findings: 2. Digest: {'0' * 64}", "text": table}},
                {"id": 12, "name": "code-mower/audit/gemini", "status": "in_progress", "conclusion": None, "started_at": "2026-12-31T12:02:00Z", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #71 gemini audit - pending"}},
            ]}

        with mock.patch.object(obs, "_gh_get_json", side_effect=_gh_overlap_and_stale_gate), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")), mock.patch.object(obs.mcp_server, "audit_verdict_get", side_effect=lambda _r, _p, _s, ln, **_kw: {"found": True, "verdict": "BLOCK", "finding_count": 1, "findings_truncated": False, "findings": [{"finding_id": "gemini:deadbeef", "severity": "P1", "summary": "Pending lane blocker"}]} if ln == "gemini-cli" else {"found": False}):
            st2 = obs.mower_pr_status(repo="owner/repo", pr=71, pr_fetcher=lambda r, p: obs._hydrate_pr_from_gh(r, pr_obj, p), cache_root="/tmp/c")
        self.assertEqual((st2["gate_state"], st2["coverage_complete"]), ("needs_fix", False))
        self.assertEqual({b["finding_id"] for b in st2["active_blockers"]}, {fid1, fid2, "gemini:deadbeef"})

        # 3. Unresolved gate failure with cached pass + advisory P3 finding still marks truncated and surfaces in owner queue; malformed check-run (missing status) stays pending and newer pending rerun invalidates stale gate success; pending lane with incomplete cached blocker marks truncated.
        with mock.patch.object(obs, "_gh_get_json", side_effect=lambda ep: [{"context": "code-mower/gate", "state": "failure", "description": "Gate failed", "creator": {"login": "code-mower-gate[bot]"}}] if ep.endswith("/statuses?per_page=100") else {"check_runs": []}), mock.patch.object(obs.audit_findings, "fetch_audit_findings", return_value={"lanes": [{"lane": "codex", "verdict": "PASS", "findings_available": True, "findings_truncated": False}], "findings": [{"lane": "codex", "finding_id": "codex:123456", "severity": "P3", "summary": "nit"}]}):
            hyd_fail = obs._hydrate_pr_from_gh("owner/repo", pr_obj, 72)
        needs_fail = obs.mower_needs_you(repos=["owner/repo"], pr_list_fetcher=lambda _r: [hyd_fail])
        self.assertEqual((hyd_fail["coverage_truncated"], [it["pr"] for it in needs_fail["items"]]), (True, [72]))
        with mock.patch.object(obs, "_gh_get_json", side_effect=lambda ep: [{"context": "code-mower/gate", "state": "success", "updated_at": "2026-12-31T12:00:00Z", "creator": {"login": "code-mower-gate[bot]"}}] if ep.endswith("/statuses?per_page=100") else {"check_runs": [{"id": 30, "name": "code-mower/audit/codex", "conclusion": "success", "started_at": "2026-12-31T12:05:00Z", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #74 codex audit - pass"}}]}), mock.patch.object(obs.audit_findings, "fetch_audit_findings", return_value={"lanes": [{"lane": "codex", "verdict": "BLOCKED", "findings_available": False, "findings_truncated": True}], "findings": []}):
            hyd_pend = obs._hydrate_pr_from_gh("owner/repo", pr_obj, 74)
        self.assertEqual((hyd_pend["gate_state"], hyd_pend["gate_authoritative"], hyd_pend["lane_verdicts"][0]["verdict"], hyd_pend["coverage_truncated"]), ("waiting", False, "pending", True))
        with mock.patch.object(obs.mcp_server, "audit_verdict_get", side_effect=lambda *a, **kw: {"found": True, "verdict": "BLOCK", "finding_count": 0, "findings_truncated": False, "findings": []} if a[3] == "codex" else {"found": False}):
            st_blk = obs.mower_pr_status(repo="owner/repo", pr=73, pr_fetcher=lambda r, p: {"repo": r, "repo_id": 1, "pr": p, "head_sha": SHA_CUR, "lane_verdicts": []}, cache_root="/tmp/c")
        self.assertEqual((st_blk["gate_state"], st_blk["coverage_complete"]), ("needs_fix", False))

    def test_needs_you_and_fleet_prs_reconcile_draft_and_waiting_prs(self) -> None:
        table_p2 = "### Findings\n\n| ID | Severity | File | Line | Title |\n| --- | --- | --- | --- | --- |\n| codex:d1 | P2 | `src/draft.py` | 12 | Draft P2 finding |"

        def _gh_draft_waiting(endpoint: str) -> object:
            if endpoint.endswith("/statuses?per_page=100"):
                return [{"context": "code-mower/gate", "state": "pending", "description": "Waiting on draft PR", "creator": {"login": "code-mower-gate[bot]"}}]
            return {"check_runs": [
                {"id": 801, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "failure", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #80 codex audit - blocked", "summary": f"PR #80 codex audit - blocked. Findings: 1. Digest: {'0' * 64}", "text": table_p2}},
            ]}

        draft_obj = {"draft": True, "head": {"sha": SHA_CUR, "ref": "codex/draft"}, "base": {"repo": {"id": 9}}, "title": "WIP draft", "labels": []}
        with mock.patch.object(obs, "_gh_get_json", side_effect=_gh_draft_waiting), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
            hyd_draft = obs._hydrate_pr_from_gh("owner/repo", draft_obj, 80)

        waiting_prs = [
            hyd_draft,
            {"repo_id": 9, "pr": 81, "head_sha": SHA_CUR, "draft": True, "title": "Draft with hold", "protected_path_hold": True, "findings": [{"finding_id": "d2", "severity": "P2", "head_sha": SHA_CUR, "summary": "draft p2"}]},
            {"repo_id": 9, "pr": 82, "head_sha": SHA_CUR, "title": "Transient waiting PR", "gate_state": "waiting", "gate_authoritative": True, "lane_verdicts": [{"lane": "codex", "verdict": "blocked", "head_sha": SHA_CUR}], "findings": [{"finding_id": "w2", "severity": "P2", "head_sha": SHA_CUR, "summary": "in-flight p2"}]},
            {"repo_id": 9, "pr": 83, "head_sha": SHA_CUR, "title": "Plain waiting PR", "gate_state": "waiting"},
        ]
        fleet_waiting = obs.mower_fleet_prs(repos=["owner/repo"], pr_list_fetcher=lambda _r: waiting_prs)
        needs_waiting = obs.mower_needs_you(repos=["owner/repo"], pr_list_fetcher=lambda _r: waiting_prs)
        self.assertEqual(
            (fleet_waiting["summary"]["total"], fleet_waiting["summary"]["waiting"], fleet_waiting["summary"]["needs_you"], fleet_waiting["summary"]["needs_fix"], fleet_waiting["summary"]["actionable"], fleet_waiting["summary"]["draft"]),
            (4, 4, 0, 0, 0, 2),
        )
        self.assertEqual((needs_waiting["count"], needs_waiting["needs_you_count"], needs_waiting["needs_fix_count"], needs_waiting["items"]), (0, 0, 0, []))

        # Draft PR status still exposes exact-HEAD findings for the builder without misclassifying as needs_you.
        draft_status = obs.mower_pr_status(repo="owner/repo", pr=80, pr_fetcher=lambda _r, _p: hyd_draft)
        self.assertEqual((draft_status["draft"], draft_status["gate_state"], draft_status["owner_action_needed"], draft_status["next_action"]), (True, "waiting", False, None))
        self.assertEqual([b["finding_id"] for b in draft_status["active_blockers"]], ["codex:d1"])

        # Draft PR with unexplained gate failure still flags coverage_truncated; draft with waived pass keeps findings non-blocking;
        # pending P2 follow-up logging stays waiting (not an owner hold).
        with mock.patch.object(obs, "_gh_get_json", side_effect=lambda ep: [{"context": "code-mower/gate", "state": "failure", "description": "Audit blocked", "creator": {"login": "code-mower-gate[bot]"}}] if ep.endswith("/statuses?per_page=100") else {"check_runs": []}), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
            hyd_draft_fail = obs._hydrate_pr_from_gh("owner/repo", draft_obj, 86)
        self.assertEqual((hyd_draft_fail["draft"], hyd_draft_fail["gate_state"], hyd_draft_fail["coverage_truncated"]), (True, "waiting", True))
        with mock.patch.object(obs, "_gh_get_json", side_effect=lambda ep: [{"context": "code-mower/gate", "state": "success", "description": "Passed (waived)", "creator": {"login": "code-mower-gate[bot]"}}] if ep.endswith("/statuses?per_page=100") else {"check_runs": [{"id": 802, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "failure", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #87 codex audit - blocked", "summary": f"PR #87 codex audit - blocked. Findings: 1. Digest: {'0' * 64}", "text": table_p2}}]}), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
            hyd_draft_waived = obs._hydrate_pr_from_gh("owner/repo", draft_obj, 87)
        st_waived_draft = obs.mower_pr_status(repo="owner/repo", pr=87, pr_fetcher=lambda _r, _p: hyd_draft_waived)
        self.assertEqual((st_waived_draft["draft"], st_waived_draft["gate_state"], st_waived_draft["active_blockers"]), (True, "waiting", []))
        followup_obj = {"draft": False, "head": {"sha": SHA_CUR, "ref": "codex/followup"}, "base": {"repo": {"id": 9}}, "title": "P2 followup", "labels": []}
        for pending_desc in (
            f"P2 cap 2/2 eligible on {SHA_CUR[:7]}; waiting for follow-up issue log.",
            f"P2 cap 2/2 follow-up issue unavailable on {SHA_CUR[:7]}.",
        ):
            with mock.patch.object(obs, "_gh_get_json", side_effect=lambda ep, d=pending_desc: [{"context": "code-mower/gate", "state": "pending", "description": d, "creator": {"login": "code-mower-gate[bot]"}}] if ep.endswith("/statuses?per_page=100") else {"check_runs": []}), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
                hyd_followup = obs._hydrate_pr_from_gh("owner/repo", followup_obj, 88)
            self.assertEqual((hyd_followup["gate_state"], obs.mower_needs_you(repos=["owner/repo"], pr_list_fetcher=lambda _r, h=hyd_followup: [h])["items"]), ("waiting", []))
        with mock.patch.object(obs, "_gh_get_json", side_effect=lambda ep: [{"context": "code-mower/gate", "state": "pending", "description": "P2 cap 2/2 reached on protected path (waiting for follow-up issue log.yml); owner check-in required.", "creator": {"login": "code-mower-gate[bot]"}}] if ep.endswith("/statuses?per_page=100") else {"check_runs": []}), mock.patch.object(obs.audit_findings, "fetch_audit_findings", side_effect=obs.audit_findings.AuditFindingsError("NO_VERDICTS_FOUND", "none")):
            hyd_prot_hold = obs._hydrate_pr_from_gh("owner/repo", followup_obj, 89)
        self.assertEqual(hyd_prot_hold["gate_state"], "needs_you")

        # Adding non-draft actionable PRs reconciles counts identically across both tools.
        mixed_prs = [
            *waiting_prs,
            {"repo_id": 9, "pr": 84, "head_sha": SHA_CUR, "title": "Owner hold PR", "protected_path_hold": True},
            {"repo_id": 9, "pr": 85, "head_sha": SHA_CUR, "title": "Blocked PR", "findings": [{"finding_id": "b1", "severity": "P1", "head_sha": SHA_CUR, "summary": "p1"}]},
        ]
        fleet_mixed = obs.mower_fleet_prs(repos=["owner/repo"], pr_list_fetcher=lambda _r: mixed_prs)
        needs_mixed = obs.mower_needs_you(repos=["owner/repo"], pr_list_fetcher=lambda _r: mixed_prs)
        self.assertEqual(fleet_mixed["summary"]["needs_you"], needs_mixed["needs_you_count"])
        self.assertEqual(fleet_mixed["summary"]["needs_fix"], needs_mixed["needs_fix_count"])
        self.assertEqual(fleet_mixed["summary"]["actionable"], needs_mixed["count"])
        self.assertEqual([it["pr"] for it in needs_mixed["items"]], [85, 84])

    def test_insights_markdown_states_evaluation_data_unavailable_when_incomplete(self) -> None:
        now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            missing = obs.mower_insights(evaluations_source=Path(tmp) / "missing.json", now=now)
        self.assertEqual(missing["coverage"], {"complete": False, "reason": "source_not_found"})
        self.assertIn("Evaluation data unavailable", missing["markdown"])
        self.assertIn("source_not_found", missing["markdown"])
        self.assertNotIn("0 live evaluation(s)", missing["markdown"])
        self.assertIn("https://codemower.com/app/insights", missing["markdown"])

        offline = obs.mower_insights(evaluations_source=lambda **_: (_ for _ in ()).throw(RuntimeError("telemetry offline")), now=now)
        self.assertEqual((offline["offline"], offline["coverage"]["complete"]), (True, False))
        self.assertIn("Evaluation data unavailable", offline["markdown"])
        self.assertIn("telemetry offline", offline["markdown"])
        self.assertNotIn("0 live evaluation(s)", offline["markdown"])

        empty_ok = obs.mower_insights(evaluations_source=[], now=now)
        self.assertTrue(empty_ok["coverage"]["complete"])
        self.assertNotIn("Evaluation data unavailable", empty_ok["markdown"])
        self.assertIn("Activity: 0 live evaluation(s)", empty_ok["markdown"])


if __name__ == "__main__":
    unittest.main()
