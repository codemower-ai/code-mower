from __future__ import annotations

import unittest
from pathlib import Path


from code_mower import (
    agent_rules,
)

ROOT = Path(__file__).resolve().parents[1]
STARTER_CONFIG = ROOT / "src/code_mower/templates/code-mower.example.yml"
GATE_TEMPLATE = ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2"
VALID_SHA = "0123456789abcdef0123456789abcdef01234567"


class AgentRulesTests(unittest.TestCase):
    def test_pointer_snippet_and_deterministic_rules_markdown(self) -> None:
        snippet = agent_rules.render_agent_pointer_snippet()
        self.assertEqual(snippet, "See .code-mower/AGENT_RULES.md for Code Mower provenance, preflight, and PR conventions.")
        self.assertNotIn("\n", snippet)

        first = agent_rules.render_agent_rules_markdown()
        self.assertEqual(first, agent_rules.render_agent_rules_markdown())
        for expected in (
            "CODE_MOWER_BUILDER:<vendor>", "code-mower preflight --builder <vendor>", "<= 600",
            "`antigravity`, `claude`, `codex`, `cursor`, `devin`",
            "Do not hand-roll complex parsers", "focused local tests", "docs/upgrade-existing-repo.md", "setup-drift", "Never self-audit", "`team`",
        ):
            self.assertIn(expected, first)
        self.assertNotIn("code-mower upgrade", first)

        custom = agent_rules.render_agent_rules_markdown(max_pr_lines=450, builders=("Codex", "claude", "codex"), policy_profile="regulated")
        for expected in ("<= 450", "`regulated`", "Configured builders:** `codex`, `claude`", "CODE_MOWER_BUILDER:<vendor>", "code-mower preflight --builder <vendor>"):
            self.assertIn(expected, custom)
        self.assertNotIn("CODE_MOWER_BUILDER:codex", custom)
        self.assertNotIn("code-mower preflight --builder codex", custom)

    def test_render_agent_rules_rejects_invalid_inputs_fail_closed(self) -> None:
        for bad_lines in (0, -1, 99, 5001, True, False, 600.0, "600"):
            with self.subTest(max_pr_lines=bad_lines), self.assertRaises(ValueError):
                agent_rules.render_agent_rules_markdown(max_pr_lines=bad_lines)  # type: ignore[arg-type]
        for bad_profile in ("", "unknown", "TEAM", "team\n", "team ", "solo\x00", None, 123):
            with self.subTest(policy_profile=bad_profile), self.assertRaises(ValueError):
                agent_rules.render_agent_rules_markdown(policy_profile=bad_profile)  # type: ignore[arg-type]
        for bad_builders in ("codex", b"codex", [""], ["codex\n## evil"], ["codex\r"], ["codex\x00"], ["codex; rm -rf /"], ["../codex"], ["-bad"], ["codex`cmd`"], ["codex claude"], [123]):
            with self.subTest(builders=bad_builders), self.assertRaises(ValueError):
                agent_rules.render_agent_rules_markdown(builders=bad_builders)  # type: ignore[arg-type]

    def test_render_thin_gate_caller_validates_refs_and_toggles_app_secrets(self) -> None:
        for ref in ("v1.8.0", "v0.9.4", VALID_SHA):
            with self.subTest(ref=ref):
                rendered = agent_rules.render_thin_gate_caller_workflow(reusable_ref=ref)
                self.assertTrue("  checks: read\n" in rendered and "types: [opened, reopened, edited, synchronize" in rendered)
                self.assertIn(f"uses: {agent_rules.REUSABLE_GATE_WORKFLOW}@{ref}", rendered)
                self.assertIn(f'runtime_ref: "{ref}"', rendered)
                self.assertIn("head_sha: ${{ github.event.pull_request.head.sha || github.event.inputs.head_sha || '' }}", rendered)
                self.assertIn('lane_profile: "recommended"', rendered)
                self.assertIn("toJSON(vars.CLAUDE_AUDIT_BOT_AUTHORS || '')", rendered)
                self.assertIn("toJSON(vars.CODEX_BOT_AUTHORS || '')", rendered)
                self.assertIn("use_github_app_token: false", rendered)
                self.assertIn("Code Mower context input", rendered)
                self.assertIn("CODE_MOWER_DECISION", rendered)
                self.assertIn("vars.CODE_MOWER_DECISION_AUTHORITIES", rendered)
                self.assertIn("CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN }}", rendered)
                self.assertIn("DISPATCH_TOKEN: ${{ secrets.DISPATCH_TOKEN }}", rendered)
                self.assertNotIn("CODE_MOWER_APP_ID:", rendered)
                self.assertNotIn("secrets: inherit", rendered)
                self.assertLessEqual(len(rendered.splitlines()), 45)

        with_app = agent_rules.render_thin_gate_caller_workflow(
            reusable_ref=VALID_SHA, use_github_app_token=True, policy_profile="solo", lane_profile="deep_review",
            author_env_vars=("CLAUDE_AUDIT_BOT_AUTHORS", "CODEX_BOT_AUTHORS", "GITAR_BOT_AUTHORS"),
            decision_authorities=("octocat", "review-bot[bot]"),
        )
        for expected in (
            'lane_profile: "deep_review"', 'policy_profile: "solo"', "use_github_app_token: true",
            "toJSON(vars.GITAR_BOT_AUTHORS || '')",
            "contains(',octocat,review-bot[bot],', format(',{0},', github.event.comment.user.login))",
            "CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}",
            "CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}",
            "CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CODE_MOWER_GATE_AUTOMERGE_TOKEN }}",
            "DISPATCH_TOKEN: ${{ secrets.DISPATCH_TOKEN }}",
        ):
            self.assertIn(expected, with_app)
        self.assertNotIn("secrets: inherit", with_app)

        for bad_auths in ("octocat", ["bad'quote"], ["bad,comma"], ["bad\nline"], [123]):
            with self.subTest(decision_authorities=bad_auths), self.assertRaises(ValueError):
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", decision_authorities=bad_auths)  # type: ignore[arg-type]

        for bad_vars in ("CODEX_BOT_AUTHORS", ["bad-var"], ["lower_var"], ["CODEX\nEVIL"], [123]):
            with self.subTest(author_env_vars=bad_vars), self.assertRaises(ValueError):
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", author_env_vars=bad_vars)  # type: ignore[arg-type]

        for bad_ref in ("main", "master", "HEAD", "v1", "v1.8", "v01.0.0", "../bad", "v1.8.0\nrun: pwn", "v1.8.0 # c", "v1.8.0; echo hi", "v1.8.0\x00", "A" * 40, "a" * 39, "", None, 123):
            with self.subTest(bad_ref=bad_ref), self.assertRaises(ValueError):
                agent_rules.render_thin_gate_caller_workflow(reusable_ref=bad_ref)  # type: ignore[arg-type]
        for bad_lp in ("", "bad profile", "rec\nx", "-bad", "../x", None, 123):
            with self.subTest(lane_profile=bad_lp), self.assertRaises(ValueError):
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", lane_profile=bad_lp)  # type: ignore[arg-type]
        for bad_flag in ("true", 1, None):
            with self.assertRaises(ValueError):
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", use_github_app_token=bad_flag)  # type: ignore[arg-type]



if __name__ == "__main__":
    unittest.main()
