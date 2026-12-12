"""Contract tests for Devin Bot and Grok Bot companion templates (#1237)."""

from __future__ import annotations

import io
import json
import re
import shlex
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from code_mower import agent_rules, agent_setup, audit_findings, audit_labeler_lib, audit_publication, builder_lineage, preflight

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
import privacy_scan  # noqa: E402

BOTS = (
    ("devin", "builder:devin", "integrations/devin-bot", "playbook.md", "playbook"),
    ("grok", "builder:grok-bot", "integrations/grok-bot", "instructions.md", "instructions"),
)
FORBIDDEN_HOME_PREFIX = "/" + "Users/"


class CompanionBotsContractTests(unittest.TestCase):
    def test_files_exist_and_pass_privacy_hygiene(self) -> None:
        for _vendor, _label, rel_dir, guide_name, _guide_key in BOTS:
            for filename in ("README.md", guide_name, "bot-trigger.example.json"):
                path = REPO_ROOT / rel_dir / filename
                self.assertTrue(path.is_file(), f"missing companion file: {path}")
                text = path.read_text(encoding="utf-8")
                self.assertTrue(text.strip(), f"empty companion file: {path}")
                self.assertNotIn(FORBIDDEN_HOME_PREFIX, text)
                findings = privacy_scan._scan_text(path, path.relative_to(REPO_ROOT).as_posix(), text)
                self.assertEqual(findings, [], f"privacy scan findings in {path}: {findings}")

    def test_trigger_configs_match_schema_guardrails_and_cli_parsers(self) -> None:
        for vendor, builder_label, rel_dir, guide_name, guide_key in BOTS:
            cfg = json.loads((REPO_ROOT / rel_dir / "bot-trigger.example.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["schema"], "code_mower.companionBotTrigger.v1")
            self.assertEqual(cfg["vendor"], vendor)
            self.assertEqual(cfg["builder_label"], builder_label)
            self.assertEqual(cfg["commit_trailer"], f"CODE_MOWER_BUILDER:{vendor}")
            self.assertEqual(cfg[guide_key], f"{rel_dir}/{guide_name}")
            self.assertTrue((REPO_ROOT / cfg[guide_key]).is_file())
            self.assertEqual(cfg["agent_rules"], agent_rules.AGENT_RULES_PATH)

            triggers = {t["id"]: t for t in cfg["triggers"]}
            self.assertEqual(set(triggers), {"fix-blocked-audit", "self-update-cli"})

            fix_t = triggers["fix-blocked-audit"]
            self.assertEqual(fix_t["event"], "pull_request.labeled")
            self.assertEqual(fix_t["match"]["pr_labels_all"], [builder_label])
            self.assertEqual(
                set(fix_t["match"]["added_label_in"]),
                {"codex-audit-blocked", "claude-audit-blocked"},
            )
            self.assertEqual(fix_t["stale_event_policy"], "skip_if_head_sha_mismatch")
            self.assertEqual(
                fix_t["head_sha_binding"],
                {
                    "event_sha_expr": "${PR_HEAD_SHA}",
                    "checkout_pr_branch_first": True,
                    "require_remote_pr_head_match": True,
                    "require_local_head_match": True,
                },
            )
            self.assertEqual(
                fix_t["findings_completeness_guard"],
                {
                    "require_triggering_lane_present": True,
                    "require_triggering_lane_verdict": "BLOCKED",
                    "on_superseding_pass_verdict": "skip_without_fallback",
                    "on_unknown_or_missing_verdict": "stop_and_escalate_to_maintainer",
                    "require_findings_available": True,
                    "require_findings_truncated_false": True,
                    "require_non_empty_findings": True,
                    "fallback_source": "trusted_publisher_latest_blocked_run_comment",
                    "require_fallback_trusted_publisher": True,
                    "require_fallback_latest_audit_run": True,
                    "require_fallback_blocked_verdict_for_head_sha": True,
                    "require_workflow_attestation": {
                        "publication_marker": "CODE_MOWER_AUDIT_PUBLICATION",
                        "publication_workflow": audit_publication.WORKFLOW,
                        "audit_run_marker": "CODE_MOWER_AUDIT_RUN",
                        "verify_fields": ["run_id", "comment_id", "body_sha256"],
                        "applies_to": ["audit_findings_comments", "fallback_pr_comments"],
                    },
                    "on_unrecoverable_incomplete": "stop_and_escalate_to_maintainer",
                },
            )
            self.assertIn("CODE_MOWER_AUDIT_PUBLICATION", audit_publication.MARKER)
            self.assertNotIn("commands", fix_t, "fix-blocked-audit must separate wakeup and post-commit commands")
            findings_cmd = "code-mower audit-findings --repo ${REPO} --pr ${PR_NUMBER} --sha ${PR_HEAD_SHA} --json"
            self.assertIn(findings_cmd, fix_t["wakeup_commands"])
            self.assertTrue(
                all("preflight" not in cmd for cmd in fix_t["wakeup_commands"]),
                f"{vendor} wakeup_commands must not run preflight before edits/commit",
            )
            sample_sha = "a" * 40
            findings_argv = [
                tok.replace("${REPO}", "owner/repo")
                .replace("${PR_NUMBER}", "42")
                .replace("${PR_HEAD_SHA}", sample_sha)
                for tok in shlex.split(findings_cmd)[2:]
            ]
            with (
                mock.patch.object(
                    audit_findings,
                    "fetch_audit_findings",
                    return_value={"schema": audit_findings.AUDIT_FINDINGS_SCHEMA, "ok": True},
                ) as mock_fetch,
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(audit_findings.main(findings_argv), 0)
            mock_fetch.assert_called_once()
            self.assertEqual(
                (mock_fetch.call_args.kwargs["repo"], mock_fetch.call_args.kwargs["pr"], mock_fetch.call_args.kwargs["sha"]),
                ("owner/repo", "42", sample_sha),
            )

            preflight_cmd = f"code-mower preflight --builder {vendor} --base origin/${{PR_BASE_REF}}"
            self.assertIn(preflight_cmd, fix_t["post_commit_commands"])
            pf_argv = [tok.replace("${PR_BASE_REF}", "release") for tok in shlex.split(preflight_cmd)[2:]]
            parsed_pf = preflight._build_parser().parse_args(pf_argv)
            self.assertEqual((parsed_pf.builder, parsed_pf.base), (vendor, "origin/release"))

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
            self.assertIs(guardrails["require_preflight_exit_zero_before_push"], True)
            self.assertEqual(guardrails["on_preflight_nonzero_error"], "stop_without_pushing_and_escalate")
            self.assertEqual((preflight.EXIT_PASS, preflight.EXIT_BLOCKED, preflight.EXIT_ERROR), (0, 1, 2))
            for flag in (
                "allow_self_audit",
                "allow_audit_label_mutations",
                "allow_self_approve",
                "allow_admin_merge_bypass",
                "allow_repo_workflow_upgrade_prs",
            ):
                self.assertIs(guardrails[flag], False, f"{vendor} guardrail {flag} must be false")

    def test_markdown_guides_cover_workflow_and_forbid_self_elevation(self) -> None:
        lane_sample = audit_findings._lane_entry("codex", "BLOCKED", None, None)
        self.assertTrue({"verdict", "findings_available", "findings_truncated", "findings"} <= set(lane_sample))
        for vendor, builder_label, rel_dir, guide_name, _guide_key in BOTS:
            readme = (REPO_ROOT / rel_dir / "README.md").read_text(encoding="utf-8")
            guide = (REPO_ROOT / rel_dir / guide_name).read_text(encoding="utf-8")
            combined = f"{readme}\n{guide}"
            self.assertNotIn("self-update &&", combined)
            if vendor == "grok":
                self.assertIsNone(re.search(r"\bbuilder:grok\b(?!-bot)", combined))
            for token in (
                "needs-claude-audit", "needs-codex-audit", "--lane auto", "--lane claude", "--lane codex",
                "local-audit-publication.yml", "publication.include_structured_findings: true", "docs/local-audit-runner.md",
            ):
                self.assertIn(token, readme, f"{vendor} README missing {token!r}")
            for required in (
                f"CODE_MOWER_BUILDER:{vendor}", builder_label, agent_rules.AGENT_RULES_PATH, "600",
                f"code-mower preflight --builder {vendor} --base origin/<base-branch>",
                "code-mower audit-findings --repo owner/repo --pr <N> --sha <PR_HEAD_SHA> --json",
                "git rev-parse HEAD", 'verdict: "BLOCKED"', "findings_available: true", "findings_truncated: false",
                "github-actions[bot]", "CODE_MOWER_AUDIT_PUBLICATION", "CODE_MOWER_AUDIT_RUN",
                "run_id", "comment_id", "body_sha256", "code-mower self-update",
                f"code-mower agent setup --builder {vendor}", "codex-audit-blocked", "claude-audit-blocked",
                "code-mower/gate", "Co-Authored-By:",
            ):
                self.assertIn(required, combined, f"{vendor} docs missing {required!r}")
            fix_loop = guide.split("## 4. Auto-Fix Loop on Blocked Audits", maxsplit=1)[1]
            fix_loop_norm = " ".join(fix_loop.lower().split())
            for phrase in (
                "skip the stale wakeup",
                "remote pr head",
                'verdict: "blocked"',
                "skip editing and do not fall back to older blocked comments",
                'latest verdict is `"unknown"` or missing',
                "exact latest audit run",
                "trusted publisher",
                "blocked` verdict for exact `<pr_head_sha>`",
                "stop and escalate to the maintainer",
                "require `preflight` to exit `0` before pushing",
                "on exit `2` or any other non-zero cli/auth/execution error, **stop without pushing**",
                "needs-claude-audit` and `needs-codex-audit` to be re-applied",
            ):
                self.assertIn(phrase, fix_loop_norm, f"{vendor} fix-loop missing {phrase!r}")
            commit_idx = fix_loop.index("Commit first:")
            preflight_idx = fix_loop.index(f"code-mower preflight --builder {vendor} --base origin/<base-branch>")
            push_idx = fix_loop.index("**Push:**")
            self.assertLess(commit_idx, preflight_idx, f"{vendor} fix-loop must commit before running preflight")
            self.assertLess(preflight_idx, push_idx, f"{vendor} fix-loop must run preflight before pushing")
            for pattern in (
                r"never\s+\*{0,2}self-audit",
                r"never\s+\*{0,2}mutate\s+audit\s+labels",
                r"never\s+\*{0,2}self-approve",
                r"never\s+use\s+`?gh\s+pr\s+merge\s+--admin`?",
            ):
                self.assertRegex(guide.lower(), re.compile(pattern), f"{vendor} guide missing guardrail {pattern}")
            self.assertIn("no blank line", guide.lower())

    def test_builder_vendors_preserve_external_claude_and_codex_auditors(self) -> None:
        identities = [
            audit_labeler_lib.lineage_identity(yaml.safe_load((REPO_ROOT / cfg_path).read_text(encoding="utf-8")))
            for cfg_path in ("code-mower.yml", "src/code_mower/templates/code-mower.example.yml")
        ]
        for vendor, builder_label, _rel_dir, _guide_name, _guide_key in BOTS:
            self.assertTrue(agent_setup.canonicalize_builder(vendor))
            _provider, family = preflight.normalize_builder_vendor(vendor)
            self.assertNotIn(family, {"anthropic", "openai"})
            self.assertIsNotNone(builder_lineage.normalize_builder_trailer_token(vendor))

            valid_msg = f"feat: sample\n\nCODE_MOWER_BUILDER:{vendor}\nCo-Authored-By: Bot <bot@example.invalid>\n"
            self.assertEqual(builder_lineage.extract_commit_builder_trailers(valid_msg), (vendor,))
            prose_after_msg = f"feat: sample\n\nCODE_MOWER_BUILDER:{vendor}\n\nTrailing prose breaks trailer block.\n"
            self.assertEqual(builder_lineage.extract_commit_builder_trailers(prose_after_msg), ())
            for ident in identities:
                label_map = dict(ident.labels)
                self.assertIn(builder_label, label_map)
                resolved = builder_lineage.commit_builder_lanes([valid_msg], trailer_map=dict(ident.trailers))
                self.assertEqual(resolved, frozenset({label_map[builder_label]}))


if __name__ == "__main__":
    unittest.main()
