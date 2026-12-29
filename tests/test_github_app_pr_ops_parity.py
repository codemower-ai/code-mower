"""Unit tests for Cloud Gate PR ops parity and ADR-1096 v2 profile addendum (Ref #1159)."""
from __future__ import annotations

from pathlib import Path
import sys
from types import MappingProxyType
from typing import Any, Mapping, Sequence
import unittest
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from code_mower.github_app import (  # noqa: E402
    DB_FREE_PR_OPS_ADDENDUM, DENIED_OPERATIONS, PROFILE_ACTIVE, PROFILE_ACTIVE_PR_OPS, PROFILE_SHADOW, PermissionProfile,
    PermissionProfileError, PrOpsClient, PrOpsPlan, RepositoryAllowlist, RepositoryNotAllowedError,
    assert_managed_pr_ops_label, execute_pr_ops_plan, get_profile, is_managed_pr_ops_label, parse_repo_allowlist_modes,
    plan_pr_ops, reconcile_cloud_gate_pr_ops, validate_granted_permissions,
)
from code_mower.p2_gate_bridge import P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX  # noqa: E402
from code_mower.p2_graduation import P2_OWNER_CHECKIN_MARKER_PREFIX  # noqa: E402
SHA_A, SHA_B, SCOPE_1, SCOPE_2 = "a" * 40, "b" * 40, "bc=0 scope=1111111111111111", "bc=1 scope=2222222222222222"
def _sample_cfg(*, include_gemini: bool = False, extra_lanes: dict[str, Any] | None = None, override_lbl: str = "gate:override") -> dict[str, Any]:
    lanes: dict[str, Any] = {
        "codex": {"type": "audit", "driver": "local_cli", "provider": "codex", "merge_authority": True, "labels": {"needs": "needs-codex-audit", "done": "codex-audit-done", "blocked": "codex-audit-blocked"}},
        "claude_audit": {"type": "audit", "driver": "local_cli", "provider": "claude", "trailer_lane": "claude", "merge_authority": True, "labels": {"needs": "needs-claude-audit", "done": "claude-audit-done", "blocked": "claude-audit-blocked"}},
        "muse_cli": {"type": "audit", "driver": "local_cli", "provider": "muse", "merge_authority": True, "trigger_policy": "manual", "labels": {"needs": "needs-muse-audit", "done": "muse-audit-done", "blocked": "muse-audit-blocked"}},
    }
    recommended = ["codex", "claude_audit", "muse_cli"]
    if include_gemini:
        lanes["gemini_cli"] = {"type": "audit", "driver": "local_cli", "provider": "gemini", "merge_authority": True, "labels": {"needs": "needs-gemini-audit", "done": "gemini-audit-done", "blocked": "gemini-audit-blocked"}}; recommended.append("gemini_cli")  # noqa: E702
    if extra_lanes:
        lanes.update(extra_lanes); recommended.extend(extra_lanes)  # noqa: E702
    return {
        "merge_authority_excludes_author": True,
        "owner_surface": {"needs_owner_label": "needs-owner", "owner_decision_label": "owner-decision", "gate_override_label": override_lbl},
        "builder_identity": {
            "labels": {"builder:codex": "codex", "builder:claude": "claude", "builder:antigravity": "antigravity", "builder:cursor": "cursor"},
            "authors": {"claude[bot]": "claude", "chatgpt-codex-connector[bot]": "codex"},
            "branch_prefixes": {"antigravity/": "antigravity", "cursor/": "cursor"},
            "trailers": {"CODE_MOWER_BUILDER:codex": "codex", "CODE_MOWER_BUILDER:claude": "claude", "CODE_MOWER_BUILDER:antigravity": "antigravity"},
        },
        "lanes": lanes, "profiles": {"recommended": {"lanes": recommended}},
    }
def _checkin_md(sha: str, scope: str = "") -> str:
    return f"## Check-in\n{P2_OWNER_CHECKIN_MARKER_PREFIX} head_sha={sha} -->" + (f"\n{P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX} head_sha={sha} {scope} -->" if scope else "")
class RecordingPrOpsClient:
    def __init__(self, *, state: str = "open", head_sha: str = SHA_A, base_ref: str = "main", labels: Sequence[str] = (), comments: list[dict[str, Any]] | None = None, events: list[dict[str, Any]] | None = None, app_bot_login: str = "code-mower-app[bot]") -> None:
        self.live: dict[str, Any] = {"state": state, "head_sha": head_sha, "base_ref": base_ref, "labels": list(labels)}
        self.live_comments, self.live_events = list(comments or []), list(events or [])
        self.app_bot_login, self.ops, self.added, self.removed, self.comments = app_bot_login, [], [], [], []
    def get_pr_state(self, repo: str, pr_number: int) -> Mapping[str, Any]:
        return {**self.live, "comments": list(self.live_comments), "events": list(self.live_events)}
    def add_labels(self, repo: str, pr_number: int, labels: Sequence[str]) -> None:
        self.ops.append(f"add:{','.join(labels)}"); self.added.append((repo, pr_number, tuple(labels)))  # noqa: E702
        self.live_events.extend({"event": "labeled", "label": {"name": lbl}, "actor": {"login": self.app_bot_login}, "created_at": "2026-12-14T12:00:01Z"} for lbl in labels)
    def remove_label(self, repo: str, pr_number: int, label: str) -> None:
        self.ops.append(f"rm:{label}"); self.removed.append((repo, pr_number, label))  # noqa: E702
    def post_comment(self, repo: str, pr_number: int, body: str) -> None:
        self.ops.append("comment"); self.comments.append((repo, pr_number, body))  # noqa: E702
        self.live_comments.append({"user": {"login": self.app_bot_login}, "body": body, "created_at": "2026-12-14T12:00:00Z"})
