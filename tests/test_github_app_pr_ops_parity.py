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
    DB_FREE_PR_OPS_ADDENDUM, DENIED_OPERATIONS, PROFILE_ACTIVE, PROFILE_ACTIVE_PR_OPS, PROFILE_SHADOW,
    PermissionProfile, PermissionProfileError, PrOpsClient, PrOpsPlan, RepositoryAllowlist,
    RepositoryNotAllowedError, assert_managed_pr_ops_label, execute_pr_ops_plan, get_profile,
    is_managed_pr_ops_label, parse_repo_allowlist_modes, plan_pr_ops, reconcile_cloud_gate_pr_ops,
    validate_granted_permissions,
)
from code_mower.p2_graduation import P2_OWNER_CHECKIN_MARKER_PREFIX  # noqa: E402

SHA_A, SHA_B = "a" * 40, "b" * 40


def _sample_cfg(*, include_gemini: bool = False, extra_lanes: dict[str, Any] | None = None) -> dict[str, Any]:
    lanes: dict[str, Any] = {
        "codex": {"type": "audit", "driver": "local_cli", "provider": "codex", "merge_authority": True, "labels": {"needs": "needs-codex-audit", "done": "codex-audit-done", "blocked": "codex-audit-blocked"}},
        "claude_audit": {"type": "audit", "driver": "local_cli", "provider": "claude", "trailer_lane": "claude", "merge_authority": True, "labels": {"needs": "needs-claude-audit", "done": "claude-audit-done", "blocked": "claude-audit-blocked"}},
        "muse_cli": {"type": "audit", "driver": "local_cli", "provider": "muse", "merge_authority": True, "trigger_policy": "manual", "labels": {"needs": "needs-muse-audit", "done": "muse-audit-done", "blocked": "muse-audit-blocked"}},
    }
    recommended = ["codex", "claude_audit", "muse_cli"]
    if include_gemini:
        lanes["gemini_cli"] = {"type": "audit", "driver": "local_cli", "provider": "gemini", "merge_authority": True, "labels": {"needs": "needs-gemini-audit", "done": "gemini-audit-done", "blocked": "gemini-audit-blocked"}}
        recommended.append("gemini_cli")
    if extra_lanes:
        lanes.update(extra_lanes)
        recommended.extend(extra_lanes)
    return {
        "merge_authority_excludes_author": True,
        "owner_surface": {"needs_owner_label": "needs-owner", "owner_decision_label": "owner-decision"},
        "builder_identity": {
            "labels": {"builder:codex": "codex", "builder:claude": "claude", "builder:antigravity": "antigravity", "builder:cursor": "cursor"},
            "authors": {"claude[bot]": "claude", "chatgpt-codex-connector[bot]": "codex"},
            "branch_prefixes": {"antigravity/": "antigravity", "cursor/": "cursor"},
            "trailers": {"CODE_MOWER_BUILDER:codex": "codex", "CODE_MOWER_BUILDER:claude": "claude", "CODE_MOWER_BUILDER:antigravity": "antigravity"},
        },
        "lanes": lanes, "profiles": {"recommended": {"lanes": recommended}},
    }


class RecordingPrOpsClient:
    def __init__(self, *, state: str = "open", head_sha: str = SHA_A, base_ref: str = "main", labels: Sequence[str] = (), comments: list[dict[str, Any]] | None = None, app_bot_login: str = "code-mower-app[bot]") -> None:
        self.live: dict[str, Any] = {"state": state, "head_sha": head_sha, "base_ref": base_ref, "labels": list(labels)}
        self.live_comments: list[dict[str, Any]] = list(comments or [])
        self.app_bot_login = app_bot_login
        self.added: list[tuple[str, int, tuple[str, ...]]] = []
        self.removed: list[tuple[str, int, str]] = []
        self.comments: list[tuple[str, int, str]] = []
    def get_pr_state(self, repo: str, pr_number: int) -> Mapping[str, Any]:
        return {**self.live, "comments": list(self.live_comments)}
    def add_labels(self, repo: str, pr_number: int, labels: Sequence[str]) -> None:
        self.added.append((repo, pr_number, tuple(labels)))
    def remove_label(self, repo: str, pr_number: int, label: str) -> None:
        self.removed.append((repo, pr_number, label))
    def post_comment(self, repo: str, pr_number: int, body: str) -> None:
        self.comments.append((repo, pr_number, body))
        self.live_comments.append({"user": {"login": self.app_bot_login}, "body": body})


