"""Contract tests for Devin Bot and Grok Bot companion templates (#1237)."""

from __future__ import annotations

import json
import re
import shlex
import sys
import unittest
from pathlib import Path

from code_mower import agent_rules, agent_setup, builder_lineage, preflight

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
import privacy_scan  # noqa: E402

BOTS = (
    ("devin", "integrations/devin-bot", "playbook.md", "playbook"),
    ("grok", "integrations/grok-bot", "instructions.md", "instructions"),
)
FORBIDDEN_HOME_PREFIX = "/" + "Users/"


class CompanionBotsContractTests(unittest.TestCase):
    def test_files_exist_and_pass_privacy_hygiene(self) -> None:
        for _vendor, rel_dir, guide_name, _guide_key in BOTS:
            for filename in ("README.md", guide_name, "bot-trigger.example.json"):
                path = REPO_ROOT / rel_dir / filename
                self.assertTrue(path.is_file(), f"missing companion file: {path}")
                text = path.read_text(encoding="utf-8")
                self.assertTrue(text.strip(), f"empty companion file: {path}")
                self.assertNotIn(FORBIDDEN_HOME_PREFIX, text)
                findings = privacy_scan._scan_text(path, path.relative_to(REPO_ROOT).as_posix(), text)
                self.assertEqual(findings, [], f"privacy scan findings in {path}: {findings}")

    def test_trigger_configs_match_schema_guardrails_and_cli_parsers(self) -> None:
        for vendor, rel_dir, guide_name, guide_key in BOTS:
            cfg = json.loads((REPO_ROOT / rel_dir / "bot-trigger.example.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["schema"], "code_mower.companionBotTrigger.v1")
            self.assertEqual(cfg["vendor"], vendor)
            self.assertEqual(cfg["builder_label"], f"builder:{vendor}")
            self.assertEqual(cfg["commit_trailer"], f"CODE_MOWER_BUILDER:{vendor}")
            self.assertEqual(cfg[guide_key], f"{rel_dir}/{guide_name}")
            self.assertTrue((REPO_ROOT / cfg[guide_key]).is_file())
            self.assertEqual(cfg["agent_rules"], agent_rules.AGENT_RULES_PATH)

            triggers = {t["id"]: t for t in cfg["triggers"]}
            self.assertEqual(set(triggers), {"fix-blocked-audit", "self-update-cli"})

            fix_t = triggers["fix-blocked-audit"]
            self.assertEqual(fix_t["event"], "pull_request.labeled")
            self.assertEqual(fix_t["match"]["pr_labels_all"], [f"builder:{vendor}"])
            self.assertEqual(
                set(fix_t["match"]["added_label_in"]),
                {"codex-audit-blocked", "claude-audit-blocked"},
            )
            self.assertIn("code-mower audit-findings --repo ${REPO} --pr ${PR_NUMBER} --json", fix_t["commands"])
            preflight_cmd = f"code-mower preflight --builder {vendor}"
            self.assertIn(preflight_cmd, fix_t["commands"])
            parsed_pf = preflight._build_parser().parse_args(shlex.split(preflight_cmd)[2:])
            self.assertEqual(parsed_pf.builder, vendor)

            upd_t = triggers["self-update-cli"]
            self.assertEqual(upd_t["event"], "schedule")
            self.assertIn("code-mower self-update", upd_t["commands"])
            setup_cmd = f"code-mower agent setup --builder {vendor}"
            self.assertIn(setup_cmd, upd_t["commands"])
            parsed_setup = agent_setup._build_parser().parse_args(shlex.split(setup_cmd)[2:])
            self.assertEqual((parsed_setup.command, parsed_setup.builder), ("setup", vendor))

            guardrails = cfg["guardrails"]
            self.assertEqual(guardrails["max_pr_lines"], agent_rules.DEFAULT_MAX_PR_LINES)
            self.assertEqual(guardrails["required_merge_check"], "code-mower/gate")
            self.assertEqual(guardrails["external_auditors"], ["claude", "codex"])
            for flag in (
                "allow_self_audit",
                "allow_audit_label_mutations",
                "allow_self_approve",
                "allow_admin_merge_bypass",
                "allow_repo_workflow_upgrade_prs",
            ):
                self.assertIs(guardrails[flag], False, f"{vendor} guardrail {flag} must be false")

    def test_markdown_guides_cover_workflow_and_forbid_self_elevation(self) -> None:
        for vendor, rel_dir, guide_name, _guide_key in BOTS:
            readme = (REPO_ROOT / rel_dir / "README.md").read_text(encoding="utf-8")
            guide = (REPO_ROOT / rel_dir / guide_name).read_text(encoding="utf-8")
            combined = f"{readme}\n{guide}"
            for required in (
                f"CODE_MOWER_BUILDER:{vendor}",
                f"builder:{vendor}",
                agent_rules.AGENT_RULES_PATH,
                "600",
                f"code-mower preflight --builder {vendor}",
                "code-mower audit-findings",
                "--json",
                "code-mower self-update",
                f"code-mower agent setup --builder {vendor}",
                "codex-audit-blocked",
                "claude-audit-blocked",
                "code-mower/gate",
                "Co-Authored-By:",
            ):
                self.assertIn(required, combined, f"{vendor} docs missing {required!r}")
            for pattern in (
                r"never\s+\*{0,2}self-audit",
                r"never\s+\*{0,2}mutate\s+audit\s+labels",
                r"never\s+\*{0,2}self-approve",
                r"never\s+use\s+`?gh\s+pr\s+merge\s+--admin`?",
            ):
                self.assertRegex(guide.lower(), re.compile(pattern), f"{vendor} guide missing guardrail {pattern}")
            self.assertIn("no blank line", guide.lower())

    def test_builder_vendors_preserve_external_claude_and_codex_auditors(self) -> None:
        for vendor, _rel_dir, _guide_name, _guide_key in BOTS:
            canonical = agent_setup.canonicalize_builder(vendor)
            self.assertTrue(canonical)
            _provider, family = preflight.normalize_builder_vendor(vendor)
            self.assertNotIn(family, {"anthropic", "openai"})
            self.assertIsNotNone(builder_lineage.normalize_builder_trailer_token(vendor))

            valid_msg = f"feat: sample\n\nCODE_MOWER_BUILDER:{vendor}\nCo-Authored-By: Bot <bot@example.invalid>\n"
            self.assertEqual(builder_lineage.extract_commit_builder_trailers(valid_msg), (vendor,))
            prose_after_msg = f"feat: sample\n\nCODE_MOWER_BUILDER:{vendor}\n\nTrailing prose breaks trailer block.\n"
            self.assertEqual(builder_lineage.extract_commit_builder_trailers(prose_after_msg), ())


if __name__ == "__main__":
    unittest.main()