class PrOpsProfileAndAllowlistTests(unittest.TestCase):
    def test_active_pr_ops_profile_and_addendum_invariants(self) -> None:
        self.assertIs(get_profile("active_pr_ops"), PROFILE_ACTIVE_PR_OPS)
        self.assertEqual((PROFILE_SHADOW.allows_pr_ops, PROFILE_ACTIVE.allows_pr_ops, PROFILE_ACTIVE_PR_OPS.allows_pr_ops, PROFILE_ACTIVE_PR_OPS.allows_merge), (False, False, True, False))
        self.assertEqual((PROFILE_ACTIVE_PR_OPS.required_permissions["issues"], PROFILE_ACTIVE_PR_OPS.required_permissions["pull_requests"], PROFILE_ACTIVE_PR_OPS.required_permissions["statuses"]), ("write", "write", "write"))
        [self.assertTrue(f not in PROFILE_ACTIVE_PR_OPS.required_permissions and not validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**PROFILE_ACTIVE_PR_OPS.required_permissions, f: "read"}).valid) for f in ("contents", "workflows", "administration")]
        self.assertTrue(validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, dict(PROFILE_ACTIVE_PR_OPS.required_permissions)).valid and not validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**PROFILE_ACTIVE_PR_OPS.required_permissions, "issues": "read"}).valid and not validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**PROFILE_ACTIVE_PR_OPS.required_permissions, "pull_requests": "read"}).valid)
        for base in (PROFILE_SHADOW, PROFILE_ACTIVE):
            self.assertFalse(validate_granted_permissions(base, {**base.required_permissions, "issues": "write"}).valid)
            self.assertFalse(validate_granted_permissions(base, {**base.required_permissions, "pull_requests": "write"}).valid)
            [self.assertRaises(PermissionProfileError, base.assert_mutation_allowed, op) for op in ("add_managed_label", "remove_managed_label", "post_p2_checkin_comment")]
        [PROFILE_ACTIVE_PR_OPS.assert_mutation_allowed(op) for op in ("post_bounded_status", "add_managed_label", "remove_managed_label", "post_p2_checkin_comment")]
        [self.assertRaises(PermissionProfileError, PROFILE_ACTIVE_PR_OPS.assert_mutation_allowed, denied) for denied in (*DENIED_OPERATIONS, "apply_gate_override", "push_commit")]
        self.assertEqual((DB_FREE_PR_OPS_ADDENDUM["opt_in_required"], DB_FREE_PR_OPS_ADDENDUM["status"], DB_FREE_PR_OPS_ADDENDUM["operator_merge"], DB_FREE_PR_OPS_ADDENDUM["forbidden_labels"], DB_FREE_PR_OPS_ADDENDUM["issues_permission"], DB_FREE_PR_OPS_ADDENDUM["pull_requests_permission"], DB_FREE_PR_OPS_ADDENDUM["contents_permission"], DB_FREE_PR_OPS_ADDENDUM["workflows_permission"], DB_FREE_PR_OPS_ADDENDUM["administration_permission"]), (True, "opt_in_addendum", False, ("gate:override",), "write", "write", "none", "none", "none"))
        self.assertEqual(parse_repo_allowlist_modes("owner/repo", profile=PROFILE_ACTIVE_PR_OPS)[1], {"owner/repo": "active"})
        self.assertRaises(PermissionProfileError, PermissionProfile, "bad", True, MappingProxyType({"issues": "read", "pull_requests": "write"}), MappingProxyType({}), frozenset({"add_managed_label"}))
        self.assertRaises(PermissionProfileError, PermissionProfile, "bad_pr_read", True, MappingProxyType({"issues": "write", "pull_requests": "read"}), MappingProxyType({}), frozenset({"remove_managed_label"}))
        self.assertRaises(PermissionProfileError, PermissionProfile, "bad_pr_opt", True, MappingProxyType({"issues": "write"}), MappingProxyType({"pull_requests": "write"}), frozenset({"remove_managed_label"}))
        self.assertRaises(PermissionProfileError, PermissionProfile, "bad2", True, MappingProxyType({"workflows": "read", "issues": "write", "pull_requests": "write"}), MappingProxyType({}), frozenset({"add_managed_label"}))
    def test_managed_label_allowlist_strictly_blocks_arbitrary_and_gate_override(self) -> None:
        [self.assertEqual((is_managed_pr_ops_label(ok), assert_managed_pr_ops_label(ok)), (True, ok)) for ok in ("builder:antigravity", "builder:grok-bot", "needs-codex-audit", "codex-audit-done", "claude-audit-blocked", "needs-owner", "owner-decision", "Codex-Audit-Done")]
        [self.assertTrue(not is_managed_pr_ops_label(b) and self.assertRaises(PermissionProfileError, assert_managed_pr_ops_label, b) is None) for b in ("gate:override", "GATE:OVERRIDE", "bug", "tier:R", "owner-sitting", "code-mower:auto-merge", "builder:", "needs--audit", "-audit-done", "builder:a:b", " needs-owner ", "builder:antigravity\n", "../gate:override", "codex-audit-dispatch-pending", "", "a" * 65, None)]