class PrOpsProfileAndAllowlistTests(unittest.TestCase):
    def test_active_pr_ops_profile_and_addendum_invariants(self) -> None:
        self.assertIs(get_profile("active_pr_ops"), PROFILE_ACTIVE_PR_OPS)
        self.assertEqual((PROFILE_SHADOW.allows_pr_ops, PROFILE_ACTIVE.allows_pr_ops, PROFILE_ACTIVE_PR_OPS.allows_pr_ops, PROFILE_ACTIVE_PR_OPS.allows_merge), (False, False, True, False))
        self.assertEqual((PROFILE_ACTIVE_PR_OPS.required_permissions["issues"], PROFILE_ACTIVE_PR_OPS.required_permissions["statuses"]), ("write", "write"))
        for forbidden in ("contents", "workflows", "administration"):
            self.assertNotIn(forbidden, PROFILE_ACTIVE_PR_OPS.required_permissions)
            self.assertFalse(validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**PROFILE_ACTIVE_PR_OPS.required_permissions, forbidden: "read"}).valid)
        self.assertTrue(validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, dict(PROFILE_ACTIVE_PR_OPS.required_permissions)).valid)
        self.assertFalse(validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**PROFILE_ACTIVE_PR_OPS.required_permissions, "issues": "read"}).valid)
        for base in (PROFILE_SHADOW, PROFILE_ACTIVE):
            self.assertFalse(validate_granted_permissions(base, {**base.required_permissions, "issues": "write"}).valid)
            for op in ("add_managed_label", "remove_managed_label", "post_p2_checkin_comment"):
                self.assertRaises(PermissionProfileError, base.assert_mutation_allowed, op)
        for op in ("post_bounded_status", "add_managed_label", "remove_managed_label", "post_p2_checkin_comment"):
            PROFILE_ACTIVE_PR_OPS.assert_mutation_allowed(op)
        for denied in (*DENIED_OPERATIONS, "apply_gate_override", "push_commit"):
            self.assertRaises(PermissionProfileError, PROFILE_ACTIVE_PR_OPS.assert_mutation_allowed, denied)
        self.assertEqual((DB_FREE_PR_OPS_ADDENDUM["opt_in_required"], DB_FREE_PR_OPS_ADDENDUM["status"], DB_FREE_PR_OPS_ADDENDUM["operator_merge"], DB_FREE_PR_OPS_ADDENDUM["forbidden_labels"]), (True, "opt_in_addendum", False, ("gate:override",)))
        self.assertEqual((DB_FREE_PR_OPS_ADDENDUM["contents_permission"], DB_FREE_PR_OPS_ADDENDUM["workflows_permission"], DB_FREE_PR_OPS_ADDENDUM["administration_permission"]), ("none", "none", "none"))
        self.assertEqual(parse_repo_allowlist_modes("owner/repo", profile=PROFILE_ACTIVE_PR_OPS)[1], {"owner/repo": "active"})
        self.assertRaises(PermissionProfileError, PermissionProfile, "bad", True, MappingProxyType({"issues": "read"}), MappingProxyType({}), frozenset({"add_managed_label"}))
        self.assertRaises(PermissionProfileError, PermissionProfile, "bad2", True, MappingProxyType({"workflows": "read", "issues": "write"}), MappingProxyType({}), frozenset({"add_managed_label"}))

    def test_managed_label_allowlist_strictly_blocks_arbitrary_and_gate_override(self) -> None:
        for ok in ("builder:antigravity", "builder:grok-bot", "needs-codex-audit", "codex-audit-done", "claude-audit-blocked", "needs-owner", "owner-decision", "Codex-Audit-Done"):
            self.assertTrue(is_managed_pr_ops_label(ok), ok)
            self.assertEqual(assert_managed_pr_ops_label(ok), ok)
        for bad in ("gate:override", "GATE:OVERRIDE", "bug", "tier:R", "owner-sitting", "code-mower:auto-merge", "builder:", "needs--audit", "-audit-done", "builder:a:b", " needs-owner ", "builder:antigravity\n", "../gate:override", "codex-audit-dispatch-pending", "", "a" * 65, None):
            self.assertFalse(is_managed_pr_ops_label(bad), repr(bad))
            self.assertRaises(PermissionProfileError, assert_managed_pr_ops_label, bad)


