from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from code_mower import agent_rules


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
            "Do not hand-roll complex parsers", "focused local tests", "docs/upgrade-existing-repo.md",
            ".code-mower/policy.yml", "code-mower policy validate", "Never self-audit", "`team`",
            "## Owner Decision UX", "**`(Recommended)`** Option 1", "`ask_question`", "`AskUserQuestion`",
            "`request_user_input`", "Reply 'Go' for Option 1 (Recommended)", "code-mower decide",
        ):
            self.assertIn(expected, first)
        for obsolete in ("code-mower upgrade", "setup-drift", "actionlint"):
            self.assertNotIn(obsolete, first)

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

    def test_agent_rules_ignored_by_gitignore(self) -> None:
        self.assertFalse(agent_rules.agent_rules_ignored_by_gitignore(None))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(agent_rules.agent_rules_ignored_by_gitignore(root))
            (root / ".gitignore").write_text(".code-mower/\n", encoding="utf-8")
            self.assertTrue(agent_rules.agent_rules_ignored_by_gitignore(root))
            (root / ".gitignore").write_text(".code-mower/*\n!.code-mower/AGENT_RULES.md\n", encoding="utf-8")
            self.assertFalse(agent_rules.agent_rules_ignored_by_gitignore(root))


if __name__ == "__main__":
    unittest.main()
