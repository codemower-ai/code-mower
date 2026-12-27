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

from code_mower import agent_rules, agent_setup, audit_findings, audit_labeler_lib, audit_publication, builder_lineage, config as cm_config, preflight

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
            self.assertEqual(
                (cfg["schema"], cfg["vendor"], cfg["builder_label"], cfg["commit_trailer"], cfg[guide_key], cfg["agent_rules"]),
                ("code_mower.companionBotTrigger.v1", vendor, builder_label, f"CODE_MOWER_BUILDER:{vendor}", f"{rel_dir}/{guide_name}", agent_rules.AGENT_RULES_PATH),
            )
            self.assertTrue((REPO_ROOT / cfg[guide_key]).is_file())
            triggers = {t["id"]: t for t in cfg["triggers"]}
            self.assertEqual(set(triggers), {"fix-blocked-audit", "self-update-cli"})
            fix_t = triggers["fix-blocked-audit"]
            self.assertEqual((fix_t["event"], fix_t["execution_trust_boundary"], fix_t["match"]["pr_labels_all"], set(fix_t["match"]["added_label_in"]), fix_t["match"]["require_default_base_branch"], fix_t["match"]["require_pr_state"], fix_t["stale_event_policy"]), ("pull_request.labeled", {"trusted_runtime": "external_webhook_or_default_branch_pull_request_target", "allow_pr_head_workflow_with_secrets": False, "isolate_verifier_and_push_credentials_from_pr_code": True}, [builder_label], {"codex-audit-blocked", "claude-audit-blocked"}, True, "open", "skip_if_head_sha_mismatch"))
            self.assertEqual(fix_t["head_sha_binding"], {"event_sha_expr": "${PR_HEAD_SHA}", "checkout_pr_branch_first": True, "isolate_checkout_per_wakeup": True, "require_remote_pr_head_match": True, "require_local_head_match": True, "require_live_builder_label_present": True, "require_live_lane_still_blocked": True, "label_settle_retry_seconds": 30})
            self.assertEqual(fix_t["findings_source_guard"], {
                "authoritative_source": "latest_attested_publication_comment",
                "require_workflow_attestation": {
                    "verifier": "code_mower.audit_publication.attested", "verifier_isolation": "trusted_host_install_outside_pr_checkout_python_I",
                    "allow_manual_substitute": False, "flatten_paginated_jobs_into": "run.publication_jobs",
                    "publication_marker": "CODE_MOWER_AUDIT_PUBLICATION", "publication_workflow": audit_publication.WORKFLOW,
                    "receipt_job_binding": "comment_id_and_canonical_metadata_sha256",
                    "audit_run_marker": "CODE_MOWER_AUDIT_RUN", "body_binding_fields": ["run_id", "comment_id", "body_sha256"],
                },
                "require_triggering_lane_verdict": "BLOCKED", "require_no_active_requeue_or_context_change": True,
                "on_superseding_pass_verdict": "skip_without_editing", "on_unknown_missing_unattested_or_superseded_by_direct_verdict": "stop_and_escalate_to_maintainer",
                "require_complete_non_empty_findings": True, "require_findings_truncated_false": True,
                "allow_comment_fallback": False, "on_omitted_truncated_or_ambiguous_findings": "stop_and_escalate_to_maintainer",
            })
            self.assertNotIn("fallback_source", fix_t["findings_source_guard"])
            self.assertIn("CODE_MOWER_AUDIT_PUBLICATION", audit_publication.MARKER)
            self.assertNotIn("commands", fix_t, "fix-blocked-audit must separate wakeup and post-commit commands")
            self.assertEqual(
                fix_t["wakeup_commands"],
                ["gh api repos/${REPO}", "gh api --paginate repos/${REPO}/issues/${PR_NUMBER}/comments", "gh api repos/${REPO}/actions/runs/${RUN_ID}", "gh api --paginate --slurp repos/${REPO}/actions/runs/${RUN_ID}/jobs"],
            )
            findings_cmd = "code-mower audit-findings --repo ${REPO} --pr ${PR_NUMBER} --sha ${PR_HEAD_SHA} --json"
            self.assertIn(findings_cmd, fix_t["optional_inspection_commands"])
            sample_sha = "a" * 40
            findings_argv = [tok.replace("${REPO}", "owner/repo").replace("${PR_NUMBER}", "42").replace("${PR_HEAD_SHA}", sample_sha) for tok in shlex.split(findings_cmd)[2:]]
            with mock.patch.object(audit_findings, "fetch_audit_findings", return_value={"schema": audit_findings.AUDIT_FINDINGS_SCHEMA, "ok": True}) as mock_fetch, redirect_stdout(io.StringIO()):
                self.assertEqual(audit_findings.main(findings_argv), 0)
            mock_fetch.assert_called_once()
            self.assertEqual((mock_fetch.call_args.kwargs["repo"], mock_fetch.call_args.kwargs["pr"], mock_fetch.call_args.kwargs["sha"]), ("owner/repo", "42", sample_sha))

            self.assertEqual((fix_t["post_commit_env"], fix_t["post_commit_execution"]), ({"PREFLIGHT_LANE": "auto"}, {"fail_fast": True, "on_fetch_or_unshallow_error": "stop_without_pushing_and_escalate", "require_preflight_json_head_sha_match": True, "on_preflight_head_sha_mismatch": "stop_without_pushing_and_escalate"}))
            unshallow_cmd = 'set -e; is_shallow="$(git rev-parse --is-shallow-repository)"; [ "$is_shallow" != "true" ] || git fetch --no-tags --unshallow origin'
            fetch_base_cmd = 'git fetch --no-tags origin "+refs/heads/${DEFAULT_BRANCH}:refs/remotes/origin/${DEFAULT_BRANCH}"'
            preflight_cmd = f"code-mower preflight --builder {vendor} --base origin/${{DEFAULT_BRANCH}} --lane ${{PREFLIGHT_LANE}} --json"
            self.assertEqual(fix_t["post_commit_commands"], [unshallow_cmd, fetch_base_cmd, preflight_cmd])
            pf_argv = [tok.replace("${DEFAULT_BRANCH}", "main").replace("${PREFLIGHT_LANE}", "claude") for tok in shlex.split(preflight_cmd)[2:]]
            parsed_pf = preflight._build_parser().parse_args(pf_argv)
            self.assertEqual((parsed_pf.builder, parsed_pf.base, parsed_pf.lane, parsed_pf.json), (vendor, "origin/main", "claude", True))

            upd_t = triggers["self-update-cli"]
            self.assertEqual(upd_t["event"], "schedule")
            setup_cmd = f"code-mower agent setup --builder {vendor}"
            self.assertEqual(upd_t["commands"], [setup_cmd])
            self.assertEqual(upd_t["optional_self_update"], {"command": "code-mower self-update", "when": "pypi_managed_installs_only"})
            parsed_setup = agent_setup._build_parser().parse_args(shlex.split(setup_cmd)[2:])
            self.assertEqual((parsed_setup.command, parsed_setup.builder), ("setup", vendor))

            guardrails = cfg["guardrails"]
            self.assertEqual(guardrails["max_pr_lines"], agent_rules.DEFAULT_MAX_PR_LINES)
            self.assertEqual(guardrails["required_merge_check"], "code-mower/gate")
            self.assertEqual(guardrails["external_auditors"], ["claude", "codex"])
            self.assertIs(guardrails["require_push_remote_matches_pr_head_repo"], True)
            self.assertIs(guardrails["require_preflight_exit_zero_before_push"], True)
            self.assertIs(guardrails["recheck_head_and_blocked_verdict_before_push"], True)
            self.assertEqual(guardrails["push_lease_binding"], "exact_audited_head_sha")
            self.assertEqual(guardrails["preflight_exit_handling"], {"0": "allow_push", "1": "fix_recommit_and_rerun_preflight", "other_nonzero": "stop_without_pushing_and_escalate"})
            self.assertEqual((preflight.EXIT_PASS, preflight.EXIT_BLOCKED, preflight.EXIT_ERROR), (0, 1, 2))
            for flag in ("allow_fork_prs", "allow_self_audit", "allow_audit_label_mutations", "allow_self_approve", "allow_admin_merge_bypass", "allow_repo_workflow_upgrade_prs"):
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
                self.assertNotIn("separate builder identity", readme.lower())
                self.assertNotIn("code-mower upgrade --replace-workflows", readme.lower())
                for dedup_tok in ("fix_round_mentions", ".github/workflows/code-mower-fix-round-dispatch.yml", "DISPATCH_TOKEN", "obsolete workflows", "builder:cursor", "no other `fix_round_mentions` rules remain", "narrow only the cursor rule's label aliases", "skip/exclude prs carrying `builder:grok-bot` in the cursor rule even when `builder:cursor`", "restore **only** `.github/workflows/code-mower-fix-round-dispatch.yml` to its managed baseline", "do not run `--replace-workflows`", "run plain `code-mower upgrade`", "docs/upgrade-existing-repo.md", "actionlint"):
                    self.assertIn(dedup_tok.lower(), readme.lower(), f"grok README missing duplicate-dispatch note {dedup_tok!r}")
            for token in (
                "needs-claude-audit", "needs-codex-audit", "--lane auto", "--lane claude", "--lane codex",
                "PREFLIGHT_LANE=auto", "post_commit_env.PREFLIGHT_LANE",
                "coordinated default-branch upgrade", "driver: local_cli", "docs/upgrade-existing-repo.md", "actionlint",
                "code-mower-audit", "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED=true",
                "CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY", "DISPATCH_TOKEN", "quiet-write token boundaries",
                "*_LABEL_TOKEN", "injects only the single secret selected in the workflow", "no runtime fallback from `*_LABEL_TOKEN` to `DISPATCH_TOKEN`", "populate the exact secret referenced in the generated labeler workflow", "keeping label removals and `<lane>-audit-done` writes quiet",
                "trusted default-branch workflow", "`pull_request_target` on `labeled`", "keep verifier and push credentials strictly isolated out of any job that executes PR code", "review_hygiene", "explicit trusted rearm path", "event-generating push token",
                audit_publication.WORKFLOW, "publication.include_structured_findings: true",
                "Actions: read", "direct-comment repos without verified publication", "context-bound Claude or Codex audits", "require manual handling", "docs/local-audit-runner.md",
            ):
                self.assertIn(token, readme, f"{vendor} README missing {token!r}")
            for required in (
                f"CODE_MOWER_BUILDER:{vendor}", builder_label, agent_rules.AGENT_RULES_PATH, "600",
                f'code-mower preflight --builder {vendor} --base origin/<target-ref> --lane "${{PREFLIGHT_LANE:-auto}}"',
                f'code-mower preflight --builder {vendor} --base origin/<default-branch> --lane "${{PREFLIGHT_LANE:-auto}}" --json',
                'set -e', 'is_shallow="$(git rev-parse --is-shallow-repository)"', '[ "$is_shallow" != "true" ] || git fetch --no-tags --unshallow origin',
                'git fetch --no-tags origin "+refs/heads/<target-ref>:refs/remotes/origin/<target-ref>"',
                'git fetch --no-tags origin "+refs/heads/<default-branch>:refs/remotes/origin/<default-branch>"',
                "gh api repos/owner/repo", "gh api --paginate repos/owner/repo/issues/<N>/comments",
                "gh api repos/owner/repo/actions/runs/<RUN_ID>", "gh api --paginate --slurp repos/owner/repo/actions/runs/<RUN_ID>/jobs",
                "code_mower.audit_publication.attested()", 'run["publication_jobs"]', "python -I",
                "code-mower audit-findings --repo owner/repo --pr <N> --sha <PR_HEAD_SHA> --json",
                "git rev-parse HEAD", '"BLOCKED"', "code_mower.audit_publication.metadata(body)", "findings_truncated is False", "findings_total",
                "CODE_MOWER_AUDIT_PUBLICATION", "CODE_MOWER_AUDIT_RUN",
                "run_id", "comment_id", "body_sha256", "code-mower self-update",
                f"code-mower agent setup --builder {vendor}", "codex-audit-blocked", "claude-audit-blocked",
                "code-mower/gate", "Co-Authored-By:",
            ):
                self.assertIn(required, combined, f"{vendor} docs missing {required!r}")
            fix_loop = guide.split("## 4. Auto-Fix Loop on Blocked Audits", maxsplit=1)[1]
            fix_loop_norm = " ".join(fix_loop.lower().split())
            for banned in ("or its exact two-part check", "code_mower_audit_findings", "complete: true", "origin head:refs/heads/", 'is_shallow="$(git rev-parse --is-shallow-repository)" &&'):
                self.assertNotIn(banned, combined.lower())
            for phrase in (
                "skip the stale wakeup", "remote pr head", "manual substitute", "own isolated clone or `git worktree` (separate working tree and git index — never share a mutable checkout across concurrent claude/codex wakeups", "confirm the pr is still open (`state == open`)",
                "limit automated fix rounds strictly to prs targeting the repository's default branch (`base.ref == default_branch`",
                "reject fork prs (`head.repo.full_name != base.repo.full_name`)", "matches the pr's `head.repo` and `head.ref`",
                f"the live pr still carries `{builder_label}` and `<lane>-audit-blocked` without `<lane>-audit-done` or `needs-<lane>-audit`", "coexists with either `<lane>-audit-done` or `needs-<lane>-audit`", "retry the live label check with a bounded timeout up to 30s", "`code-mower/gate` is not `success`",
                "no newer trusted context/requeue comment supersedes the attested publication",
                'flatten every page\'s `jobs` array from `/actions/runs/<run_id>/jobs` into `run["publication_jobs"]`',
                "trusted, isolated host installation outside the pr checkout",
                "never import from an editable checkout inside the pr workspace",
                "exclusively by calling `code_mower.audit_publication.attested()` directly",
                "receipt_name(metadata, comment_id)", "canonical `code_mower_audit_publication` metadata sha-256",
                "no newer trusted direct-comment verdict (`blocked` or `pass`)",
                'verify its verdict is `"blocked"`', "**skip editing** as superseded",
                'if `"unknown"`, missing, or `attested()` fails, **stop and escalate to the maintainer**',
                "after `attested()` succeeds, extract metadata with `code_mower.audit_publication.metadata(body)` from the `code_mower_audit_publication` payload", "no fallback to older or unattested comments",
                "optional human-readable convenience cli only", "(severity, file, line, finding_id, minimized title)",
                "if a minimized title provides too little detail to verify the defect or write a sound fix without guessing, **stop and escalate to the maintainer**",
                "execute fail-fast (`set -e`): if unshallow or `git fetch` exits non-zero, **stop immediately without running preflight or pushing**",
                "require `preflight` to exit `0` before pushing, extract `head_sha` from the `preflight --json` report, and verify `head_sha == preflighted_sha`",
                "on exit `2` or any other non-zero cli/auth/execution error, **stop without pushing**",
                "immediately before `git push`, re-confirm the **remote** pr state and **local** fix commit separately",
                "the pr is still open (`state == open`), still targets the default branch (`base.ref == default_branch`, catching retargeted prs)",
                f"the **remote** pr head still equals `<pr_head_sha>`, `{builder_label}` and `<lane>-audit-blocked` are still present",
                "**local** `preflighted_sha` matches the `head_sha` reported by `preflight --json` and is a fast-forward descendant of `<pr_head_sha>`",
                'git push --force-with-lease="refs/heads/${pr_branch}:${pr_head_sha}" origin "${preflighted_sha}:refs/heads/${pr_branch}"',
                "clear stale `<lane>-audit-blocked` labels before re-applying `needs-claude-audit` and `needs-codex-audit`",
                "automatic rearm via `pull_request.synchronize` requires pushing with an event-generating github app token or pat (actions' default `github_token` suppresses downstream workflow events)",
            ):
                self.assertIn(phrase, fix_loop_norm, f"{vendor} fix-loop missing {phrase!r}")
            commit_idx = fix_loop.index("Commit first:")
            unshallow_idx = fix_loop.index('git fetch --no-tags --unshallow origin')
            fetch_idx = fix_loop.index('git fetch --no-tags origin "+refs/heads/<default-branch>:refs/remotes/origin/<default-branch>"')
            preflight_idx = fix_loop.index(f'code-mower preflight --builder {vendor} --base origin/<default-branch> --lane "${{PREFLIGHT_LANE:-auto}}" --json')
            push_idx = fix_loop.index("**Push:**")
            self.assertTrue(commit_idx < unshallow_idx < fetch_idx < preflight_idx < push_idx, f"{vendor} fix-loop must commit -> unshallow -> fetch base -> preflight -> push")
            for pattern in (r"never\s+\*{0,2}self-audit", r"never\s+\*{0,2}mutate\s+audit\s+labels", r"never\s+\*{0,2}self-approve", r"never\s+use\s+`?gh\s+pr\s+merge\s+--admin`?"):
                self.assertRegex(guide.lower(), re.compile(pattern), f"{vendor} guide missing guardrail {pattern}")
            self.assertIn("no blank line", guide.lower())
            if vendor == "devin":
                for hygiene_tok in (
                    "## 6. Shared-Workstation & Worktree Hygiene",
                    "`devin/<topic>`",
                    "`devin/<timestamp>-<slug>`",
                    "freshly fetched `origin/<default-branch>`",
                    "Never reset, rebase, check out, prune, remove, or push to another builder's branch or worktree",
                    "fast-forward (`git pull --ff-only`) only when it is already on `main` with a clean working tree",
                    "Background watchers and scheduled jobs must never mutate a shared checkout",
                ):
                    self.assertIn(hygiene_tok, guide, f"devin playbook missing {hygiene_tok!r}")

    def test_attested_publication_comment_and_receipt_roundtrip(self) -> None:
        head_sha, repo_meta = "a" * 40, {"id": 101, "full_name": "owner/repo", "default_branch": "main"}
        value = {
            "schema": audit_publication.SCHEMA, "repository_id": 101, "pr_number": 42, "head_sha_start": head_sha, "head_sha_end": head_sha,
            "lane": "codex", "verdict": "BLOCKED", "created_at": 1_700_000_000, "source_run_id": 400, "source_run_attempt": 1, "source_job_id": 401,
            "findings": [{"finding_id": "F1", "severity": "P1", "file": "src/app.py", "line": 12, "title": "Fix nil check"}], "findings_total": 1, "findings_truncated": False,
        }
        raw_run = {"id": 500, "path": audit_publication.WORKFLOW, "name": audit_publication.WORKFLOW_NAME, "event": "repository_dispatch", "run_attempt": 1, "repository": repo_meta, "head_repository": repo_meta, "head_branch": "main", "head_sha": "b" * 40, "status": "completed", "conclusion": "success"}
        job_pages = [
            {"jobs": [{"run_id": 500, "status": "completed", "conclusion": "success", "name": "publish"}]},
            {"jobs": [{"run_id": 500, "status": "completed", "conclusion": "success", "name": audit_publication.receipt_name(value, 777)}]},
        ]
        body = audit_publication.render(value, raw_run, 777)
        self.assertFalse(audit_publication.attested(body=body, comment_id=777, repo="owner/repo", issue_number=42, head_sha=head_sha, run=raw_run, repository=repo_meta))
        run = {**raw_run, "publication_jobs": [job for page in job_pages for job in page["jobs"]]}
        self.assertTrue(audit_publication.attested(body=body, comment_id=777, repo="owner/repo", issue_number=42, head_sha=head_sha, run=run, repository=repo_meta))
        parsed = audit_publication.metadata(body)
        self.assertEqual((len(parsed["findings"]), parsed["findings_total"], parsed["findings_truncated"], "CODE_MOWER_AUDIT_FINDINGS" in body), (1, 1, False, False))
        self.assertFalse(audit_publication.attested(body=body.replace("Fix nil check", "Tampered"), comment_id=777, repo="owner/repo", issue_number=42, head_sha=head_sha, run=run, repository=repo_meta))
        bad_run = {**raw_run, "publication_jobs": [{**job_pages[1]["jobs"][0], "name": f"Local audit pr=42 comment=777 digest={'0' * 64}"}]}
        self.assertFalse(audit_publication.attested(body=body, comment_id=777, repo="owner/repo", issue_number=42, head_sha=head_sha, run=bad_run, repository=repo_meta))

    def test_builder_vendors_preserve_external_claude_and_codex_auditors(self) -> None:
        identities = [
            audit_labeler_lib.lineage_identity(cm_config.load_repo_config(REPO_ROOT)),
            audit_labeler_lib.lineage_identity(
                yaml.safe_load((REPO_ROOT / "src/code_mower/templates/code-mower.example.yml").read_text(encoding="utf-8"))
            ),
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