class PrOpsParityPlanAndExecuteTests(unittest.TestCase):
    def test_builder_detection_exclusion_custom_labels_remapped_fallback_and_idempotency(self) -> None:
        cfg = _sample_cfg(include_gemini=True, extra_lanes={"custom_sec": {"type": "audit", "driver": "local_cli", "provider": "gitar", "merge_authority": True, "labels": {"needs": "needs-sec-review", "done": "sec-done", "blocked": "sec-blocked"}}})
        plan = plan_pr_ops(repo="owner/repo", pr_number=12, event_action="opened", head_sha=SHA_A, head_ref="antigravity/feat-cloud-ops", base_ref="main", pr_author="dev-human", current_labels=("bug", "needs-gemini-audit", "gemini-audit-done"), commit_messages=("feat: parity\n\nCODE_MOWER_BUILDER:antigravity",), cfg=cfg)
        self.assertEqual((plan.status, plan.current_writer, plan.labels_to_add, plan.labels_to_remove, plan.skipped_unmanaged_labels), ("ok", "antigravity", ("builder:antigravity", "needs-codex-audit", "needs-claude-audit"), ("needs-gemini-audit", "gemini-audit-done"), ("needs-sec-review",)))
        self.assertFalse(plan_pr_ops(repo="owner/repo", pr_number=12, event_action="poll", head_sha=SHA_A, head_ref="antigravity/feat-cloud-ops", base_ref="main", pr_author="dev-human", current_labels=("bug", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"), commit_messages=("feat: parity\n\nCODE_MOWER_BUILDER:antigravity",), cfg=_sample_cfg(include_gemini=True)).has_mutations)
        remap_cfg = _sample_cfg()
        remap_cfg["builder_identity"]["labels"]["builder:antigravity"] = "claude"
        self.assertNotIn("builder:antigravity", plan_pr_ops(repo="owner/repo", pr_number=13, event_action="opened", head_sha=SHA_A, head_ref="antigravity/remap", base_ref="main", pr_author="dev", current_labels=(), cfg=remap_cfg).labels_to_add)
    def test_clear_stale_attribution_rearm_base_change_poll_recovery_and_verdict_isolation(self) -> None:
        ext_cfg = _sample_cfg(extra_lanes={"gitar": {"type": "audit", "driver": "saas_event", "provider": "gitar", "merge_authority": True, "labels": {"needs": "needs-gitar-audit", "done": "gitar-audit-done", "blocked": "gitar-audit-blocked"}}})
        bot_comments = [{"user": {"login": "github-actions[bot]"}, "body": _checkin_md(SHA_A, SCOPE_1), "created_at": "2026-12-14T10:00:00Z"}]
        bot_events = [{"event": "labeled", "label": {"name": n}, "actor": {"login": "github-actions[bot]"}, "created_at": "2026-12-14T10:00:01Z"} for n in ("needs-owner", "owner-decision")]
        human_events = [{"event": "labeled", "label": {"name": "needs-owner"}, "actor": {"login": "repo-owner"}, "created_at": "2026-12-14T10:00:01Z"}]
        sync_lbls = ("builder:codex", "codex-audit-done", "claude-audit-blocked", "needs-gitar-audit", "unconfigured-audit-done", "needs-owner", "owner-decision", "gate:override", "bug")
        sync_bot = plan_pr_ops(repo="owner/repo", pr_number=20, event_action="synchronize", head_sha=SHA_B, previous_head_sha=SHA_A, head_ref="feat/fix", base_ref="main", pr_author="chatgpt-codex-connector[bot]", current_labels=sync_lbls, comments=bot_comments, events=bot_events, cfg=ext_cfg)
        self.assertEqual((set(sync_bot.labels_to_remove), sync_bot.labels_to_add, sync_bot.labels_to_rearm), ({"needs-owner", "owner-decision", "codex-audit-done", "claude-audit-blocked"}, ("needs-claude-audit",), ("needs-gitar-audit",)))
        sync_human = plan_pr_ops(repo="owner/repo", pr_number=20, event_action="synchronize", head_sha=SHA_B, previous_head_sha=SHA_A, head_ref="feat/fix", base_ref="main", pr_author="chatgpt-codex-connector[bot]", current_labels=sync_lbls, comments=bot_comments, events=human_events, cfg=ext_cfg)
        self.assertEqual(set(sync_human.labels_to_remove), {"codex-audit-done", "claude-audit-blocked"})
        rearm_client = RecordingPrOpsClient(head_sha=SHA_B, labels=sync_lbls, comments=bot_comments, events=bot_events)
        rearm_res = execute_pr_ops_plan(sync_bot, profile=PROFILE_ACTIVE_PR_OPS, client=rearm_client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertTrue(rearm_res.applied and ("owner/repo", 20, "needs-gitar-audit") in rearm_client.removed and ("owner/repo", 20, ("needs-gitar-audit",)) in rearm_client.added)
        cased_events = [{"event": "labeled", "label": {"name": n}, "actor": {"login": "github-actions[bot]"}, "created_at": "2026-12-14T10:00:01Z"} for n in ("Needs-Owner", "Owner-Decision")]
        rollback_cmts = [{"user": {"login": "github-actions[bot]"}, "body": _checkin_md(SHA_A, SCOPE_1), "created_at": "2026-12-14T09:00:00Z"}, {"user": {"login": "github-actions[bot]"}, "body": _checkin_md(SHA_B, SCOPE_1), "created_at": "2026-12-14T10:00:00Z"}]
        rb_plan = plan_pr_ops(repo="owner/repo", pr_number=23, event_action="synchronize", head_sha=SHA_A, previous_head_sha=SHA_B, head_ref="feat/rb", base_ref="main", pr_author="octocat", current_labels=("Needs-Owner", "Owner-Decision"), comments=rollback_cmts, events=cased_events, cfg=_sample_cfg())
        rb_client = RecordingPrOpsClient(head_sha=SHA_A, labels=("Needs-Owner", "Owner-Decision"), comments=rollback_cmts, events=cased_events)
        self.assertEqual(set(execute_pr_ops_plan(rb_plan, profile=PROFILE_ACTIVE_PR_OPS, client=rb_client, allowlist=RepositoryAllowlist(("owner/repo",))).labels_to_remove), {"Needs-Owner", "Owner-Decision"})
        fresh_hold_client = RecordingPrOpsClient(head_sha=SHA_B, labels=sync_lbls, comments=[*bot_comments, {"user": {"login": "github-actions[bot]"}, "body": _checkin_md(SHA_B, SCOPE_1), "created_at": "2026-12-14T10:00:00Z"}], events=bot_events)
        fresh_res = execute_pr_ops_plan(sync_bot, profile=PROFILE_ACTIVE_PR_OPS, client=fresh_hold_client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertTrue(fresh_res.applied and "needs-owner" not in fresh_res.labels_to_remove and "codex-audit-done" in fresh_res.labels_to_remove)
        bad_overlap_cfg = _sample_cfg(extra_lanes={"gitar": {"type": "audit", "driver": "saas_event", "provider": "gitar", "merge_authority": True, "labels": {"needs": "needs-owner-audit", "done": "gitar-audit-done", "blocked": "gitar-audit-blocked"}}})
        bad_overlap_cfg["owner_surface"], bad_bldr_cfg = {"needs_owner_label": "needs-owner-audit", "owner_decision_label": "owner-audit-done", "gate_override_label": "gate:override"}, _sample_cfg()
        bad_bldr_cfg["owner_surface"] = {"needs_owner_label": "builder:antigravity", "owner_decision_label": "owner-decision", "gate_override_label": "gate:override"}
        [self.assertRaises(ValueError, plan_pr_ops, repo="owner/repo", pr_number=24, event_action="synchronize", head_sha=SHA_B, previous_head_sha=SHA_A, head_ref="feat/c", base_ref="main", pr_author="octocat", current_labels=(), cfg=c) for c in (bad_overlap_cfg, bad_bldr_cfg)]
        cust_cfg = _sample_cfg(); cust_cfg["owner_surface"] = {"needs_owner_label": "needs-owner-audit", "owner_decision_label": "owner-audit-done", "gate_override_label": "gate:override"}  # noqa: E702
        cust_evs = [{"event": "labeled", "label": {"name": n}, "actor": {"login": "github-actions[bot]"}, "created_at": "2026-12-14T10:00:01Z"} for n in ("Needs-Owner-Audit", "Owner-Audit-Done", "Needs-Owner")]
        cust_plan = plan_pr_ops(repo="owner/repo", pr_number=24, event_action="synchronize", head_sha=SHA_B, previous_head_sha=SHA_A, head_ref="feat/c", base_ref="main", pr_author="octocat", current_labels=("Needs-Owner-Audit", "Owner-Audit-Done"), comments=bot_comments, events=cust_evs, cfg=cust_cfg)
        self.assertEqual(set(cust_plan.labels_to_remove), {"Needs-Owner-Audit", "Owner-Audit-Done"})
        cust_fresh = RecordingPrOpsClient(head_sha=SHA_B, labels=("Needs-Owner-Audit", "Owner-Audit-Done"), comments=[*bot_comments, {"user": {"login": "github-actions[bot]"}, "body": _checkin_md(SHA_B, SCOPE_1), "created_at": "2026-12-14T10:00:02Z"}], events=cust_evs)
        self.assertEqual((execute_pr_ops_plan(cust_plan, profile=PROFILE_ACTIVE_PR_OPS, client=cust_fresh, allowlist=RepositoryAllowlist(("owner/repo",))).labels_to_remove, cust_fresh.removed), ((), []))
        iso_hold_plan = PrOpsPlan("ok", "owner/repo", 26, SHA_B, "synchronize", base_ref="main", labels_to_remove=("needs-owner-audit", "owner-audit-done", "needs-owner"), observed_managed_labels=("needs-owner", "needs-owner-audit", "owner-audit-done"), owner_hold_labels=("needs-owner-audit", "owner-audit-done"))
        self.assertEqual(set(execute_pr_ops_plan(iso_hold_plan, profile=PROFILE_ACTIVE_PR_OPS, client=RecordingPrOpsClient(head_sha=SHA_B, labels=("Needs-Owner-Audit", "Owner-Audit-Done", "Needs-Owner"), comments=bot_comments, events=cust_evs), allowlist=RepositoryAllowlist(("owner/repo",))).labels_to_remove), {"Needs-Owner-Audit", "Owner-Audit-Done"})
        part_evs = [{"event": "labeled", "label": {"name": n}, "actor": {"login": "github-actions[bot]"}, "created_at": "2026-12-14T10:00:01Z"} for n in ("Needs-Owner", "Owner-Audit-Done", "Owner-Decision")]
        part_plan = PrOpsPlan("ok", "owner/repo", 27, SHA_B, "synchronize", base_ref="main", labels_to_remove=("needs-owner", "owner-audit-done", "owner-decision"), observed_managed_labels=("needs-owner", "owner-audit-done", "owner-decision"), owner_hold_labels=("needs-owner", "owner-audit-done"))
        self.assertEqual(set(execute_pr_ops_plan(part_plan, profile=PROFILE_ACTIVE_PR_OPS, client=RecordingPrOpsClient(head_sha=SHA_B, labels=("Needs-Owner", "Owner-Audit-Done", "Owner-Decision"), comments=bot_comments, events=part_evs), allowlist=RepositoryAllowlist(("owner/repo",))).labels_to_remove), {"Needs-Owner", "Owner-Audit-Done"})
        case_client = RecordingPrOpsClient(head_sha=SHA_B, labels=("Codex-Audit-Done", "Needs-Gitar-Audit", "Needs-Owner", "Needs-Owner-Audit"), comments=bot_comments, events=cust_evs)
        case_plan = PrOpsPlan("ok", "owner/repo", 25, SHA_B, "synchronize", base_ref="main", labels_to_add=("needs-codex-audit", "needs-owner", "needs-owner-audit"), labels_to_remove=("codex-audit-done",), labels_to_rearm=("needs-gitar-audit", "needs-owner", "needs-owner-audit"), observed_managed_labels=("codex-audit-done", "needs-gitar-audit", "needs-owner", "needs-owner-audit"), owner_hold_labels=("needs-owner-audit", "owner-audit-done"))
        case_res = execute_pr_ops_plan(case_plan, profile=PROFILE_ACTIVE_PR_OPS, client=case_client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertEqual((case_res.labels_to_add, case_res.labels_to_remove, case_res.labels_to_rearm, case_client.removed, case_client.added), (("needs-codex-audit",), ("Codex-Audit-Done",), ("Needs-Gitar-Audit",), [("owner/repo", 25, "Codex-Audit-Done"), ("owner/repo", 25, "Needs-Gitar-Audit")], [("owner/repo", 25, ("needs-codex-audit",)), ("owner/repo", 25, ("Needs-Gitar-Audit",))]))
        poll_recover = plan_pr_ops(repo="owner/repo", pr_number=20, event_action="poll", head_sha=SHA_B, head_ref="feat/fix", base_ref="main", pr_author="octocat", current_labels=("codex-audit-done", "claude-audit-blocked"), fresh_verdicts={}, cfg=_sample_cfg())
        self.assertEqual((set(poll_recover.labels_to_remove), poll_recover.labels_to_add), ({"codex-audit-done", "claude-audit-blocked"}, ("needs-codex-audit", "needs-claude-audit")))
        collision_cfg = _sample_cfg(extra_lanes={"claude": {"type": "audit", "driver": "local_cli", "provider": "claude", "trailer_lane": "claude-primary", "merge_authority": True, "labels": {"needs": "needs-claude-primary-audit", "done": "claude-primary-audit-done", "blocked": "claude-primary-audit-blocked"}}})
        iso_plan = plan_pr_ops(repo="owner/repo", pr_number=22, event_action="poll", head_sha=SHA_A, head_ref="feat/y", base_ref="main", pr_author="octocat", current_labels=(), fresh_verdicts={"claude": "PASS"}, cfg=collision_cfg)
        self.assertTrue("claude-primary-audit-done" in iso_plan.labels_to_add and "claude-audit-done" not in iso_plan.labels_to_add and "needs-claude-audit" in iso_plan.labels_to_add)
        bc_events = [*bot_events, {"event": "base_ref_changed", "created_at": "2026-12-14T11:00:00Z"}]
        base_plan = plan_pr_ops(repo="owner/repo", pr_number=21, event_action="edited", head_sha=SHA_A, head_ref="feat/x", base_ref="release/v1", previous_base_ref="main", pr_author="octocat", current_labels=("codex-audit-done", "claude-audit-done", "needs-owner", "owner-decision"), comments=bot_comments, events=bc_events, fresh_verdicts={"codex": "PASS", "claude": "PASS"}, cfg=_sample_cfg())
        self.assertEqual((set(base_plan.labels_to_remove), base_plan.labels_to_add), ({"codex-audit-done", "claude-audit-done", "needs-owner", "owner-decision"}, ("needs-codex-audit", "needs-claude-audit")))
        self.assertEqual(plan_pr_ops(repo="owner/repo", pr_number=21, event_action="edited", head_sha=SHA_A, head_ref="feat/x", base_ref="main", previous_base_ref="main", pr_author="octocat", current_labels=("codex-audit-done",), cfg=_sample_cfg()).status, "skipped")
    def test_lineage_conflict_fork_and_closed_poll_cleanup_preserves_override(self) -> None:
        conflict = plan_pr_ops(repo="owner/repo", pr_number=30, event_action="opened", head_sha=SHA_A, head_ref="feat/mixed", base_ref="main", pr_author="dev", current_labels=(), commit_messages=("a\n\nCODE_MOWER_BUILDER:codex", "b\n\nCODE_MOWER_BUILDER:claude"), cfg=_sample_cfg())
        self.assertEqual((conflict.status, conflict.lineage_status, conflict.labels_to_add), ("skipped_lineage", "conflict", ()))
        self.assertEqual(plan_pr_ops(repo="owner/repo", pr_number=31, event_action="opened", head_sha=SHA_A, head_ref="feat/fork", base_ref="main", pr_author="ext", current_labels=(), is_fork=True, cfg=_sample_cfg()).status, "skipped")
        closed_client = RecordingPrOpsClient(state="closed", labels=("needs-codex-audit", "claude-audit-done", "gate:override", "bug"))
        closed_res = reconcile_cloud_gate_pr_ops(profile=PROFILE_ACTIVE_PR_OPS, client=closed_client, allowlist=RepositoryAllowlist(("owner/repo",)), repo="owner/repo", pr_number=32, event_action="poll", pr_state="closed", head_sha=SHA_A, head_ref="feat/done", base_ref="main", pr_author="dev", current_labels=("needs-codex-audit", "claude-audit-done", "gate:override", "bug"), cfg=_sample_cfg(override_lbl="claude-audit-done"))
        self.assertEqual((closed_res.applied, closed_client.removed), (True, [("owner/repo", 32, "needs-codex-audit")]))
    def test_shadow_active_per_repo_mode_live_recheck_checkin_order_and_scope(self) -> None:
        client = RecordingPrOpsClient(labels=())
        self.assertIsInstance(client, PrOpsClient)
        checkin_s1, checkin_s2 = _checkin_md(SHA_A, SCOPE_1), _checkin_md(SHA_A, SCOPE_2)
        common: dict[str, Any] = dict(repo="owner/repo", pr_number=44, event_action="opened", head_sha=SHA_A, head_ref="antigravity/p2", base_ref="main", pr_author="dev", current_labels=(), comments=[{"user": {"login": "random-user"}, "body": checkin_s1}], cfg=_sample_cfg(), p2_checkin_comment=checkin_s1, p2_checkin_scope=SCOPE_1, p2_checkin_labels=("needs-owner", "owner-decision"))
        [self.assertEqual((reconcile_cloud_gate_pr_ops(profile=prof, client=client, **common).applied, client.added, client.comments), (False, [], [])) for prof in (PROFILE_SHADOW, PROFILE_ACTIVE)]
        self.assertFalse(reconcile_cloud_gate_pr_ops(profile=PROFILE_ACTIVE_PR_OPS, client=client, allowlist=RepositoryAllowlist(("owner/repo",)), repo_modes={"owner/repo": "shadow"}, **common).applied)
        [self.assertRaises(RepositoryNotAllowedError, reconcile_cloud_gate_pr_ops, profile=PROFILE_ACTIVE_PR_OPS, client=client, allowlist=al, **common) for al in (None, RepositoryAllowlist(("owner/other-repo",)))]
        [self.assertFalse(reconcile_cloud_gate_pr_ops(profile=PROFILE_ACTIVE_PR_OPS, client=drifted, allowlist=RepositoryAllowlist(("owner/repo",)), **common).applied) for drifted in (RecordingPrOpsClient(head_sha=SHA_B, labels=()), RecordingPrOpsClient(head_sha=SHA_A, labels=("codex-audit-done",)))]
        plan = plan_pr_ops(**common)
        applied = execute_pr_ops_plan(plan, profile=PROFILE_ACTIVE_PR_OPS, client=client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertTrue(applied.applied and applied.to_dict()["applied"] and client.ops.index("comment") < client.ops.index("add:needs-owner,owner-decision"))
        replay = execute_pr_ops_plan(plan, profile=PROFILE_ACTIVE_PR_OPS, client=client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertEqual((replay.p2_checkin_comment, replay.p2_checkin_labels_to_add, len(client.comments)), (None, (), 1))
        rm_evs = [{"event": "labeled", "label": {"name": "needs-owner"}, "actor": {"login": client.app_bot_login}, "created_at": "2026-12-14T12:00:01Z"}, {"event": "unlabeled", "label": {"name": "needs-owner"}, "actor": {"login": "owner"}, "created_at": "2026-12-14T12:05:00Z"}]
        owner_cleared = plan_pr_ops(app_bot_login=client.app_bot_login, **{**common, "comments": list(client.live_comments), "events": rm_evs})
        self.assertEqual((owner_cleared.p2_checkin_comment, owner_cleared.p2_checkin_labels_to_add), (None, ("owner-decision",)))
        missing_cmt_client = RecordingPrOpsClient(labels=(), comments=[], events=rm_evs)
        self.assertEqual(execute_pr_ops_plan(plan, profile=PROFILE_ACTIVE_PR_OPS, client=missing_cmt_client, allowlist=RepositoryAllowlist(("owner/repo",))).p2_checkin_labels_to_add, ("owner-decision",))
        drift_client = RecordingPrOpsClient(labels=())
        drift_client.add_labels = lambda r, n, ls: (RecordingPrOpsClient.add_labels(drift_client, r, n, ls), drift_client.live.__setitem__("head_sha", SHA_B))  # type: ignore[method-assign]
        self.assertEqual((execute_pr_ops_plan(plan, profile=PROFILE_ACTIVE_PR_OPS, client=drift_client, allowlist=RepositoryAllowlist(("owner/repo",))).p2_checkin_comment, drift_client.comments), (None, []))
        no_hist_client, calls = RecordingPrOpsClient(labels=()), [0]
        no_hist_client.get_pr_state = lambda r, n: (calls.__setitem__(0, calls[0] + 1) or ({**no_hist_client.live, "comments": [], "events": []} if calls[0] == 1 else dict(no_hist_client.live)))  # type: ignore[method-assign]
        self.assertRaises(ValueError, execute_pr_ops_plan, plan, profile=PROFILE_ACTIVE_PR_OPS, client=no_hist_client, allowlist=RepositoryAllowlist(("owner/repo",)))
        split_c = RecordingPrOpsClient(labels=())
        split_c.get_pr_state, split_c.list_events, split_c.list_comments = (lambda r, n: dict(split_c.live)), (lambda r, n: []), (lambda r, n: (split_c.live.__setitem__("head_sha", SHA_B) or []))  # type: ignore[method-assign,attr-defined]
        split_p = PrOpsPlan("ok", "owner/repo", 45, SHA_A, "poll", base_ref="main", p2_checkin_comment=checkin_s1, p2_checkin_scope=SCOPE_1)
        self.assertEqual((execute_pr_ops_plan(split_p, profile=PROFILE_ACTIVE_PR_OPS, client=split_c, allowlist=RepositoryAllowlist(("owner/repo",))).p2_checkin_comment, split_c.comments), (None, []))
        new_scope_plan = plan_pr_ops(app_bot_login=client.app_bot_login, **{**common, "comments": list(client.live_comments), "p2_checkin_comment": checkin_s2, "p2_checkin_scope": SCOPE_2})
        self.assertEqual((new_scope_plan.p2_checkin_comment, new_scope_plan.p2_checkin_labels_to_add), (checkin_s2, ("needs-owner", "owner-decision")))
        for bad_kwargs in ({"p2_checkin_labels": ("gate:override",)}, {"p2_checkin_labels": ("codex-audit-done",)}, {"p2_checkin_comment": "missing marker"}, {"p2_checkin_comment": _checkin_md(SHA_A)}, {"p2_checkin_comment": _checkin_md(SHA_B, SCOPE_1)}, {"p2_checkin_comment": checkin_s1, "p2_checkin_scope": SCOPE_2}, {"p2_checkin_comment": f"{checkin_s1}\n<!--CODE_MOWER_DECISION:x-->"}, {"p2_checkin_comment": f"{checkin_s1}\nCODE_MOWER_DECISION: waive"}):
            self.assertRaises(PermissionProfileError, plan_pr_ops, **{**common, **bad_kwargs})
        self.assertRaises(PermissionProfileError, PrOpsPlan, "ok", "owner/repo", 1, SHA_A, "opened", labels_to_add=("gate:override",))
        self.assertRaises(PermissionProfileError, PrOpsPlan, "ok", "owner/repo", 1, SHA_A, "opened", p2_checkin_labels_to_add=("builder:antigravity",), owner_hold_labels=("builder:antigravity", "owner-decision"))
        partial = PermissionProfile("partial", True, MappingProxyType({"issues": "write", "pull_requests": "write", "statuses": "write"}), MappingProxyType({}), frozenset({"add_managed_label"}))
        partial_client = RecordingPrOpsClient()
        self.assertRaises(PermissionProfileError, execute_pr_ops_plan, PrOpsPlan("ok", "owner/repo", 1, SHA_A, "opened", labels_to_add=("needs-codex-audit",), labels_to_remove=("codex-audit-done",)), profile=partial, client=partial_client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertEqual((partial_client.added, partial_client.removed, partial_client.comments), ([], [], []))

    def test_external_bot_label_emission_idempotency_and_fail_closed_cleanup(self) -> None:
        cfg = _sample_cfg()
        for pr_author, commit_authors, ref in (
            ("dependabot[bot]", ("dependabot[bot]",), "dependabot/pip/mcp-2.2.0"),
            ("app/dependabot", ("dependabot[bot]",), "dependabot/pip/mcp-2.2.0"),
            ("renovate[bot]", ("renovate[bot]", "renovate"), "renovate/python-3.x"),
        ):
            msgs = tuple(f"chore(deps): update {i}" for i in range(len(commit_authors)))
            plan = plan_pr_ops(repo="owner/repo", pr_number=1626, event_action="opened", head_sha=SHA_A, head_ref=ref, base_ref="main", pr_author=pr_author, current_labels=("dependencies",), commit_messages=msgs, commit_authors=commit_authors, cfg=cfg)
            self.assertEqual((plan.status, plan.current_writer, plan.labels_to_add, plan.labels_to_remove),
                             ("ok", "external-bot", ("builder:external-bot", "needs-codex-audit", "needs-claude-audit"), ()))
            idem = plan_pr_ops(repo="owner/repo", pr_number=1626, event_action="poll", head_sha=SHA_A, head_ref=ref, base_ref="main", pr_author=pr_author, current_labels=("dependencies", "builder:external-bot", "codex-audit-done", "claude-audit-done"), commit_messages=msgs, commit_authors=commit_authors, fresh_verdicts={"codex": "PASS", "claude": "PASS"}, cfg=cfg)
            self.assertFalse(idem.has_mutations)

        # Mixed bot + human commit strips stale builder:external-bot and does not re-add it.
        mixed = plan_pr_ops(repo="owner/repo", pr_number=1626, event_action="synchronize", head_sha=SHA_B, previous_head_sha=SHA_A, head_ref="dependabot/pip/mcp-2.2.0", base_ref="main", pr_author="dependabot[bot]", current_labels=("builder:external-bot", "codex-audit-done"), commit_messages=("chore: bump", "fix: human"), commit_authors=("dependabot[bot]", "octocat"), cfg=cfg)
        self.assertEqual((mixed.current_writer, "builder:external-bot" in mixed.labels_to_remove, "builder:external-bot" in mixed.labels_to_add), ("", True, False))

        # Bot commit with CODE_MOWER_BUILDER:codex swaps builder:external-bot -> builder:codex and excludes codex.
        trailer = plan_pr_ops(repo="owner/repo", pr_number=1626, event_action="poll", head_sha=SHA_A, head_ref="dependabot/pip/mcp-2.2.0", base_ref="main", pr_author="dependabot[bot]", current_labels=("builder:external-bot", "needs-codex-audit"), commit_messages=("chore: bump\n\nCODE_MOWER_BUILDER:codex",), commit_authors=("dependabot[bot]",), cfg=cfg)
        self.assertEqual((trailer.current_writer, set(trailer.labels_to_remove), trailer.labels_to_add),
                         ("codex", {"builder:external-bot", "needs-codex-audit"}, ("builder:codex", "needs-claude-audit")))

        # Empty commits and non-allowlisted bot fail closed (no builder:external-bot emitted).
        for author, msgs, authors in (("dependabot[bot]", (), ()), ("snyk-bot[bot]", ("chore: bump",), ("snyk-bot[bot]",))):
            res = plan_pr_ops(repo="owner/repo", pr_number=1627, event_action="opened", head_sha=SHA_A, head_ref="deps/x", base_ref="main", pr_author=author, current_labels=(), commit_messages=msgs, commit_authors=authors, cfg=cfg)
            self.assertEqual((res.current_writer, "builder:external-bot" in res.labels_to_add), ("", False))
if __name__ == "__main__":
    unittest.main()
