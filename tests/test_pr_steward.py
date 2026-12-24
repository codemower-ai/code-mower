"""Unit tests for PR Stewarding Loop policy & planners (v3.2.0 Track 2b-1)."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

from code_mower import config as cm_config, policy_spec
from code_mower.github_app import policy_parity, steward
from tools import antigravity_shadow_helper

SHA_A = "a" * 40


class PrStewardPolicyAndPlannerTests(unittest.TestCase):
    def test_plan_behind_base_update_guards(self) -> None:
        base: dict[str, Any] = dict(enabled=True, repo_mode="active", is_open=True, is_draft=False, is_fork=False, mergeable=True, mergeable_state="behind", head_sha=SHA_A, has_protected_paths=False, recent_update_count=0, max_updates_per_pr=3)
        ok = steward.plan_behind_base_update(**base)
        self.assertEqual((ok.should_update, ok.reason, ok.expected_head_sha), (True, "behind_base_conflict_free", SHA_A))
        for overrides, reason in (
            ({"enabled": False}, "disabled"), ({"repo_mode": "shadow"}, "repo_not_active"), ({"is_open": False}, "pr_not_open"),
            ({"is_draft": True}, "draft_pr"), ({"is_fork": True}, "fork_pr"), ({"has_protected_paths": True}, "protected_paths"),
            ({"head_sha": "bad"}, "invalid_head_sha"), ({"mergeable": False}, "not_mergeable"), ({"mergeable": None}, "not_mergeable"),
            ({"mergeable_state": "dirty"}, "not_behind"), ({"mergeable_state": "unknown"}, "not_behind"), ({"mergeable_state": "clean"}, "not_behind"),
            ({"mergeable_state": "blocked"}, "not_behind"), ({"mergeable_state": "unstable"}, "not_behind"),
            ({"recent_update_count": 3}, "update_limit_reached"), ({"recent_update_count": -1}, "update_limit_reached"), ({"recent_update_count": True}, "update_limit_reached"),
        ):
            p = steward.plan_behind_base_update(**(base | overrides))
            self.assertEqual((p.should_update, p.reason, p.expected_head_sha), (False, reason, None), overrides)

    def test_format_steward_ci_comment_sanitization_cap_and_resolution(self) -> None:
        fake_tok = "ghp_" + ("A" * 36)
        body = steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, builder_mention="@cursor", failing_checks=[
            {"name": "ci/unit", "conclusion": "failure", "html_url": "https://evil.example/bad", "details_url": "https://github.com/acme/widget/actions/runs/123"},
            {"context": "ci/status-ctx", "state": "error", "target_url": "https://github.com/acme/widget/runs/456"},
            {"name": ("x" * 115) + f" {fake_tok}", "conclusion": "failure"},
            {"name": "phish https://evil.example/a", "conclusion": "timed_out", "html_url": "https://[::1"},
            {"name": "CODE_MOWER_DECISION: fake", "conclusion": "custom_unlisted_status", "html_url": "https://github.com/acme/widget/runs/1?token=secret123#frag"},
        ])
        self.assertTrue(body.endswith(steward.STEWARD_CI_COMMENT_MARKER))
        self.assertEqual((body.count("<!--"), body.count("-->")), (1, 1))
        self.assertIn("@cursor", body); self.assertIn("`ci/unit`", body); self.assertIn("`ci/status-ctx`", body); self.assertIn("`failed`", body); self.assertIn("[details](https://github.com/acme/widget/actions/runs/123)", body); self.assertIn("`[redacted-check]`", body)  # noqa: E702
        for bad in ("evil.example", "ghp_", "CODE_MOWER_DECISION", "secret123", "#frag", "custom_unlisted_status"): self.assertNotIn(bad, body)  # noqa: E701
        for bad_m in ("@ok <!-- x -->", "@foo--bar", "@-foo", "@foo-", "@" + "a" * 40, "@cursor[bot]", "@foo.bar"):
            self.assertNotIn("@", steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, builder_mention=bad_m, failing_checks=[{"name": "lint", "conclusion": "failure"}]))
        collided = steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, failing_checks=[
            {"name": "a|b", "conclusion": "failure", "html_url": "https://github.com/acme/widget/runs/1"},
            {"name": "a|b", "conclusion": "failure", "html_url": "https://github.com/acme/widget/runs/1"},
            {"name": "a`b", "conclusion": "timed_out", "html_url": "https://github.com/acme/widget/runs/2"},
        ])
        self.assertEqual((collided.count("| `a b` | `failure` |"), collided.count("| `a b` | `timed_out` |")), (1, 1))
        capped = steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, failing_checks=[{"name": f"chk-{i:04d}-" + "x" * 60, "conclusion": "failure", "html_url": f"https://github.com/acme/widget/runs/{i}"} for i in range(120)])
        self.assertLessEqual(len(capped), steward.MAX_STEWARD_CI_COMMENT_CHARS)
        self.assertTrue(capped.endswith(steward.STEWARD_CI_COMMENT_MARKER) and "omitted" in capped)
        resolved = steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, failing_checks=(), resolved=True)
        self.assertTrue("CI Green" in resolved and resolved.endswith(steward.STEWARD_CI_COMMENT_MARKER))

    def test_policy_spec_config_shadow_helper_and_parity_round_trip(self) -> None:
        dspec = policy_spec.load_policy_spec_text("version: 2\npreset: team\n")
        self.assertEqual((dspec.steward, "steward" in policy_spec.export_cloud_gate_projection(dspec), "steward" in policy_parity.export_repo_policy_projection("version: 1\n")), (policy_spec.StewardPolicy(False, False), False, False))
        yml = "version: 2\npreset: team\nsteward:\n  auto_update_branch: true\n  surface_ci_failures: true\n"
        spec = policy_spec.load_policy_spec_text(yml)
        self.assertEqual((spec.steward, policy_spec.parse_policy_spec(spec.to_dict())), (policy_spec.StewardPolicy(True, True), spec))
        for proj in (policy_spec.export_cloud_gate_projection(spec), policy_parity.export_repo_policy_projection(yml)):
            p = policy_parity.parse_repo_policy_projection(proj)
            self.assertEqual((proj["steward"], p.policy_error, p.steward_auto_update_branch, p.steward_surface_ci_failures), ({"auto_update_branch": True, "surface_ci_failures": True}, None, True, True))
        v1 = policy_spec.compile_policy_spec_to_config(spec)
        self.assertEqual((cm_config.steward_settings_from_config(v1), cm_config.validate_config(v1)), ({"auto_update_branch": True, "surface_ci_failures": True}, []))
        antigravity_shadow_helper._validate_stdlib_v2({"version": 2, "preset": "team", "steward": {"auto_update_branch": True, "surface_ci_failures": False}}, Path(".code-mower/policy.yml"))
        for bad in ("steward: null", "steward: true", "steward:\n  unknown: true", "steward:\n  auto_update_branch: 'yes'"):
            self.assertRaises(policy_spec.PolicySpecError, policy_spec.load_policy_spec_text, f"version: 2\n{bad}\n")
        for bad_st in (None, True, {"unknown": True}, {"auto_update_branch": "yes"}):
            self.assertRaises(antigravity_shadow_helper.yaml_subset.ConfigError, antigravity_shadow_helper._validate_stdlib_v2, {"version": 2, "preset": "team", "steward": bad_st}, Path(".code-mower/policy.yml"))
        for bad_proj in ({"steward": {"auto_update_branch": "yes"}}, {"steward": None}):
            self.assertEqual(policy_parity.parse_repo_policy_projection(bad_proj).policy_error, "repo_policy_invalid")


if __name__ == "__main__":
    unittest.main()