class PrOpsParityPlanAndExecuteTests(unittest.TestCase):
    def test_builder_detection_exclusion_custom_labels_remapped_fallback_and_idempotency(self) -> None:
        cfg = _sample_cfg(include_gemini=True, extra_lanes={"custom_sec": {"type": "audit", "driver": "local_cli", "provider": "gitar", "merge_authority": True, "labels": {"needs": "needs-sec-review", "done": "sec-done", "blocked": "sec-blocked"}}})
        plan = plan_pr_ops(repo="owner/repo", pr_number=12, event_action="opened", head_sha=SHA_A, head_ref="antigravity/feat-cloud-ops", base_ref="main", pr_author="dev-human", current_labels=("bug", "needs-gemini-audit", "gemini-audit-done"), commit_messages=("feat: parity\n\nCODE_MOWER_BUILDER:antigravity",), cfg=cfg)
        self.assertEqual((plan.status, plan.current_writer, plan.labels_to_add, plan.labels_to_remove, plan.skipped_unmanaged_labels), ("ok", "antigravity", ("builder:antigravity", "needs-codex-audit", "needs-claude-audit"), ("needs-gemini-audit", "gemini-audit-done"), ("needs-sec-review",)))
        self.assertFalse(plan_pr_ops(repo="owner/repo", pr_number=12, event_action="poll", head_sha=SHA_A, head_ref="antigravity/feat-cloud-ops", base_ref="main", pr_author="dev-human", current_labels=("bug", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"), commit_messages=("feat: parity\n\nCODE_MOWER_BUILDER:antigravity",), cfg=_sample_cfg(include_gemini=True)).has_mutations)
        # Remapped builder:<writer> pointing to another vendor is never emitted as fallback.
        remap_cfg = _sample_cfg()
        remap_cfg["builder_identity"]["labels"]["builder:antigravity"] = "claude"
        remap_plan = plan_pr_ops(repo="owner/repo", pr_number=13, event_action="opened", head_sha=SHA_A, head_ref="antigravity/remap", base_ref="main", pr_author="dev", current_labels=(), cfg=remap_cfg)
        self.assertNotIn("builder:antigravity", remap_plan.labels_to_add)

    def test_clear_stale_synchronize_rearm_base_change_poll_recovery_and_verdict_isolation(self) -> None:
        ext_cfg = _sample_cfg(extra_lanes={"gitar": {"type": "audit", "driver": "saas_event", "provider": "gitar", "merge_authority": True, "labels": {"needs": "needs-gitar-audit", "done": "gitar-audit-done", "blocked": "gitar-audit-blocked"}}})
        sync_plan = plan_pr_ops(repo="owner/repo", pr_number=20, event_action="synchronize", head_sha=SHA_B, previous_head_sha=SHA_A, head_ref="feat/fix", base_ref="main", pr_author="chatgpt-codex-connector[bot]", current_labels=("builder:codex", "codex-audit-done", "claude-audit-blocked", "needs-gitar-audit", "unconfigured-audit-done", "needs-owner", "owner-decision", "gate:override", "bug"), cfg=ext_cfg)
        self.assertTrue(sync_plan.stale_cleared)
        self.assertEqual(set(sync_plan.labels_to_remove), {"needs-owner", "owner-decision", "codex-audit-done", "claude-audit-blocked"})
        self.assertEqual((sync_plan.labels_to_add, sync_plan.labels_to_rearm), (("needs-claude-audit",), ("needs-gitar-audit",)))
        rearm_client = RecordingPrOpsClient(head_sha=SHA_B, labels=("builder:codex", "codex-audit-done", "claude-audit-blocked", "needs-gitar-audit", "unconfigured-audit-done", "needs-owner", "owner-decision", "gate:override", "bug"))
        rearm_res = execute_pr_ops_plan(sync_plan, profile=PROFILE_ACTIVE_PR_OPS, client=rearm_client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertTrue(rearm_res.applied and ("owner/repo", 20, "needs-gitar-audit") in rearm_client.removed and ("owner/repo", 20, ("needs-gitar-audit",)) in rearm_client.added)
        # Missed-webhook poll recovery with fresh_verdicts={} clears stale configured verdict labels & re-arms.
        poll_recover = plan_pr_ops(repo="owner/repo", pr_number=20, event_action="poll", head_sha=SHA_B, head_ref="feat/fix", base_ref="main", pr_author="octocat", current_labels=("codex-audit-done", "claude-audit-blocked"), fresh_verdicts={}, cfg=_sample_cfg())
        self.assertEqual((set(poll_recover.labels_to_remove), poll_recover.labels_to_add), ({"codex-audit-done", "claude-audit-blocked"}, ("needs-codex-audit", "needs-claude-audit")))
        # One verdict key can NEVER settle two distinct lanes (even when lane A's id == lane B's dispatch_lane).
        collision_cfg = _sample_cfg(extra_lanes={"claude": {"type": "audit", "driver": "local_cli", "provider": "claude", "trailer_lane": "claude-primary", "merge_authority": True, "labels": {"needs": "needs-claude-primary-audit", "done": "claude-primary-audit-done", "blocked": "claude-primary-audit-blocked"}}})
        iso_plan = plan_pr_ops(repo="owner/repo", pr_number=22, event_action="poll", head_sha=SHA_A, head_ref="feat/y", base_ref="main", pr_author="octocat", current_labels=(), fresh_verdicts={"claude": "PASS"}, cfg=collision_cfg)
        self.assertIn("claude-primary-audit-done", iso_plan.labels_to_add)
        self.assertNotIn("claude-audit-done", iso_plan.labels_to_add)
        self.assertIn("needs-claude-audit", iso_plan.labels_to_add)
        # Base-branch change invalidates even fresh same-head verdicts; edited without base change skips.
        base_plan = plan_pr_ops(repo="owner/repo", pr_number=21, event_action="edited", head_sha=SHA_A, head_ref="feat/x", base_ref="release/v1", previous_base_ref="main", pr_author="octocat", current_labels=("codex-audit-done", "claude-audit-done", "needs-owner", "owner-decision", "gate:override"), fresh_verdicts={"codex": "PASS", "claude": "PASS"}, cfg=_sample_cfg())
        self.assertEqual((set(base_plan.labels_to_remove), base_plan.labels_to_add), ({"codex-audit-done", "claude-audit-done", "needs-owner", "owner-decision"}, ("needs-codex-audit", "needs-claude-audit")))
        self.assertEqual(plan_pr_ops(repo="owner/repo", pr_number=21, event_action="edited", head_sha=SHA_A, head_ref="feat/x", base_ref="main", previous_base_ref="main", pr_author="octocat", current_labels=("codex-audit-done",), cfg=_sample_cfg()).status, "skipped")

    def test_lineage_conflict_fork_and_closed_poll_cleanup(self) -> None:
        conflict = plan_pr_ops(repo="owner/repo", pr_number=30, event_action="opened", head_sha=SHA_A, head_ref="feat/mixed", base_ref="main", pr_author="dev", current_labels=(), commit_messages=("a\n\nCODE_MOWER_BUILDER:codex", "b\n\nCODE_MOWER_BUILDER:claude"), cfg=_sample_cfg())
        self.assertEqual((conflict.status, conflict.lineage_status, conflict.labels_to_add), ("skipped_lineage", "conflict", ()))
        self.assertEqual(plan_pr_ops(repo="owner/repo", pr_number=31, event_action="opened", head_sha=SHA_A, head_ref="feat/fork", base_ref="main", pr_author="ext", current_labels=(), is_fork=True, cfg=_sample_cfg()).status, "skipped")
        # Polling a closed PR cleans up managed audit labels when live state is closed.
        closed_client = RecordingPrOpsClient(state="closed", labels=("needs-codex-audit", "claude-audit-done", "gate:override", "bug"))
        closed_res = reconcile_cloud_gate_pr_ops(profile=PROFILE_ACTIVE_PR_OPS, client=closed_client, allowlist=RepositoryAllowlist(("owner/repo",)), repo="owner/repo", pr_number=32, event_action="poll", pr_state="closed", head_sha=SHA_A, head_ref="feat/done", base_ref="main", pr_author="dev", current_labels=("needs-codex-audit", "claude-audit-done", "gate:override", "bug"), cfg=_sample_cfg())
        self.assertEqual((closed_res.applied, closed_client.removed), (True, [("owner/repo", 32, "needs-codex-audit"), ("owner/repo", 32, "claude-audit-done")]))

    def test_shadow_active_per_repo_mode_live_recheck_replay_and_p2_checkin(self) -> None:
        client = RecordingPrOpsClient(labels=())
        self.assertIsInstance(client, PrOpsClient)
        checkin_body = f"## Check-in\n{P2_OWNER_CHECKIN_MARKER_PREFIX} head_sha={SHA_A} -->"
        common: dict[str, Any] = dict(repo="owner/repo", pr_number=44, event_action="opened", head_sha=SHA_A, head_ref="antigravity/p2", base_ref="main", pr_author="dev", current_labels=(), comments=[{"user": {"login": "random-user"}, "body": checkin_body}], cfg=_sample_cfg(), p2_checkin_comment=checkin_body, p2_checkin_labels=("needs-owner", "owner-decision"))
        for prof in (PROFILE_SHADOW, PROFILE_ACTIVE):
            res = reconcile_cloud_gate_pr_ops(profile=prof, client=client, **common)
            self.assertEqual((res.applied, res.dry_run, res.profile, client.added, client.comments), (False, True, prof.name, [], []))
        # Per-repo shadow mode blocks remote mutation even under active_pr_ops!
        shadow_repo_res = reconcile_cloud_gate_pr_ops(profile=PROFILE_ACTIVE_PR_OPS, client=client, allowlist=RepositoryAllowlist(("owner/repo",)), repo_modes={"owner/repo": "shadow"}, **common)
        self.assertEqual((shadow_repo_res.applied, shadow_repo_res.dry_run, client.added), (False, True, []))
        for al in (None, RepositoryAllowlist(("owner/other-repo",))):
            self.assertRaises(RepositoryNotAllowedError, reconcile_cloud_gate_pr_ops, profile=PROFILE_ACTIVE_PR_OPS, client=client, allowlist=al, **common)
        # Live head drift OR live managed-label drift (e.g. newly published same-head verdict) aborts cleanly!
        for drifted in (RecordingPrOpsClient(head_sha=SHA_B, labels=()), RecordingPrOpsClient(head_sha=SHA_A, labels=("codex-audit-done",))):
            stale_res = reconcile_cloud_gate_pr_ops(profile=PROFILE_ACTIVE_PR_OPS, client=drifted, allowlist=RepositoryAllowlist(("owner/repo",)), **common)
            self.assertEqual((stale_res.status, stale_res.applied, drifted.added, drifted.comments), ("skipped", False, [], []))

        plan = plan_pr_ops(app_bot_login=client.app_bot_login, **common)
        applied = execute_pr_ops_plan(plan, profile=PROFILE_ACTIVE_PR_OPS, client=client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertEqual((applied.applied, applied.dry_run, applied.to_dict()["applied"], len(client.comments)), (True, False, True, 1))
        # Replaying the exact same plan never reposts the owner check-in comment!
        replay = execute_pr_ops_plan(plan, profile=PROFILE_ACTIVE_PR_OPS, client=client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertEqual((replay.p2_checkin_comment, len(client.comments)), (None, 1))
        for bad_kwargs in ({"p2_checkin_labels": ("gate:override",)}, {"p2_checkin_labels": ("codex-audit-done",)}, {"p2_checkin_comment": "missing marker"}, {"p2_checkin_comment": f"## Stale\n{P2_OWNER_CHECKIN_MARKER_PREFIX} head_sha={SHA_B} -->"}, {"p2_checkin_comment": f"{checkin_body}\n<!--CODE_MOWER_DECISION:x-->"}, {"p2_checkin_comment": f"{checkin_body}\nCODE_MOWER_DECISION: waive"}):
            self.assertRaises(PermissionProfileError, plan_pr_ops, **{**common, **bad_kwargs})
        self.assertRaises(PermissionProfileError, PrOpsPlan, "ok", "owner/repo", 1, SHA_A, "opened", labels_to_add=("gate:override",))
        partial = PermissionProfile("partial", True, MappingProxyType({"issues": "write", "statuses": "write"}), MappingProxyType({}), frozenset({"add_managed_label"}))
        partial_client = RecordingPrOpsClient()
        self.assertRaises(PermissionProfileError, execute_pr_ops_plan, PrOpsPlan("ok", "owner/repo", 1, SHA_A, "opened", labels_to_add=("needs-codex-audit",), labels_to_remove=("codex-audit-done",)), profile=partial, client=partial_client, allowlist=RepositoryAllowlist(("owner/repo",)))
        self.assertEqual((partial_client.added, partial_client.removed, partial_client.comments), ([], [], []))


if __name__ == "__main__":
    unittest.main()
