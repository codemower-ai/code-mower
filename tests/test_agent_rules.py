from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from code_mower import (
    agent_rules,
    cli as code_mower_cli,
    init as code_mower_init,
    migration as code_mower_migration,
    participants as code_mower_participants,
)
from code_mower.config import ConfigError, load_config

ROOT = Path(__file__).resolve().parents[1]
REUSABLE_WORKFLOW_PATH = ROOT / ".github/workflows/code-mower-gate-reusable.yml"
STARTER_CONFIG = ROOT / "src/code_mower/templates/code-mower.example.yml"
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

    def test_init_wiring_emits_agent_rules_and_optional_thin_caller(self) -> None:
        cfg = load_config(STARTER_CONFIG)
        repo_cfg = load_config(ROOT / "code-mower.yml")
        plan = code_mower_init.render_init_plan(
            cfg, profile_id="deep_review", package_mode=True, repo_root=None, reusable_gate_ref="v1.8.0", use_github_app_token=True
        )
        self.assertIn("CODE_MOWER_APP_ID", plan.data["required_secrets"])
        self.assertIn("CODE_MOWER_APP_PRIVATE_KEY", plan.data["required_secrets"])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            result = code_mower_init.apply_init_plan(plan, out, source_root=ROOT)
            self.assertNotIn(str(out / agent_rules.AGENT_RULES_PATH), result["placeholder_files"])
            req_secrets_txt = (out / "required-secrets.txt").read_text(encoding="utf-8")
            self.assertIn("CODE_MOWER_APP_ID", req_secrets_txt)
            self.assertIn("CODE_MOWER_APP_PRIVATE_KEY", req_secrets_txt)
            self.assertEqual((out / agent_rules.AGENT_RULES_PATH).read_text(encoding="utf-8"), agent_rules.render_agent_rules_markdown())
            self.assertEqual(
                (out / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"),
                agent_rules.render_thin_gate_caller_workflow(
                    reusable_ref="v1.8.0", use_github_app_token=True, lane_profile="deep_review",
                    author_env_vars=("CODEX_BOT_AUTHORS", "CLAUDE_AUDIT_BOT_AUTHORS"),
                ),
            )
            # Real standalone-gate migration of ROOT preserves App token and validates JSON env parity
            plan_root_migrated = code_mower_init.render_init_plan(
                repo_cfg, profile_id="recommended", package_mode=True, repo_root=ROOT, reusable_gate_ref="v1.8.0"
            )
            self.assertIn("CODE_MOWER_APP_ID", plan_root_migrated.data["required_secrets"])
            gate_root_migrated = next(e for e in plan_root_migrated.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("use_github_app_token: true", gate_root_migrated["rendered_text"])
            self.assertIn("CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}", gate_root_migrated["rendered_text"])
            plan_root_optout = code_mower_init.render_init_plan(
                repo_cfg, profile_id="recommended", package_mode=True, repo_root=ROOT, reusable_gate_ref="v1.8.0", use_github_app_token=False
            )
            self.assertNotIn("CODE_MOWER_APP_ID", plan_root_optout.data["required_secrets"])
            # Dynamic 3-lane author vars on fresh install
            cfg_3lane = {**cfg, "lanes": {**cfg["lanes"], "greptile": {**cfg["lanes"]["greptile"], "merge_authority": True, "informational": False}}}
            plan_3lane_fresh = code_mower_init.render_init_plan(
                cfg_3lane, profile_id="deep_review", package_mode=True, repo_root=None, reusable_gate_ref="v1.8.0"
            )
            gate_3lane_fresh = next(e for e in plan_3lane_fresh.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("toJSON(vars.GREPTILE_BOT_AUTHORS || '')", gate_3lane_fresh["rendered_text"])
            self.assertNotIn("CODE_MOWER_APP_ID", plan_3lane_fresh.data["required_secrets"])
            # CLI regression: --reusable-gate-ref value must not be mistaken for a positional config path
            (out / "code-mower.yml").write_text(STARTER_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            prev_cwd, buf = Path.cwd(), io.StringIO()
            try:
                os.chdir(out)
                with contextlib.redirect_stdout(buf):
                    rc = code_mower_cli.main(["init", "--reusable-gate-ref", "v1.8.0", "--dry-run", "--json"])
            finally:
                os.chdir(prev_cwd)
            self.assertEqual(rc, 0)
            cli_plan = json.loads(buf.getvalue())
            self.assertEqual(cli_plan["config_source"]["kind"], "explicit_repository_config")
            gate_entries = [e for e in cli_plan["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml"]
            self.assertEqual(gate_entries[0]["source"], "thin-reusable-gate-caller")
            self.assertEqual(gate_entries[0]["reusable_ref"], "v1.8.0")
        no_rules = code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, include_agent_rules=False)
        self.assertNotIn(agent_rules.AGENT_RULES_PATH, {e["path"] for e in no_rules.data["generated_files"]})
        with self.assertRaises(ConfigError):
            code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, reusable_gate_ref="main")
        with self.assertRaises(ConfigError):
            code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, use_github_app_token=True)
        for info_ref in ("main", "v1.8.0"):
            with self.subTest(info_ref=info_ref), self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg, profile_id="privacy", package_mode=True, repo_root=ROOT, reusable_gate_ref=info_ref)

        # setup-drift & init --apply must preserve thin reusable gate selection; explicit --profile recommended wins
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            code_mower_init.apply_init_plan(plan, repo, source_root=ROOT)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            report = code_mower_migration.render_setup_drift_report(repo_path=repo)
            self.assertEqual(report["profile"], "deep_review")
            gate_row = next(f for f in report["files"] if f["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual(gate_row["classification"], "same")
            explicit_rec = code_mower_migration.render_setup_drift_report(repo_path=repo, profile="recommended")
            self.assertEqual(explicit_rec["profile"], "recommended")
            rec_gate = next(f for f in explicit_rec["files"] if f["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual(rec_gate["classification"], "differs")
            # init --apply without --reusable-gate-ref or --profile preserves thin caller, profile & App token
            staged_dir, bumped_dir, override_dir = Path(tmp) / "staged", Path(tmp) / "bumped", Path(tmp) / "override"
            prev_cwd = Path.cwd()
            try:
                os.chdir(repo)
                with contextlib.redirect_stdout(io.StringIO()):
                    regen_rc = code_mower_cli.main([
                        "init", "code-mower.yml",
                        "--apply", "--output-dir", str(staged_dir), "--skip-actionlint", "--json",
                    ])
                    bump_rc = code_mower_cli.main([
                        "init", "code-mower.yml", "--reusable-gate-ref", "v1.8.1",
                        "--apply", "--output-dir", str(bumped_dir), "--skip-actionlint", "--json",
                    ])
                    override_rc = code_mower_cli.main([
                        "init", "code-mower.yml", "--reusable-gate-ref", "v1.8.1",
                        "--no-use-github-app-token", "--profile", "recommended",
                        "--apply", "--output-dir", str(override_dir), "--skip-actionlint", "--json",
                    ])
            finally:
                os.chdir(prev_cwd)
            self.assertEqual((regen_rc, bump_rc, override_rc), (0, 0, 0))
            self.assertEqual(
                (staged_dir / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"),
                (repo / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"),
            )
            bumped_gate = (bumped_dir / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8")
            self.assertIn("code-mower-gate-reusable.yml@v1.8.1", bumped_gate)
            self.assertIn('runtime_ref: "v1.8.1"', bumped_gate)
            self.assertIn('lane_profile: "deep_review"', bumped_gate)
            self.assertIn("use_github_app_token: true", bumped_gate)
            self.assertIn("CODE_MOWER_APP_ID", (bumped_dir / "required-secrets.txt").read_text(encoding="utf-8"))
            override_gate = (override_dir / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8")
            self.assertIn('lane_profile: "recommended"', override_gate)
            self.assertIn("use_github_app_token: false", override_gate)
            self.assertNotIn("CODE_MOWER_APP_ID", override_gate)
            self.assertNotIn("CODE_MOWER_APP_ID", (override_dir / "required-secrets.txt").read_text(encoding="utf-8"))

            # --easy preserves detected lane_profile on upgrades; fresh install falls back to recommended; unknown detected profile fails closed
            self.assertEqual(code_mower_init._resolve_effective_profile_id(cfg, "recommended", {"lane_profile": "deep_review"}), "recommended")
            self.assertEqual(code_mower_init._resolve_effective_profile_id(cfg, None, {"lane_profile": "deep_review"}), "deep_review")
            self.assertEqual(code_mower_init._resolve_effective_profile_id(cfg, None, None), "recommended")
            with self.assertRaises(ConfigError):
                code_mower_init._resolve_effective_profile_id(cfg, None, {"lane_profile": "unknown"})
            easy_buf, fresh_buf, interactive_buf = io.StringIO(), io.StringIO(), io.StringIO()
            fresh_dir = Path(tmp) / "fresh"
            fresh_dir.mkdir()
            seen_picker_profiles: list[str] = []
            orig_picker_init = code_mower_participants.picker_initial_participants

            def _capture_picker(config_arg, *, profile: str = "recommended"):
                seen_picker_profiles.append(profile)
                return orig_picker_init(config_arg, profile=profile)

            try:
                os.chdir(repo)
                with contextlib.redirect_stdout(easy_buf):
                    easy_rc = code_mower_cli.main(["init", "--easy", "--json"])
                with (
                    mock.patch.object(code_mower_participants, "picker_initial_participants", side_effect=_capture_picker),
                    mock.patch.object(code_mower_participants, "pick_participants", side_effect=lambda initial: tuple(initial)),
                    contextlib.redirect_stdout(interactive_buf),
                ):
                    interactive_rc = code_mower_cli.main(["init", "code-mower.yml", "--interactive", "--json"])
                os.chdir(fresh_dir)
                with contextlib.redirect_stdout(fresh_buf):
                    fresh_rc = code_mower_cli.main(["init", "--easy", "--json"])
            finally:
                os.chdir(prev_cwd)
            self.assertEqual((easy_rc, interactive_rc, fresh_rc), (0, 0, 0))
            self.assertEqual(json.loads(easy_buf.getvalue())["profile"]["id"], "deep_review")
            self.assertEqual(json.loads(fresh_buf.getvalue())["profile"]["id"], "recommended")
            self.assertEqual(seen_picker_profiles, ["deep_review"])
            self.assertEqual(json.loads(interactive_buf.getvalue())["profile"]["id"], "deep_review")
            # Invalid UTF-8 in legacy gate workflow must not crash thin-caller detection or setup-drift
            bad_utf8_repo = Path(tmp) / "bad-utf8"
            (bad_utf8_repo / ".github/workflows").mkdir(parents=True)
            (bad_utf8_repo / "code-mower.yml").write_text((ROOT / "code-mower.yml").read_text(encoding="utf-8"), encoding="utf-8")
            (bad_utf8_repo / ".github/workflows/code-mower-gate.yml").write_bytes(b"\xff\xfeinvalid-utf8")
            self.assertIsNone(code_mower_init._detect_existing_reusable_gate(bad_utf8_repo))
            subprocess.run(["git", "init", "-q"], cwd=bad_utf8_repo, check=True)
            subprocess.run(["git", "add", "."], cwd=bad_utf8_repo, check=True)
            bad_drift = code_mower_migration.render_setup_drift_report(repo_path=bad_utf8_repo)
            self.assertEqual(bad_drift["profile"], "recommended")

    def test_reusable_gate_workflow_schema_actionlint_and_runtime_behaviors(self) -> None:
        text = REUSABLE_WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertNotIn("github.workflow_sha", text)
        parsed = yaml.safe_load(text)
        wf_call = (parsed.get("on") or parsed.get(True))["workflow_call"]
        self.assertTrue(wf_call["inputs"]["runtime_ref"]["required"])
        self.assertEqual(wf_call["inputs"]["head_sha"]["type"], "string")
        self.assertEqual(wf_call["inputs"]["lane_profile"]["default"], "recommended")
        self.assertEqual(wf_call["inputs"]["use_github_app_token"]["type"], "boolean")
        self.assertEqual(wf_call["inputs"]["enable_auto_merge"]["type"], "boolean")
        self.assertTrue(wf_call["inputs"]["enable_auto_merge"]["default"])
        for key in ("claude_audit_bot_authors", "codex_audit_bot_authors", "audit_bot_authors_json"):
            self.assertEqual(wf_call["inputs"][key]["type"], "string")
        for sec in ("CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY", "CODE_MOWER_GATE_AUTOMERGE_TOKEN", "DISPATCH_TOKEN"):
            self.assertIn(sec, wf_call["secrets"])
        # Concurrency separates synchronize events from labeled/unlabeled events on the same PR head
        conc_group = parsed["jobs"]["gate"]["concurrency"]["group"]
        self.assertIn("github.event.action == 'synchronize'", conc_group)
        self.assertIn("sync-{0}-{1}", conc_group)
        # Runtime Python & package dependencies are explicitly provisioned before evaluation
        gate_steps = parsed["jobs"]["gate"]["steps"]
        self.assertTrue(any(str(s.get("uses") or "").startswith("actions/setup-python@") for s in gate_steps))
        self.assertTrue(any("pip install" in str(s.get("run") or "") and "runtime" in str(s.get("run") or "") for s in gate_steps))
        self.assertEqual(gate_steps[-1]["env"]["CODE_MOWER_GATE_ENABLE_AUTO_MERGE"], "${{ inputs.enable_auto_merge && 'true' || 'false' }}")
        # Optional GitHub App token step checks secrets non-fatally and falls back to github.token
        app_check = next(s for s in gate_steps if s.get("id") == "app-token-check")
        app_mint = next(s for s in gate_steps if s.get("id") == "app-token")
        self.assertEqual(app_check["if"], "inputs.use_github_app_token")
        self.assertEqual(app_mint["if"], "steps.app-token-check.outputs.enabled == 'true'")
        self.assertTrue(app_mint.get("continue-on-error"))
        self.assertEqual(gate_steps[-1]["env"]["GH_TOKEN"], "${{ steps.app-token.outputs.token || github.token }}")
        with tempfile.TemporaryDirectory() as app_tmp:
            out_file = Path(app_tmp) / "github_output.txt"
            for has_id, has_key, expect_enabled in (("true", "true", "true"), ("false", "false", "false"), ("true", "false", "false")):
                out_file.write_text("", encoding="utf-8")
                chk = subprocess.run(
                    ["bash", "-c", app_check["run"]],
                    env={**os.environ, "HAS_APP_ID": has_id, "HAS_APP_PRIVATE_KEY": has_key, "GITHUB_OUTPUT": str(out_file)},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(chk.returncode, 0, msg=(has_id, has_key))
                self.assertEqual(out_file.read_text(encoding="utf-8").strip(), f"enabled={expect_enabled}")

        validate_step = parsed["jobs"]["gate"]["steps"][0]["run"]
        for ref, expect_rc in (("v1.8.0", 0), (VALID_SHA, 0), ("main", 1), ("v1.8.0\nevil", 1)):
            proc = subprocess.run(["bash", "-c", validate_step], env={**os.environ, "RUNTIME_REF": ref}, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, expect_rc, msg=ref)
        gate_run = parsed["jobs"]["gate"]["steps"][-1]["run"]
        py_src = gate_run.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        compile(py_src, str(REUSABLE_WORKFLOW_PATH), "exec")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            bin_dir, posted, merges = td / "bin", td / "posted.json", td / "merges.json"
            comment_post, merge_count = td / "comment_post.json", td / "merge_count.txt"
            bin_dir.mkdir()
            sha, prev_sha = VALID_SHA, "a" * 40
            gh_bin = bin_dir / "gh"
            gh_bin.write_text(
                f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\nargs = sys.argv[1:]\n"
                f"if args[:2] == ['pr', 'merge']:\n"
                f"  cnt_p = Path({str(merge_count)!r})\n"
                f"  n = (int(cnt_p.read_text()) if cnt_p.exists() else 0) + 1; cnt_p.write_text(str(n))\n"
                f"  Path({str(merges)!r}).write_text(json.dumps(args))\n"
                f"  fail_mode = os.environ.get('MOCK_MERGE_FAIL_ONCE', '')\n"
                f"  if fail_mode == 'transient' and n == 1: print('Pull request is unstable', file=sys.stderr); sys.exit(1)\n"
                f"  if fail_mode == 'permanent': print('branch protection refused', file=sys.stderr); sys.exit(1)\n"
                f"  sys.exit(0)\n"
                f"if '-X' in args and 'POST' in args:\n"
                f"  ep_post = next((a for a in args if a.startswith('repos/')), '')\n"
                f"  if '/comments' in ep_post: Path({str(comment_post)!r}).write_text(sys.stdin.read()); sys.exit(0)\n"
                f"  Path({str(posted)!r}).write_text(json.dumps(args)); sys.exit(0)\n"
                f"if args[:2] == ['api', 'graphql']:\n"
                f"  gql = os.environ.get('MOCK_GQL_OVERRIDE', '')\n"
                f"  if gql == 'owner': print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':{{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'PullRequestCommit','commit':{{'oid':{sha!r}}}}},{{'__typename':'LabeledEvent','createdAt':'2026-01-01T00:02:00Z','actor':{{'__typename':'User','login':'owner'}},'label':{{'name':'gate:override'}}}}]}}}}}}}}}})); sys.exit(0)\n"
                f"  if gql == 'stale_commit': print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':{{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'LabeledEvent','createdAt':'2026-01-01T00:02:00Z','actor':{{'__typename':'User','login':'owner'}},'label':{{'name':'gate:override'}}}},{{'__typename':'PullRequestCommit','commit':{{'oid':{sha!r}}}}}]}}}}}}}}}})); sys.exit(0)\n"
                f"  if gql == 'stale_restored': print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':{{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'LabeledEvent','createdAt':'2026-01-01T00:01:00Z','actor':{{'__typename':'User','login':'owner'}},'label':{{'name':'gate:override'}}}},{{'__typename':'HeadRefRestoredEvent','createdAt':'2026-01-01T00:02:00Z'}}]}}}}}}}}}})); sys.exit(0)\n"
                f"  if gql == 'no_head': print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':{{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'HeadRefRestoredEvent','createdAt':'2026-01-01T00:01:00Z'}},{{'__typename':'LabeledEvent','createdAt':'2026-01-01T00:02:00Z','actor':{{'__typename':'User','login':'owner'}},'label':{{'name':'gate:override'}}}}]}}}}}}}}}})); sys.exit(0)\n"
                f"  if gql == 'no_head_rando': print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':{{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'LabeledEvent','createdAt':'2026-01-01T00:02:00Z','actor':{{'__typename':'User','login':'rando'}},'label':{{'name':'gate:override'}}}}]}}}}}}}}}})); sys.exit(0)\n"
                f"  if gql == 'head_no_ov': print(json.dumps({{'data':{{'repository':{{'pullRequest':{{'timelineItems':{{'pageInfo':{{'hasPreviousPage':False,'startCursor':''}},'nodes':[{{'__typename':'PullRequestCommit','commit':{{'oid':{sha!r}}}}}]}}}}}}}}}})); sys.exit(0)\n"
                f"  if gql == 'errors': print(json.dumps({{'errors':[{{'message':'boom'}}]}})); sys.exit(0)\n"
                f"  sys.exit(1)\n"
                f"ep = next((a for a in args if a.startswith('repos/')), '')\n"
                f"lbls = [n for n in os.environ.get('MOCK_LABELS', 'claude-audit-done').split(',') if n]\n"
                f"if '/compare/' in ep: print(os.environ.get('MOCK_HISTORY_REWRITE', 'ahead'))\n"
                f"elif ep.endswith('/pulls/42'): print(json.dumps({{'number':42,'state':'open','commits':1,'auto_merge':{{'merge_method':'squash'}} if os.environ.get('MOCK_AUTOMERGE') == '1' else None,'base':{{'repo':{{'full_name':'owner/repo'}}}},'head':{{'sha':{sha!r},'ref':'feat/x','repo':{{'full_name':'owner/repo'}}}},'user':{{'login':'dev'}},'labels':[{{'name':n}} for n in lbls]}}))\n"
                f"elif ep.endswith('/pulls') and 'head=owner:feat/x' in args: print(json.dumps([{{'number':42}}]))\n"
                f"elif '/labels' in ep: print(json.dumps([[{{'name':n}} for n in lbls]]))\n"
                f"elif '/timeline' in ep:\n"
                f"  if os.environ.get('MOCK_TIMELINE_FAIL') == '1': sys.exit(1)\n"
                f"  if os.environ.get('MOCK_TIMELINE_FAIL') == 'malformed': print('{{not-json'); sys.exit(0)\n"
                f"  mode = os.environ.get('MOCK_OVERRIDE', '')\n"
                f"  if os.environ.get('MOCK_HISTORY_REWRITE'): print(json.dumps([[{{'event':'head_ref_force_pushed','commit_id':{sha!r},'created_at':'2026-01-01T00:02:00Z'}}]]))\n"
                f"  elif mode == 'owner': print(json.dumps([[{{'event':'committed','sha':{sha!r},'created_at':'2026-01-01T00:00:00Z'}},{{'event':'labeled','created_at':'2026-01-01T00:01:00Z','actor':{{'login':'owner'}},'label':{{'name':'gate:override'}}}}]]))\n"
                f"  elif mode == 'stale': print(json.dumps([[{{'event':'labeled','created_at':'2026-01-01T00:00:00Z','actor':{{'login':'owner'}},'label':{{'name':'gate:override'}}}},{{'event':'committed','sha':{sha!r},'created_at':'2026-01-01T00:01:00Z'}}]]))\n"
                f"  elif mode == 'nonowner': print(json.dumps([[{{'event':'labeled','created_at':'2026-01-01T00:01:00Z','actor':{{'login':'rando'}},'label':{{'name':'gate:override'}}}}]]))\n"
                f"  elif mode == 'commit_no_ts': print(json.dumps([[{{'event':'committed','sha':{sha!r},'committer':{{'date':'2026-01-01T00:00:00Z'}}}}]]))\n"
                f"  else: print('[]')\n"
                f"elif '/comments' in ep:\n"
                f"  if os.environ.get('MOCK_COMMENTS_FAIL') == '1': sys.exit(1)\n"
                f"  cs = [{{'id':101,'created_at':'2026-01-01T00:00:00Z','user':{{'login':'custom-claude-bot'}},'body':'Head SHA: `{sha}`\\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->'}}]\n"
                f"  if os.environ.get('MOCK_HISTORY_REWRITE'): cs.insert(0, {{'id':100,'created_at':'2026-01-01T00:00:00Z','user':{{'login':'custom-claude-bot'}},'body':'Head SHA: `{prev_sha}`\\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->'}})\n"
                f"  if os.environ.get('MOCK_SAAS_COMMENT') == '1': cs.append({{'id':102,'created_at':'2026-01-01T00:00:01Z','user':{{'login':'greptile-audit-bot[bot]'}},'body':'Head SHA: `{sha}`\\n<!-- GREPTILE_AUDIT_STATE: greptile-audit-done -->'}})\n"
                f"  print(json.dumps(cs))\n"
                f"elif '/commits?' in ep: print(json.dumps([{{'sha':{sha!r},'commit':{{'message':'feat: x' if os.environ.get('MOCK_NO_TRAILER') == '1' else 'feat: x\\n\\nCODE_MOWER_BUILDER:codex'}}}}]))\n"
                f"elif '/actions/runs?' in ep:\n"
                f"  if os.environ.get('MOCK_RUNS_FAIL') == '1': sys.exit(1)\n"
                f"  if 'status=in_progress' in ep and os.environ.get('MOCK_INFLIGHT') == '1': print(json.dumps({{'total_count':1,'workflow_runs':[{{'id':77,'status':'in_progress','path':'.github/workflows/local-cli-audit.yml','head_sha':{sha!r},'created_at':'2026-01-01T00:05:00Z','pull_requests':[{{'number':42,'head':{{'sha':{sha!r}}}}}]}}]}}))\n"
                f"  else: print(json.dumps({{'total_count':0,'workflow_runs':[]}}))\n"
                f"elif '/actions/runs/77/jobs' in ep: print(json.dumps({{'jobs':[{{'name':'Claude audit','status':'in_progress','created_at':'2026-01-01T00:05:00Z'}}]}}))\n"
                f"else: print('[]')\n",
                encoding="utf-8",
            )
            gh_bin.chmod(0o755)
            base_env = {
                **os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "PYTHONPATH": str(ROOT / "src"),
                "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "99", "GH_TOKEN": "tok",
                "INPUT_PR_NUMBER": "42", "INPUT_HEAD_SHA": sha, "INPUT_LANE_PROFILE": "recommended", "INPUT_POLICY_PROFILE": "team",
                "INPUT_CLAUDE_AUDIT_BOT_AUTHORS": "custom-claude-bot", "CALLER_CONFIG_PATH": str(ROOT / "code-mower.yml"),
            }
            # 1) Custom bot author + auto-merge label queues head-pinned merge
            ok = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_LABELS": "claude-audit-done,code-mower:auto-merge"}, text=True, capture_output=True, check=False)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("state=success", posted.read_text(encoding="utf-8"))
            self.assertIn("--match-head-commit", merges.read_text(encoding="utf-8"))
            # 2) Queued auto-merge without label revokes auto-merge
            merges.unlink()
            rev = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_AUTOMERGE": "1"}, text=True, capture_output=True, check=False)
            self.assertEqual(rev.returncode, 0, rev.stderr)
            self.assertIn("--disable-auto", merges.read_text(encoding="utf-8"))
            # 3) Branch-based workflow_run fallback resolves PR #42 when pr_number is empty
            br_env = {**base_env, "INPUT_PR_NUMBER": "", "INPUT_HEAD_SHA": "", "WORKFLOW_RUN_HEAD_SHA": "b" * 40, "WORKFLOW_RUN_HEAD_BRANCH": "feat/x", "WORKFLOW_RUN_HEAD_REPOSITORY": "owner/repo"}
            br = subprocess.run([sys.executable, "-c", py_src], env=br_env, text=True, capture_output=True, check=False)
            self.assertEqual(br.returncode, 0, br.stderr)
            self.assertIn("state=success", posted.read_text(encoding="utf-8"))
            # 4) Stale dispatched head_sha fails closed on expected SHA
            stale_sha = "f" * 40
            sh = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "INPUT_HEAD_SHA": stale_sha}, text=True, capture_output=True, check=False)
            self.assertEqual(sh.returncode, 0, sh.stderr)
            self.assertIn(f"statuses/{stale_sha}", posted.read_text(encoding="utf-8"))
            self.assertIn("state=failure", posted.read_text(encoding="utf-8"))
            # 5) Owner-authorized revision-bound gate:override (owner passes; stale & non-owner fail closed)
            for mode, expect in (("owner", "state=success"), ("stale", "state=failure"), ("nonowner", "state=failure")):
                ov = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_LABELS": "gate:override", "MOCK_OVERRIDE": mode}, text=True, capture_output=True, check=False)
                self.assertEqual(ov.returncode, 0, ov.stderr)
                self.assertIn(expect, posted.read_text(encoding="utf-8"), msg=mode)
            # 5b) GraphQL timelineItems preferred over truncated REST timeline (and GraphQL errors fall back to REST)
            for gql_mode, rest_mode, expect in (("owner", "", "state=success"), ("stale_commit", "owner", "state=failure"), ("stale_restored", "owner", "state=failure"), ("head_no_ov", "owner", "state=failure"), ("no_head", "owner", "state=success"), ("no_head", "commit_no_ts", "state=failure"), ("no_head_rando", "owner", "state=failure"), ("no_head", "", "state=failure"), ("errors", "owner", "state=success")):
                ov = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_LABELS": "gate:override", "MOCK_GQL_OVERRIDE": gql_mode, "MOCK_OVERRIDE": rest_mode}, text=True, capture_output=True, check=False)
                self.assertEqual(ov.returncode, 0, ov.stderr)
                self.assertIn(expect, posted.read_text(encoding="utf-8"), msg=f"{gql_mode}/{rest_mode}")
            # 5b) _owner_surface_config parity: gate_override_label: null / auto_merge_label: "" restore defaults; gate_override_label: "" disables override
            base_cfg_txt = (ROOT / "code-mower.yml").read_text(encoding="utf-8")
            null_cfg = td / "null-cfg.yml"
            null_cfg.write_text(base_cfg_txt.replace('gate_override_label: "gate:override"', 'gate_override_label: null\n  auto_merge_label: ""', 1), encoding="utf-8")
            merges.unlink(missing_ok=True)
            ov_null = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "CALLER_CONFIG_PATH": str(null_cfg), "MOCK_LABELS": "gate:override,code-mower:auto-merge", "MOCK_OVERRIDE": "owner"}, text=True, capture_output=True, check=False)
            self.assertEqual(ov_null.returncode, 0, ov_null.stderr)
            self.assertIn("state=success", posted.read_text(encoding="utf-8"))
            self.assertIn("--match-head-commit", merges.read_text(encoding="utf-8"))
            empty_cfg = td / "empty-cfg.yml"
            empty_cfg.write_text(base_cfg_txt.replace('gate_override_label: "gate:override"', 'gate_override_label: ""', 1), encoding="utf-8")
            ov_disabled = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "CALLER_CONFIG_PATH": str(empty_cfg), "MOCK_LABELS": "gate:override", "MOCK_OVERRIDE": "owner"}, text=True, capture_output=True, check=False)
            self.assertEqual(ov_disabled.returncode, 0, ov_disabled.stderr)
            self.assertIn("state=pending", posted.read_text(encoding="utf-8"))
            # 6) In-flight replacement audit run keeps gate pending; unknown lane_profile fails closed
            inflight = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_INFLIGHT": "1"}, text=True, capture_output=True, check=False)
            self.assertEqual(inflight.returncode, 0, inflight.stderr)
            self.assertIn("state=pending", posted.read_text(encoding="utf-8"))
            self.assertIn("audit in flight: Claude", inflight.stdout)
            bad_prof = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "INPUT_LANE_PROFILE": "nonexistent"}, text=True, capture_output=True, check=False)
            self.assertEqual(bad_prof.returncode, 0, bad_prof.stderr)
            self.assertIn("state=failure", posted.read_text(encoding="utf-8"))
            # 7) Bounded auto-merge retry: transient failure retries & succeeds; permanent refusal stops after 1 attempt
            merge_count.unlink(missing_ok=True)
            tr = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_LABELS": "claude-audit-done,code-mower:auto-merge", "MOCK_MERGE_FAIL_ONCE": "transient", "CODE_MOWER_GATE_AUTOMERGE_RETRY_DELAY": "0"}, text=True, capture_output=True, check=False)
            self.assertEqual(tr.returncode, 0, tr.stderr)
            self.assertEqual(merge_count.read_text(encoding="utf-8"), "2")
            self.assertIn("merge request accepted", tr.stdout)
            merge_count.unlink(missing_ok=True)
            perm = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_LABELS": "claude-audit-done,code-mower:auto-merge", "MOCK_MERGE_FAIL_ONCE": "permanent", "CODE_MOWER_GATE_AUTOMERGE_RETRY_DELAY": "0"}, text=True, capture_output=True, check=False)
            self.assertEqual(perm.returncode, 0, perm.stderr)
            self.assertEqual(merge_count.read_text(encoding="utf-8"), "1")
            self.assertIn("auto-merge was refused", perm.stdout)
            # 8) History-rewrite notice posted only when previously audited head diverged (not when ahead)
            comment_post.unlink(missing_ok=True)
            hw_ahead = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_HISTORY_REWRITE": "ahead"}, text=True, capture_output=True, check=False)
            self.assertEqual(hw_ahead.returncode, 0, hw_ahead.stderr)
            self.assertFalse(comment_post.exists())
            hw_div = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_HISTORY_REWRITE": "diverged"}, text=True, capture_output=True, check=False)
            self.assertEqual(hw_div.returncode, 0, hw_div.stderr)
            self.assertIn(f"CODE_MOWER_HISTORY_REWRITE_WARNING previous={prev_sha} current={sha}", comment_post.read_text(encoding="utf-8"))
            # 9) saas_event merge-authority lane preserves _gate_lane_entry default bot authors & parity with standalone gate
            saas_cfg_txt = STARTER_CONFIG.read_text(encoding="utf-8").replace(
                "  greptile:\n    type: audit\n    driver: saas_event\n    provider: greptile\n    adapter: greptile\n    informational: true\n",
                "  greptile:\n    type: audit\n    driver: saas_event\n    provider: greptile\n    adapter: greptile\n    merge_authority: true\n    informational: false\n",
                1,
            )
            saas_cfg_path = td / "saas-merge-cfg.yml"
            saas_cfg_path.write_text(saas_cfg_txt, encoding="utf-8")
            saas_run = subprocess.run(
                [sys.executable, "-c", py_src],
                env={
                    **base_env,
                    "CALLER_CONFIG_PATH": str(saas_cfg_path),
                    "INPUT_LANE_PROFILE": "deep_review",
                    "MOCK_LABELS": "claude-audit-done,greptile-audit-done",
                    "MOCK_SAAS_COMMENT": "1",
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(saas_run.returncode, 0, saas_run.stderr)
            self.assertIn("state=success", posted.read_text(encoding="utf-8"), saas_run.stdout)
            # 9) Builder identity projection parity: audit-lane builder labels match _author_exclusion_payload
            proj_cfg_path = td / "proj-cfg.yml"
            proj_cfg_path.write_text(base_cfg_txt.replace("    builder:codex: codex\n", "", 1), encoding="utf-8")
            proj_run = subprocess.run(
                [sys.executable, "-c", py_src],
                env={**base_env, "CALLER_CONFIG_PATH": str(proj_cfg_path), "MOCK_NO_TRAILER": "1", "MOCK_LABELS": "builder:codex,claude-audit-done"},
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(proj_run.returncode, 0, proj_run.stderr)
            self.assertIn("state=success", posted.read_text(encoding="utf-8"))
            # 10) Active audit-run check failure fails closed to pending instead of letting prior verdict pass
            runs_fail = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_RUNS_FAIL": "1"}, text=True, capture_output=True, check=False)
            self.assertEqual(runs_fail.returncode, 0, runs_fail.stderr)
            self.assertIn("state=pending", posted.read_text(encoding="utf-8"))
            self.assertIn("unable to verify in-flight audit runs", runs_fail.stdout)
            # 11) Evaluation failure still revokes unauthorized queued auto-merge before publishing failure
            merges.unlink(missing_ok=True)
            eval_fail = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_COMMENTS_FAIL": "1", "MOCK_AUTOMERGE": "1"}, text=True, capture_output=True, check=False)
            self.assertEqual(eval_fail.returncode, 0, eval_fail.stderr)
            self.assertIn("state=failure", posted.read_text(encoding="utf-8"))
            self.assertIn("--disable-auto", merges.read_text(encoding="utf-8"))
            # 11b) Timeline API failure or malformed JSON fails closed (publishes failure, revokes auto-merge, exits non-zero)
            for tl_mode in ("1", "malformed"):
                merges.unlink(missing_ok=True)
                posted.unlink(missing_ok=True)
                tl_fail = subprocess.run(
                    [sys.executable, "-c", py_src],
                    env={**base_env, "MOCK_TIMELINE_FAIL": tl_mode, "MOCK_AUTOMERGE": "1"},
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(tl_fail.returncode, 1, msg=tl_mode)
                self.assertIn("state=failure", posted.read_text(encoding="utf-8"), msg=tl_mode)
                self.assertIn("--disable-auto", merges.read_text(encoding="utf-8"), msg=tl_mode)
            # 12) enable_auto_merge=false publishes gate status without invoking gh pr merge (--auto or --disable-auto)
            merges.unlink(missing_ok=True)
            no_am = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "CODE_MOWER_GATE_ENABLE_AUTO_MERGE": "false", "MOCK_LABELS": "claude-audit-done,code-mower:auto-merge", "MOCK_AUTOMERGE": "1"}, text=True, capture_output=True, check=False)
            self.assertEqual(no_am.returncode, 0, no_am.stderr)
            self.assertIn("state=success", posted.read_text(encoding="utf-8"))
            self.assertFalse(merges.exists())
            # 13) Migrating standalone or thin gate with auto-merge disabled preserves enable_auto_merge: false
            cfg_obj = load_config(STARTER_CONFIG)
            std_gate_run = next(
                s["run"]
                for s in yaml.safe_load((ROOT / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"))["jobs"]["gate"]["steps"]
                if s.get("name") == "Publish Code Mower gate status"
            )
            std_gate_run_json = json.dumps(std_gate_run)
            std_perms = (
                "permissions:\n"
                "  actions: read\n"
                "  contents: read\n"
                "  issues: write\n"
                "  pull-requests: write\n"
                "  statuses: write\n"
            )
            no_am_standalone = td / "no-am-standalone"
            (no_am_standalone / ".github/workflows").mkdir(parents=True)
            (no_am_standalone / ".github/workflows/code-mower-gate.yml").write_text(
                f'name: Code Mower gate\n{std_perms}env:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                encoding="utf-8",
            )
            mig_no_am = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=no_am_standalone, reusable_gate_ref="v1.8.0")
            mig_gate = next(e for e in mig_no_am.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertFalse(mig_gate["enable_auto_merge"])
            self.assertIn("enable_auto_merge: false", mig_gate["rendered_text"])
            no_am_thin = td / "no-am-thin"
            (no_am_thin / ".github/workflows").mkdir(parents=True)
            (no_am_thin / ".github/workflows/code-mower-gate.yml").write_text(mig_gate["rendered_text"], encoding="utf-8")
            bump_no_am = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=no_am_thin, reusable_gate_ref="v1.8.1")
            bump_gate = next(e for e in bump_no_am.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertFalse(bump_gate["enable_auto_merge"])
            self.assertIn("enable_auto_merge: false", bump_gate["rendered_text"])
            # Job-level and step-level CODE_MOWER_GATE_ENABLE_AUTO_MERGE precedence
            for case_name, wf_yaml, expected_am in (
                (
                    "job_disables",
                    f'name: Gate\n{std_perms}env:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    env:\n      CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\n',
                    False,
                ),
                (
                    "step_disables",
                    f'name: Gate\n{std_perms}env:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - name: Eval\n        env:\n          CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\n        run: {std_gate_run_json}\n',
                    False,
                ),
                (
                    "job_enables_over_wf_false",
                    f'name: Gate\n{std_perms}env:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    env:\n      CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\n',
                    True,
                ),
            ):
                case_dir = td / f"am-{case_name}"
                (case_dir / ".github/workflows").mkdir(parents=True)
                (case_dir / ".github/workflows/code-mower-gate.yml").write_text(wf_yaml, encoding="utf-8")
                case_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=case_dir, reusable_gate_ref="v1.8.0")
                case_gate = next(e for e in case_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
                self.assertEqual(case_gate["enable_auto_merge"], expected_am, msg=case_name)
                self.assertIn(f"enable_auto_merge: {'true' if expected_am else 'false'}", case_gate["rendered_text"], msg=case_name)
            # Unrelated helper step does not override job-level disable in auto-merge helper, and fails closed during migration
            helper_step_dir = td / "am-unrelated-helper-step"
            (helper_step_dir / ".github/workflows").mkdir(parents=True)
            (helper_step_dir / ".github/workflows/code-mower-gate.yml").write_text(
                'name: Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    env:\n      CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\n    steps:\n'
                '      - name: Helper\n        env:\n          CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\n        run: echo "helper only"\n'
                "      - name: Eval\n        run: gh pr merge 1 --auto\n",
                encoding="utf-8",
            )
            self.assertIs(agent_rules.existing_gate_enables_auto_merge(helper_step_dir), False)
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=helper_step_dir, reusable_gate_ref="v1.8.0")
            # Expression-based enable_auto_merge & use_github_app_token preserved verbatim across ref bumps
            am_expr = "${{ vars.ENABLE_AUTO_MERGE == 'true' }}"
            app_expr = "${{ vars.USE_APP_TOKEN == 'true' }}"
            expr_thin_text = agent_rules.render_thin_gate_caller_workflow(
                reusable_ref="v1.8.0", use_github_app_token=app_expr, enable_auto_merge=am_expr,
            )
            self.assertIn(f"use_github_app_token: {app_expr}", expr_thin_text)
            self.assertIn(f"enable_auto_merge: {am_expr}", expr_thin_text)
            self.assertIn("CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}", expr_thin_text)
            expr_dir = td / "am-expr-thin"
            (expr_dir / ".github/workflows").mkdir(parents=True)
            (expr_dir / ".github/workflows/code-mower-gate.yml").write_text(expr_thin_text, encoding="utf-8")
            expr_bump = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=expr_dir, reusable_gate_ref="v1.8.1")
            expr_gate = next(e for e in expr_bump.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual(expr_gate["use_github_app_token"], app_expr)
            self.assertEqual(expr_gate["enable_auto_merge"], am_expr)
            self.assertIn(f"use_github_app_token: {app_expr}", expr_gate["rendered_text"])
            self.assertIn(f"enable_auto_merge: {am_expr}", expr_gate["rendered_text"])
            self.assertIn("CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}", expr_gate["rendered_text"])
            self.assertIn("CODE_MOWER_APP_ID", expr_bump.data["required_secrets"])
            bad_am_thin = expr_thin_text.replace(f"enable_auto_merge: {am_expr}", 'enable_auto_merge: "not-a-bool"', 1)
            bad_app_thin = expr_thin_text.replace(f"use_github_app_token: {app_expr}", 'use_github_app_token: "not-a-bool"', 1)
            for bad_thin_text in (bad_am_thin, bad_app_thin):
                with self.assertRaises(ValueError):
                    agent_rules.detect_thin_gate_caller(bad_thin_text)
                (expr_dir / ".github/workflows/code-mower-gate.yml").write_text(bad_thin_text, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=expr_dir, reusable_gate_ref="v1.8.1")
            for bad_am in ("true", "not-an-expr", "${{ a }}\nrun: pwn", 1, None):
                with self.subTest(enable_auto_merge=bad_am), self.assertRaises(ValueError):
                    agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", enable_auto_merge=bad_am)  # type: ignore[arg-type]
                with self.subTest(use_github_app_token=bad_am), self.assertRaises(ValueError):
                    agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", use_github_app_token=bad_am)  # type: ignore[arg-type]
            # Standalone migration: dynamic auto-merge expressions fail closed; disabled App step stays False
            str_expr_dir = td / "standalone-str-expr-disabled-app"
            (str_expr_dir / ".github/workflows").mkdir(parents=True)
            for dyn_am in (
                "${{ vars.ENABLE_AUTO_MERGE }}",
                "${{ vars.MODE == 'enabled' && 'true' || 'false' }}",
                "${{ 'a' || 'b' }}",
            ):
                (str_expr_dir / ".github/workflows/code-mower-gate.yml").write_text(
                    f"name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: {dyn_am}\njobs:\n  gate:\n    runs-on: ubuntu-latest\n",
                    encoding="utf-8",
                )
                with self.subTest(dyn_am=dyn_am), self.assertRaises(ConfigError):
                    code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=str_expr_dir, reusable_gate_ref="v1.8.0")
            (str_expr_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f"name: Code Mower gate\n{std_perms}"
                "env:\n"
                "  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: ${{ 'true' }}\n"
                "jobs:\n"
                "  gate:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - name: Mint optional GitHub App installation token\n"
                "        id: app-token\n"
                "        if: false\n"
                "        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n"
                "          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n"
                "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
                encoding="utf-8",
            )
            mig_str_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=str_expr_dir, reusable_gate_ref="v1.8.0")
            mig_str_gate = next(e for e in mig_str_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIs(mig_str_gate["enable_auto_merge"], True)
            self.assertIs(mig_str_gate["use_github_app_token"], False)
            self.assertNotIn("CODE_MOWER_APP_ID", mig_str_gate["rendered_text"])
            # Standalone migration: boolean literals, quoted truthy if: ${{ 'false' }}, and custom job-level if fail closed
            cond_app_dir = td / "standalone-cond-app"
            (cond_app_dir / ".github/workflows").mkdir(parents=True)
            (cond_app_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f"name: Code Mower gate\n{std_perms}"
                "env:\n"
                "  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: ${{ true }}\n"
                "jobs:\n"
                "  gate:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - name: Mint App token\n"
                "        if: ${{ vars.USE_APP_TOKEN == 'true' }}\n"
                "        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n"
                "          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n"
                "          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
                encoding="utf-8",
            )
            cond_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=cond_app_dir, reusable_gate_ref="v1.8.0")
            cond_gate = next(e for e in cond_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIs(cond_gate["enable_auto_merge"], True)
            self.assertIn("enable_auto_merge: true", cond_gate["rendered_text"])
            self.assertEqual(cond_gate["use_github_app_token"], "${{ !!(vars.USE_APP_TOKEN == 'true') }}")
            self.assertIn("use_github_app_token: ${{ !!(vars.USE_APP_TOKEN == 'true') }}", cond_gate["rendered_text"])
            self.assertIn("CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}", cond_gate["rendered_text"])
            # Custom job-level if on standalone gate fails closed (even when --no-use-github-app-token is passed or no App step exists)
            job_if_dir = td / "standalone-job-if-app"
            (job_if_dir / ".github/workflows").mkdir(parents=True)
            (job_if_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\njobs:\n  gate:\n    if: vars.ENABLE_APP_JOB == 'true'\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Mint\n        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=job_if_dir, reusable_gate_ref="v1.8.0")
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=job_if_dir, reusable_gate_ref="v1.8.0", use_github_app_token=False)
            # Non-App standalone gate with custom job-level if: fails closed
            (job_if_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\njobs:\n  gate:\n    if: github.event.pull_request.base.ref == 'main'\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=job_if_dir, reusable_gate_ref="v1.8.0")
            # Standalone gate with custom create-github-app-token scope or permission inputs fails closed
            for bad_app_with in (
                "          permission-statuses: write\n",
                "          repositories: other-repo\n",
                "          owner: other-org\n",
                "          skip-token-revoke: true\n",
                "          permission-actions: read\n          permission-contents: write\n          permission-issues: write\n          permission-pull-requests: write\n          permission-statuses: write\n",
            ):
                (job_if_dir / ".github/workflows/code-mower-gate.yml").write_text(
                    "name: Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                    "      - name: Mint\n        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                    "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
                    f"{bad_app_with}",
                    encoding="utf-8",
                )
                with self.subTest(bad_app_with=bad_app_with.strip()), self.assertRaises(ConfigError):
                    code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=job_if_dir, reusable_gate_ref="v1.8.0")
            (cond_app_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\nenv:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: ${{ false }}\njobs:\n  gate:\n    runs-on: ubuntu-latest\n"
                "    steps:\n      - name: Mint\n        if: steps.custom.outputs.ok == 'true'\n"
                "        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
                encoding="utf-8",
            )
            self.assertIs(agent_rules.existing_gate_enables_auto_merge(cond_app_dir), False)
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=cond_app_dir, reusable_gate_ref="v1.8.0")
            # Standalone migration: quoted truthy if: ${{ 'false' }} stays truthy via !!('false')
            truthy_dir = td / "standalone-truthy-app"
            (truthy_dir / ".github/workflows").mkdir(parents=True)
            (truthy_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f"name: Gate\n{std_perms}"
                "jobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Mint\n        if: ${{ 'false' }}\n"
                "        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n",
                encoding="utf-8",
            )
            truthy_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=truthy_dir, reusable_gate_ref="v1.8.0")
            truthy_gate = next(e for e in truthy_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual(truthy_gate["use_github_app_token"], "${{ !!('false') }}")
            self.assertIn("use_github_app_token: ${{ !!('false') }}", truthy_gate["rendered_text"])
            # Exact standalone auto-merge semantics: "TRUE" and " true " must evaluate to False
            for raw_am_val in ('"TRUE"', '" true "', '"${{ \'TRUE\' }}"'):
                case_am_dir = td / f"am-exact-{abs(hash(raw_am_val))}"
                (case_am_dir / ".github/workflows").mkdir(parents=True)
                (case_am_dir / ".github/workflows/code-mower-gate.yml").write_text(
                    f"name: Gate\nenv:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: {raw_am_val}\njobs:\n  gate:\n    runs-on: ubuntu-latest\n",
                    encoding="utf-8",
                )
                self.assertIs(agent_rules.existing_gate_enables_auto_merge(case_am_dir), False, msg=raw_am_val)
            # Preserving custom secrets: mappings and custom audit author inputs across thin-caller ref bumps
            custom_thin_dir = td / "custom-secrets-authors-thin"
            (custom_thin_dir / ".github/workflows").mkdir(parents=True)
            custom_thin_text = agent_rules.render_thin_gate_caller_workflow(
                reusable_ref="v1.8.0",
                use_github_app_token=True,
                secrets_map={
                    "CODE_MOWER_GATE_AUTOMERGE_TOKEN": "${{ secrets.ORG_AM_TOKEN }}",
                    "DISPATCH_TOKEN": "${{ secrets.ORG_DISPATCH_TOKEN }}",
                    "CODE_MOWER_APP_ID": "${{ secrets.ORG_APP_ID }}",
                    "CODE_MOWER_APP_PRIVATE_KEY": "${{ secrets.ORG_APP_KEY }}",
                },
                author_inputs={
                    "claude_audit_bot_authors": "custom-claude-bot",
                    "codex_audit_bot_authors": "${{ vars.ORG_CODEX_BOTS }}",
                },
            )
            (custom_thin_dir / ".github/workflows/code-mower-gate.yml").write_text(custom_thin_text, encoding="utf-8")
            custom_bump = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=custom_thin_dir, reusable_gate_ref="v1.8.1")
            custom_gate = next(e for e in custom_bump.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            for expected_line in (
                "code-mower-gate-reusable.yml@v1.8.1",
                "CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.ORG_AM_TOKEN }}",
                "DISPATCH_TOKEN: ${{ secrets.ORG_DISPATCH_TOKEN }}",
                "CODE_MOWER_APP_ID: ${{ secrets.ORG_APP_ID }}",
                "CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.ORG_APP_KEY }}",
                'claude_audit_bot_authors: "custom-claude-bot"',
                "codex_audit_bot_authors: ${{ vars.ORG_CODEX_BOTS }}",
            ):
                self.assertIn(expected_line, custom_gate["rendered_text"])
            self.assertNotIn("audit_bot_authors_json:", custom_gate["rendered_text"])
            # Unsupported secrets (secrets: inherit) fails closed during thin-caller regeneration
            bad_sec_dir = td / "bad-secrets-inherit"
            (bad_sec_dir / ".github/workflows").mkdir(parents=True)
            (bad_sec_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\non: [workflow_dispatch]\njobs:\n  gate:\n"
                "    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n"
                "    secrets: inherit\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=bad_sec_dir, reusable_gate_ref="v1.8.1")
            # Standalone gate omitting CODE_MOWER_GATE_AUTOMERGE_TOKEN and DISPATCH_TOKEN migrates with no secrets: block
            no_sec_std_dir = td / "no-secrets-standalone"
            (no_sec_std_dir / ".github/workflows").mkdir(parents=True)
            (no_sec_std_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f"name: Code Mower gate\n{std_perms}jobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n",
                encoding="utf-8",
            )
            self.assertEqual(agent_rules.existing_gate_secret_mappings(no_sec_std_dir), {})
            self.assertIs(agent_rules.existing_gate_enables_auto_merge(no_sec_std_dir), False)
            no_sec_std_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=no_sec_std_dir, reusable_gate_ref="v1.8.0")
            no_sec_std_gate = next(e for e in no_sec_std_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertNotIn("secrets:", no_sec_std_gate["rendered_text"])
            self.assertNotIn("CODE_MOWER_GATE_AUTOMERGE_TOKEN", no_sec_std_gate["rendered_text"])
            self.assertNotIn("DISPATCH_TOKEN", no_sec_std_gate["rendered_text"])
            # Unset CODE_MOWER_GATE_ENABLE_AUTO_MERGE in standalone gate preserves enable_auto_merge: false, while fresh install defaults to true
            self.assertIs(no_sec_std_gate["enable_auto_merge"], False)
            self.assertIn("enable_auto_merge: false", no_sec_std_gate["rendered_text"])
            fresh_am_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=None, reusable_gate_ref="v1.8.0")
            fresh_am_gate = next(e for e in fresh_am_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIs(fresh_am_gate["enable_auto_merge"], True)
            self.assertIn("enable_auto_merge: true", fresh_am_gate["rendered_text"])
            # Custom standalone steps (run:/uses:, even mentioning code-mower/gate or gh pr merge, or modified gate script) and custom CODE_MOWER_* env overrides fail closed
            modified_gate_run_json = json.dumps(std_gate_run + '\necho "custom hook"\n')
            for bad_std_extra in (
                f"name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n      - name: Notify\n        run: ./scripts/notify.sh\n",
                f'name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n      - name: Notify mentioning gate\n        run: "echo checking code-mower/gate && ./scripts/notify.sh"\n',
                f'name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n      - name: Custom merge wrapper\n        run: "gh pr merge 1 --auto && ./scripts/notify.sh"\n',
                f"name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - name: Modified gate step\n        run: {modified_gate_run_json}\n",
                f"name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: slackapi/slack-github-action@v1\n      - run: {std_gate_run_json}\n",
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_AUTOMERGE_MAX_ATTEMPTS: "10"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    env:\n      CODE_MOWER_GATE_AUTOMERGE_RETRY_DELAY: "30"\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_CONTEXT: custom/gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_AUTO_MERGE_LABEL: "custom-automerge"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_OVERRIDE_LABEL: "custom:override"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_CONFIG_PATH: "custom/code-mower.yml"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_OWNER_LABEL: "custom-owner"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_OWNER_SITTING_LABEL: "custom-sitting"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_OWNER_LOGIN: "custom-owner-login"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_CONTEXT_REQUIRED: "true"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_CUSTOM_FLAG: "1"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_LANES_JSON: \'[{{"id":"custom_lane"}}]\'\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_AUTHOR_EXCLUSION_JSON: \'{{"enabled":false}}\'\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                f'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_LANES_JSON: "{{not-json"\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n',
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - id: app-token\n        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n          app-id: ${{ secrets.CODE_MOWER_APP_ID }}\n          private-key: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}\n"
                f"      - name: Eval\n        env:\n          GH_TOKEN: ${{{{ steps.app-token.outputs.token }}}}\n        run: {std_gate_run_json}\n",
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                f"      - name: Eval\n        if: vars.ENABLE_MERGE == 'true'\n        run: {std_gate_run_json}\n",
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Checkout\n        if: github.ref == 'refs/heads/main'\n        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
                f"      - run: {std_gate_run_json}\n",
                f"name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    environment: production\n    steps:\n      - run: {std_gate_run_json}\n",
                f"name: Code Mower gate\njobs:\n  gate:\n    runs-on: self-hosted\n    steps:\n      - run: {std_gate_run_json}\n",
                f"name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    timeout-minutes: 30\n    steps:\n      - run: {std_gate_run_json}\n",
                f"name: Code Mower gate\ndefaults:\n  run:\n    shell: bash\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n",
                f"name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - working-directory: sub\n        run: {std_gate_run_json}\n",
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n        with:\n          path: custom-dir\n"
                f"      - run: {std_gate_run_json}\n",
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n        with:\n          ref: custom-branch\n"
                f"      - run: {std_gate_run_json}\n",
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n        with:\n          persist-credentials: true\n"
                f"      - run: {std_gate_run_json}\n",
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0\n        with:\n          python-version: '3.12'\n          cache: pip\n"
                f"      - run: {std_gate_run_json}\n",
            ):
                (no_sec_std_dir / ".github/workflows/code-mower-gate.yml").write_text(bad_std_extra, encoding="utf-8")
                with self.subTest(bad_std_extra=bad_std_extra[:70]), self.assertRaises(ConfigError):
                    code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=no_sec_std_dir, reusable_gate_ref="v1.8.0")
            # Custom or omitted workflow- or job-level permissions: fail closed on both standalone migration and thin-caller upgrade
            for bad_perm_yaml in (
                f"name: Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n",
                "name: Gate\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n",
                "name: Gate\npermissions:\n  actions: read\n  contents: write\n  issues: write\n  pull-requests: write\n  statuses: write\njobs:\n  gate:\n    runs-on: ubuntu-latest\n",
                "name: Gate\npermissions:\n  actions: read\n  contents: read\n  issues: read\n  pull-requests: write\n  statuses: write\njobs:\n  gate:\n    runs-on: ubuntu-latest\n",
                "name: Gate\npermissions: read-all\njobs:\n  gate:\n    runs-on: ubuntu-latest\n",
                "name: Gate\njobs:\n  gate:\n    permissions:\n      statuses: write\n    runs-on: ubuntu-latest\n",
                "name: Gate\npermissions:\n  actions: read\n  contents: read\n  issues: read\n  pull-requests: write\n  statuses: write\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n",
                "name: Gate\njobs:\n  gate:\n    permissions:\n      actions: read\n      contents: read\n      issues: write\n      pull-requests: write\n      statuses: write\n      checks: write\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n",
            ):
                (no_sec_std_dir / ".github/workflows/code-mower-gate.yml").write_text(bad_perm_yaml, encoding="utf-8")
                with self.subTest(bad_perm_yaml=bad_perm_yaml[:60]), self.assertRaises(ConfigError):
                    code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=no_sec_std_dir, reusable_gate_ref="v1.8.1")
            # Intentionally absent secrets: block stays absent on ref bump
            no_sec_dir = td / "no-secrets-thin"
            (no_sec_dir / ".github/workflows").mkdir(parents=True)
            (no_sec_dir / ".github/workflows/code-mower-gate.yml").write_text(
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", secrets_map={}),
                encoding="utf-8",
            )
            no_sec_bump = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=no_sec_dir, reusable_gate_ref="v1.8.1")
            no_sec_gate = next(e for e in no_sec_bump.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertNotIn("secrets:", no_sec_gate["rendered_text"])
            # Thin caller with use_github_app_token: true and omitted App secrets preserves those omissions on upgrade
            (no_sec_dir / ".github/workflows/code-mower-gate.yml").write_text(
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", use_github_app_token=True, secrets_map={}),
                encoding="utf-8",
            )
            no_app_sec_bump = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=no_sec_dir, reusable_gate_ref="v1.8.1")
            no_app_sec_gate = next(e for e in no_app_sec_bump.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("use_github_app_token: true", no_app_sec_gate["rendered_text"])
            self.assertNotIn("secrets:", no_app_sec_gate["rendered_text"])
            self.assertNotIn("CODE_MOWER_APP_ID", no_app_sec_bump.data["required_secrets"])
            self.assertNotIn("CODE_MOWER_APP_PRIVATE_KEY", no_app_sec_bump.data["required_secrets"])
            (no_sec_dir / ".github/workflows/code-mower-gate.yml").write_text(
                agent_rules.render_thin_gate_caller_workflow(
                    reusable_ref="v1.8.0",
                    use_github_app_token=True,
                    secrets_map={"CODE_MOWER_APP_ID": "${{ secrets.ORG_APP_ID }}"},
                ),
                encoding="utf-8",
            )
            partial_app_bump = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=no_sec_dir, reusable_gate_ref="v1.8.1")
            partial_app_gate = next(e for e in partial_app_bump.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("CODE_MOWER_APP_ID: ${{ secrets.ORG_APP_ID }}", partial_app_gate["rendered_text"])
            self.assertNotIn("CODE_MOWER_APP_PRIVATE_KEY", partial_app_gate["rendered_text"])
            self.assertIn("ORG_APP_ID", partial_app_bump.data["required_secrets"])
            self.assertNotIn("CODE_MOWER_APP_PRIVATE_KEY", partial_app_bump.data["required_secrets"])
            # setup-drift reports zero drift on a thin caller with use_github_app_token: true and omitted App secrets
            from code_mower import migration as cm_mig_drift
            drift_no_app_dir = td / "drift-omitted-app-secrets"
            drift_plan = code_mower_init.render_init_plan(
                cfg_obj, profile_id="recommended", package_mode=True, repo_root=None, reusable_gate_ref="v1.8.0",
            )
            code_mower_init.apply_init_plan(drift_plan, drift_no_app_dir, source_root=ROOT)
            (drift_no_app_dir / "code-mower.yml").write_text(STARTER_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            (drift_no_app_dir / ".github/workflows/code-mower-gate.yml").write_text(
                agent_rules.render_thin_gate_caller_workflow(
                    reusable_ref="v1.8.0",
                    use_github_app_token=True,
                    lane_profile="recommended",
                    author_env_vars=("CODEX_BOT_AUTHORS", "CLAUDE_AUDIT_BOT_AUTHORS"),
                    secrets_map={},
                ),
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=drift_no_app_dir, check=True, capture_output=True)
            subprocess.run(["git", "add", ".github/workflows/code-mower-gate.yml"], cwd=drift_no_app_dir, check=True, capture_output=True)
            drift_report = cm_mig_drift.render_setup_drift_report(repo_path=drift_no_app_dir)
            gate_drift_entry = next(f for f in drift_report["files"] if f["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual(gate_drift_entry["classification"], "same", msg=gate_drift_entry)
            # setup-drift --no-agent-rules matches a repo initialized with --no-agent-rules with zero AGENT_RULES drift
            no_rules_drift_dir = td / "drift-no-agent-rules"
            no_rules_plan = code_mower_init.render_init_plan(
                cfg_obj, profile_id="recommended", package_mode=True, repo_root=no_rules_drift_dir, include_agent_rules=False
            )
            code_mower_init.apply_init_plan(no_rules_plan, no_rules_drift_dir, source_root=ROOT)
            (no_rules_drift_dir / "code-mower.yml").write_text(STARTER_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            subprocess.run(["git", "init"], cwd=no_rules_drift_dir, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=no_rules_drift_dir, check=True, capture_output=True)
            no_rules_buf = io.StringIO()
            with contextlib.redirect_stdout(no_rules_buf):
                drift_rc = cm_mig_drift.main(["setup-drift", "--repo-path", str(no_rules_drift_dir), "--no-agent-rules", "--json"])
            self.assertEqual(drift_rc, 0)
            no_rules_drift = json.loads(no_rules_buf.getvalue())
            self.assertNotIn(agent_rules.AGENT_RULES_PATH, {f["path"] for f in no_rules_drift["files"]})
            self.assertEqual(no_rules_drift["counts"]["differs"], 0)
            self.assertEqual(no_rules_drift["counts"]["new"], 0)
            # 40+ char custom builder name accepted by _canonical_builder_lane works in init and setup-drift
            long_builder = "custom-enterprise-internal-builder-lane-01"
            self.assertEqual(code_mower_init._canonical_builder_lane(long_builder), long_builder)
            long_builder_dir = td / "long-builder-repo"
            long_builder_plan = code_mower_init.render_init_plan(
                cfg_obj, profile_id="recommended", package_mode=True, repo_root=long_builder_dir, builders=(long_builder,)
            )
            code_mower_init.apply_init_plan(long_builder_plan, long_builder_dir, source_root=ROOT)
            self.assertIn(f"`{long_builder}`", (long_builder_dir / agent_rules.AGENT_RULES_PATH).read_text(encoding="utf-8"))
            (long_builder_dir / "code-mower.yml").write_text(STARTER_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            subprocess.run(["git", "init"], cwd=long_builder_dir, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=long_builder_dir, check=True, capture_output=True)
            long_drift = cm_mig_drift.render_setup_drift_report(repo_path=long_builder_dir, builders=long_builder)
            self.assertEqual(long_drift["counts"]["differs"], 0)
            self.assertEqual(long_drift["counts"]["new"], 0)
            # Switching profile refreshes standard generated audit_bot_authors_json for newly added merge-authority lanes
            cfg_3m = {**cfg_obj, "lanes": {**cfg_obj["lanes"], "greptile": {**cfg_obj["lanes"]["greptile"], "merge_authority": True, "informational": False}}}
            prof_switch_dir = td / "profile-switch-thin"
            (prof_switch_dir / ".github/workflows").mkdir(parents=True)
            (prof_switch_dir / ".github/workflows/code-mower-gate.yml").write_text(
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", lane_profile="recommended"),
                encoding="utf-8",
            )
            switched_plan = code_mower_init.render_init_plan(cfg_3m, profile_id="deep_review", package_mode=True, repo_root=prof_switch_dir, reusable_gate_ref="v1.8.1")
            switched_gate = next(e for e in switched_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("toJSON(vars.GREPTILE_BOT_AUTHORS || '')", switched_gate["rendered_text"])
            # Standalone gate migration preserves custom App & auto-merge secret mappings, and fails closed on unportable tokens
            custom_std_dir = td / "custom-standalone-secrets"
            (custom_std_dir / ".github/workflows").mkdir(parents=True)
            (custom_std_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f"name: Code Mower gate\n{std_perms}jobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Mint App token\n"
                "        uses: actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc\n"
                "        with:\n"
                "          app-id: ${{ secrets.ORG_APP_ID }}\n"
                "          private-key: ${{ secrets.ORG_APP_KEY }}\n"
                "      - name: Evaluate gate\n"
                "        env:\n"
                "          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CUSTOM_AUTOMERGE || '' }}\n"
                "          CLAUDE_AUDIT_BOT_AUTHORS: my-org-claude-bot\n"
                "          CODEX_BOT_AUTHORS: ${{ vars.CODEX_BOT_AUTHORS || '' }}\n"
                f"        run: {std_gate_run_json}\n",
                encoding="utf-8",
            )
            mig_custom_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=custom_std_dir, reusable_gate_ref="v1.8.0")
            mig_custom_gate = next(e for e in mig_custom_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("CODE_MOWER_APP_ID: ${{ secrets.ORG_APP_ID }}", mig_custom_gate["rendered_text"])
            self.assertIn("CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.ORG_APP_KEY }}", mig_custom_gate["rendered_text"])
            self.assertIn("ORG_APP_ID", mig_custom_plan.data["required_secrets"])
            self.assertIn("ORG_APP_KEY", mig_custom_plan.data["required_secrets"])
            self.assertNotIn("CODE_MOWER_APP_ID", mig_custom_plan.data["required_secrets"])
            self.assertNotIn("CODE_MOWER_APP_PRIVATE_KEY", mig_custom_plan.data["required_secrets"])
            self.assertIn("CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.CUSTOM_AUTOMERGE }}", mig_custom_gate["rendered_text"])
            self.assertNotIn("DISPATCH_TOKEN:", mig_custom_gate["rendered_text"])
            self.assertIn('claude_audit_bot_authors: "my-org-claude-bot"', mig_custom_gate["rendered_text"])
            self.assertIn("codex_audit_bot_authors: ${{ vars.CODEX_BOT_AUTHORS || '' }}", mig_custom_gate["rendered_text"])
            # Additional reviewer lane custom author override (e.g. GEMINI_AUDIT_BOT_AUTHORS) preserved via audit_bot_authors_json
            extra_lane_dir = td / "extra-lane-authors-standalone"
            (extra_lane_dir / ".github/workflows").mkdir(parents=True)
            (extra_lane_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f"name: Code Mower gate\n{std_perms}jobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Evaluate gate\n        env:\n"
                "          CLAUDE_AUDIT_BOT_AUTHORS: ${{ vars.CLAUDE_AUDIT_BOT_AUTHORS || '' }}\n"
                "          CODEX_BOT_AUTHORS: ${{ vars.CODEX_BOT_AUTHORS || '' }}\n"
                "          GEMINI_AUDIT_BOT_AUTHORS: my-gemini-bot\n"
                f"        run: {std_gate_run_json}\n",
                encoding="utf-8",
            )
            extra_lane_plan = code_mower_init.render_init_plan(cfg_obj, profile_id="deep_review", package_mode=True, repo_root=extra_lane_dir, reusable_gate_ref="v1.8.0")
            extra_lane_gate = next(e for e in extra_lane_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("GEMINI_AUDIT_BOT_AUTHORS", extra_lane_gate["rendered_text"])
            self.assertIn("toJSON('my-gemini-bot')", extra_lane_gate["rendered_text"])
            # Additional lane author override using nested caller-scoped function call (format(...)) migrates & round-trips cleanly
            nested_lane_dir = td / "nested-expr-lane-authors-standalone"
            (nested_lane_dir / ".github/workflows").mkdir(parents=True)
            (nested_lane_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f"name: Code Mower gate\n{std_perms}jobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Evaluate gate\n        env:\n"
                "          CLAUDE_AUDIT_BOT_AUTHORS: ${{ vars.CLAUDE_AUDIT_BOT_AUTHORS || '' }}\n"
                "          CODEX_BOT_AUTHORS: ${{ vars.CODEX_BOT_AUTHORS || '' }}\n"
                "          GEMINI_AUDIT_BOT_AUTHORS: ${{ format('{0}', vars.EXTRA_AUDIT_AUTHORS || '') }}\n"
                f"        run: {std_gate_run_json}\n",
                encoding="utf-8",
            )
            nested_lane_plan = code_mower_init.render_init_plan(cfg_obj, profile_id="deep_review", package_mode=True, repo_root=nested_lane_dir, reusable_gate_ref="v1.8.0")
            nested_lane_gate = next(e for e in nested_lane_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("toJSON(format('{0}', vars.EXTRA_AUDIT_AUTHORS || ''))", nested_lane_gate["rendered_text"])
            (nested_lane_dir / ".github/workflows/code-mower-gate.yml").write_text(nested_lane_gate["rendered_text"], encoding="utf-8")
            nested_lane_bump = code_mower_init.render_init_plan(cfg_obj, profile_id="deep_review", package_mode=True, repo_root=nested_lane_dir, reusable_gate_ref="v1.8.1")
            nested_lane_bump_gate = next(e for e in nested_lane_bump.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("toJSON(format('{0}', vars.EXTRA_AUDIT_AUTHORS || ''))", nested_lane_bump_gate["rendered_text"])
            # Switching a thin caller with custom claude_audit_bot_authors to a 3-lane profile retains audit_bot_authors_json for extra lanes
            custom_3lane_dir = td / "custom-claude-3lane-thin"
            (custom_3lane_dir / ".github/workflows").mkdir(parents=True)
            (custom_3lane_dir / ".github/workflows/code-mower-gate.yml").write_text(
                agent_rules.render_thin_gate_caller_workflow(
                    reusable_ref="v1.8.0",
                    author_inputs={"claude_audit_bot_authors": "my-claude-only"},
                ),
                encoding="utf-8",
            )
            custom_3lane_plan = code_mower_init.render_init_plan(cfg_3m, profile_id="deep_review", package_mode=True, repo_root=custom_3lane_dir, reusable_gate_ref="v1.8.1")
            custom_3lane_gate = next(e for e in custom_3lane_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn('claude_audit_bot_authors: "my-claude-only"', custom_3lane_gate["rendered_text"])
            self.assertIn("toJSON(vars.GREPTILE_BOT_AUTHORS || '')", custom_3lane_gate["rendered_text"])
            self.assertIn("toJSON(vars.CODEX_BOT_AUTHORS || '')", custom_3lane_gate["rendered_text"])
            # Conflicting auto-merge token bindings across steps in standalone gate fail closed
            conflict_tok_dir = td / "conflict-tokens-standalone"
            (conflict_tok_dir / ".github/workflows").mkdir(parents=True)
            (conflict_tok_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Step1\n        env:\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.TOKEN_A }}\n        run: gh pr merge 1 --auto\n"
                "      - name: Step2\n        env:\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ secrets.TOKEN_B }}\n        run: gh pr merge 1 --disable-auto\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=conflict_tok_dir, reusable_gate_ref="v1.8.0")
            # Custom GH_TOKEN / GITHUB_TOKEN binding in standalone gate fails closed
            custom_gh_tok_dir = td / "custom-gh-token-standalone"
            (custom_gh_tok_dir / ".github/workflows").mkdir(parents=True)
            (custom_gh_tok_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Eval\n        env:\n          GH_TOKEN: ${{ secrets.CUSTOM_GATE_TOKEN }}\n        run: echo ok\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=custom_gh_tok_dir, reusable_gate_ref="v1.8.0")
            # Custom on.workflow_run.workflows subscriptions preserved across migration & ref bumps (+ actionlint)
            std_prt_ic = (
                "  pull_request_target:\n    types: [opened, reopened, synchronize, labeled, unlabeled, ready_for_review]\n"
                "  issue_comment:\n    types: [created, edited, deleted]\n"
            )
            std_wd = (
                "  workflow_dispatch:\n    inputs:\n      pr_number:\n        required: true\n        type: string\n"
                "      head_sha:\n        required: false\n        type: string\n"
            )
            std_wr = '  workflow_run:\n    workflows: ["Code Mower Local CLI Audits"]\n    types: [completed]\n'
            wf_run_dir = td / "custom-wf-run-standalone"
            (wf_run_dir / ".github/workflows").mkdir(parents=True)
            (wf_run_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f'name: Code Mower gate\non:\n{std_prt_ic}  workflow_run:\n    workflows: ["Code Mower Local CLI Audits", "Custom Security Audit"]\n    types: [completed]\n{std_wd}{std_perms}'
                f"jobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {std_gate_run_json}\n",
                encoding="utf-8",
            )
            wf_run_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=wf_run_dir, reusable_gate_ref="v1.8.0")
            wf_run_gate = next(e for e in wf_run_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn('workflows: ["Code Mower Local CLI Audits", "Custom Security Audit"]', wf_run_gate["rendered_text"])
            (wf_run_dir / ".github/workflows/code-mower-gate.yml").write_text(wf_run_gate["rendered_text"], encoding="utf-8")
            wf_run_bump = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=wf_run_dir, reusable_gate_ref="v1.8.1")
            wf_run_bump_gate = next(e for e in wf_run_bump.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn('workflows: ["Code Mower Local CLI Audits", "Custom Security Audit"]', wf_run_bump_gate["rendered_text"])
            # Custom or omitted on: triggers/filters fail closed
            for bad_wr_yaml in (
                f'name: Gate\non:\n{std_prt_ic}  workflow_run:\n    workflows: ["Code Mower Local CLI Audits"]\n    types: [completed]\n    branches: [main]\n{std_wd}jobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_prt_ic}  workflow_run:\n    workflows: ["Code Mower Local CLI Audits"]\n    types: [requested, completed]\n{std_wd}jobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n  pull_request_target:\n    types: [opened, reopened, synchronize, labeled, unlabeled, ready_for_review]\n    branches: [main]\n  issue_comment:\n    types: [created, edited, deleted]\n{std_wr}{std_wd}jobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n  pull_request_target:\n    types: [opened, synchronize]\n  issue_comment:\n    types: [created, edited, deleted]\n{std_wr}{std_wd}jobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_prt_ic}{std_wr}{std_wd}  pull_request:\n    types: [opened]\njobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n  pull_request_target:\n    types: [opened, reopened, synchronize, labeled, unlabeled, ready_for_review]\n  issue_comment:\n    types: [created]\n{std_wr}{std_wd}jobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_prt_ic}{std_wr}  workflow_dispatch:\n    inputs:\n      custom_arg:\n        type: string\njobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_prt_ic}{std_wr}  workflow_dispatch:\n    inputs:\n      pr_number:\n        required: true\n        default: "42"\n        type: string\njobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_prt_ic}{std_wr}  workflow_dispatch:\n    inputs:\n      pr_number:\n        required: false\n        type: string\njobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_prt_ic}{std_wr}  workflow_dispatch:\n    inputs:\n      pr_number:\n        required: true\n        type: number\njobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_prt_ic}{std_wr}  workflow_dispatch:\n    inputs:\n      head_sha:\n        required: false\n        default: "deadbeef"\n        type: string\njobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_prt_ic}{std_wr}  workflow_dispatch:\n    inputs:\n      head_sha:\n        required: true\n        type: string\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n',
                f'name: Gate\non:\n{std_wd}jobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n{std_wd}jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n',
                'name: Gate\non: pull_request\njobs:\n  gate:\n    runs-on: ubuntu-latest\n',
                f'name: Gate\non:\n  pull_request_target:\n    types: [opened, reopened, synchronize, labeled, unlabeled, ready_for_review]\n    branches: [release/*]\n  issue_comment:\n    types: [created, edited, deleted]\n{std_wr}{std_wd}jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n',
                'name: Gate\njobs:\n  gate:\n    if: false\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n',
                "name: Gate\njobs:\n  gate:\n    if: vars.ENABLE_GATE == 'true'\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n",
            ):
                (wf_run_dir / ".github/workflows/code-mower-gate.yml").write_text(bad_wr_yaml, encoding="utf-8")
                with self.subTest(bad_wr_yaml=bad_wr_yaml[:60]), self.assertRaises(ConfigError):
                    code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=wf_run_dir, reusable_gate_ref="v1.8.0")
            # Existing thin caller referencing an unavailable lane_profile fails closed in init and setup-drift unless --profile is explicit
            retired_dir = td / "retired-profile-thin"
            (retired_dir / ".github/workflows").mkdir(parents=True)
            (retired_dir / "code-mower.yml").write_text((ROOT / "code-mower.yml").read_text(encoding="utf-8"), encoding="utf-8")
            (retired_dir / ".github/workflows/code-mower-gate.yml").write_text(
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", lane_profile="custom_retired"),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=retired_dir, reusable_gate_ref="v1.8.1")
            from code_mower import migration as cm_migration
            with self.assertRaises(ConfigError):
                cm_migration.render_setup_drift_report(repo_path=retired_dir)
            explicit_retired = code_mower_init.render_init_plan(
                cfg_obj, profile_id="recommended", package_mode=True, repo_root=retired_dir, reusable_gate_ref="v1.8.1"
            )
            self.assertEqual(explicit_retired.data["profile"]["id"], "recommended")
            # Unsupported existing reusable gate ref / repo / mismatched runtime_ref fails closed instead of falling back to standalone
            for bad_reusable_yaml in (
                "name: Gate\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@bad..ref\n",
                "name: Gate\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@main\n",
                "name: Gate\njobs:\n  gate:\n    uses: other-org/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n",
                'name: Gate\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      runtime_ref: "v1.7.0"\n',
                "name: Gate\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n  custom-check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo custom\n",
                'name: Gate\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      pr_number: "999"\n',
                'name: Gate\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      head_sha: "${{ github.sha }}"\n',
                'name: Gate\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      config_path: "custom/code-mower.yml"\n',
                "name: Gate\njobs:\n  gate:\n    environment: production\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n",
                "name: Gate\ndefaults:\n  run:\n    shell: bash\njobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n",
                f"name: Gate\n{std_perms}jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      runtime_ref: null\n",
                f"name: Gate\n{std_perms}jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      lane_profile: null\n",
                f'name: Gate\n{std_perms}jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      policy_profile: "custom_unknown"\n',
                f"name: Gate\n{std_perms}jobs:\n  gate:\n    uses: codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml@v1.8.0\n    with:\n      policy_profile: null\n",
            ):
                (retired_dir / ".github/workflows/code-mower-gate.yml").write_text(bad_reusable_yaml, encoding="utf-8")
                with self.subTest(bad_reusable_yaml=bad_reusable_yaml.strip()), self.assertRaises(ConfigError):
                    code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=retired_dir)
                with self.subTest(drift_bad_reusable=bad_reusable_yaml.strip()), self.assertRaises(ConfigError):
                    cm_migration.render_setup_drift_report(repo_path=retired_dir)
            # Existing thin caller with explicit policy_profile conflicting with code-mower.yml fails closed instead of silently overwriting
            reg_thin_text = agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", policy_profile="regulated")
            detected_reg = agent_rules.detect_thin_gate_caller(reg_thin_text)
            self.assertIsNotNone(detected_reg)
            assert detected_reg is not None
            self.assertEqual(detected_reg["policy_profile"], "regulated")
            self.assertFalse(detected_reg["invalid_policy_profile"])
            (retired_dir / ".github/workflows/code-mower-gate.yml").write_text(reg_thin_text, encoding="utf-8")
            with self.assertRaises(ConfigError) as pp_ctx:
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=retired_dir, reusable_gate_ref="v1.8.1")
            self.assertIn("policy_profile", str(pp_ctx.exception))
            with self.assertRaises(ConfigError):
                cm_migration.render_setup_drift_report(repo_path=retired_dir)
            reg_cfg_obj = dict(cfg_obj)
            reg_cfg_obj["audit"] = {**dict(cfg_obj.get("audit") or {}), "policy_profile": "regulated"}
            reg_bump = code_mower_init.render_init_plan(reg_cfg_obj, package_mode=True, repo_root=retired_dir, reusable_gate_ref="v1.8.1")
            reg_bump_gate = next(e for e in reg_bump.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn('policy_profile: "regulated"', reg_bump_gate["rendered_text"])
            self.assertIn("code-mower-gate-reusable.yml@v1.8.1", reg_bump_gate["rendered_text"])
            # Statically disabled jobs and steps do not override active auto-merge settings during standalone migration
            disabled_am_dir = td / "disabled-am-standalone"
            (disabled_am_dir / ".github/workflows").mkdir(parents=True)
            (disabled_am_dir / ".github/workflows/code-mower-gate.yml").write_text(
                'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\njobs:\n'
                '  legacy_disabled:\n    if: false\n    runs-on: ubuntu-latest\n    env:\n      CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\n'
                '  gate:\n    runs-on: ubuntu-latest\n    steps:\n'
                '      - name: Disabled legacy merge\n        if: false\n        env:\n          CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\n        run: gh pr merge 1 --auto\n'
                f'      - name: Active merge\n        env:\n          CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\n        run: {std_gate_run_json}\n',
                encoding="utf-8",
            )
            self.assertIs(agent_rules.existing_gate_enables_auto_merge(disabled_am_dir), True)
            # Multi-job standalone gate fails closed rather than discarding additional jobs (active or disabled)
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=disabled_am_dir, reusable_gate_ref="v1.8.0")
            # Single-job standalone gate with disabled legacy step migrates cleanly without overriding active merge step
            (disabled_am_dir / ".github/workflows/code-mower-gate.yml").write_text(
                f'name: Code Mower gate\n{std_perms}env:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\njobs:\n'
                '  gate:\n    runs-on: ubuntu-latest\n    steps:\n'
                '      - name: Disabled legacy merge\n        if: false\n        env:\n          CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\n        run: gh pr merge 1 --auto\n'
                f'      - name: Active merge\n        env:\n          CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\n        run: {std_gate_run_json}\n',
                encoding="utf-8",
            )
            disabled_am_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=disabled_am_dir, reusable_gate_ref="v1.8.0")
            disabled_am_gate = next(e for e in disabled_am_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertIn("enable_auto_merge: true", disabled_am_gate["rendered_text"])
            # Standalone gate with extra active custom-check job fails closed
            (disabled_am_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
                "  custom-check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo custom\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=disabled_am_dir, reusable_gate_ref="v1.8.0")
            # Conflicting effective auto-merge values across separate active merge steps fail closed
            (disabled_am_dir / ".github/workflows/code-mower-gate.yml").write_text(
                'name: Code Mower gate\nenv:\n  CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "false"\njobs:\n'
                '  gate:\n    runs-on: ubuntu-latest\n    steps:\n'
                '      - name: Step explicit true\n        env:\n          CODE_MOWER_GATE_ENABLE_AUTO_MERGE: "true"\n        run: gh pr merge 1 --auto\n'
                '      - name: Step inherited false\n        run: gh pr merge 1 --auto\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=disabled_am_dir, reusable_gate_ref="v1.8.0")
            # Standalone gate with both custom Claude AND extra lane override retains ALL discovered overrides even if Claude is omitted from author_env_vars
            mixed_custom_dir = td / "mixed-custom-authors-standalone"
            (mixed_custom_dir / ".github/workflows").mkdir(parents=True)
            (mixed_custom_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Code Mower gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Evaluate gate\n        env:\n"
                "          CLAUDE_AUDIT_BOT_AUTHORS: my-custom-claude\n"
                "          GEMINI_AUDIT_BOT_AUTHORS: my-gemini-bot\n"
                "        run: echo code-mower/gate\n",
                encoding="utf-8",
            )
            mixed_authors = agent_rules.existing_gate_author_inputs(
                mixed_custom_dir, author_env_vars=("CODEX_BOT_AUTHORS",)
            )
            self.assertIsNotNone(mixed_authors)
            assert mixed_authors is not None
            self.assertIn("CODEX_BOT_AUTHORS", mixed_authors["audit_bot_authors_json"])
            self.assertIn("CLAUDE_AUDIT_BOT_AUTHORS", mixed_authors["audit_bot_authors_json"])
            self.assertIn("toJSON('my-custom-claude')", mixed_authors["audit_bot_authors_json"])
            self.assertIn("GEMINI_AUDIT_BOT_AUTHORS", mixed_authors["audit_bot_authors_json"])
            self.assertIn("toJSON('my-gemini-bot')", mixed_authors["audit_bot_authors_json"])
            # --easy help text accurately documents preserving detected thin-caller or explicit profile
            help_buf = io.StringIO()
            with contextlib.redirect_stdout(help_buf), self.assertRaises(SystemExit) as help_exit:
                code_mower_init.main(["--help"])
            self.assertEqual(help_exit.exception.code, 0)
            self.assertIn("preserving an explicit --profile or detected thin-caller profile", " ".join(help_buf.getvalue().split()))
            # Switching profiles on a custom audit_bot_authors_json missing newly selected lanes fails closed
            custom_json_dir = td / "custom-json-profile-switch"
            (custom_json_dir / ".github/workflows").mkdir(parents=True)
            (custom_json_dir / ".github/workflows/code-mower-gate.yml").write_text(
                agent_rules.render_thin_gate_caller_workflow(
                    reusable_ref="v1.8.0",
                    lane_profile="recommended",
                    author_inputs={"audit_bot_authors_json": '{"CODEX_BOT_AUTHORS":"my-codex","CLAUDE_AUDIT_BOT_AUTHORS":"my-claude"}'},
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_3m, profile_id="deep_review", package_mode=True, repo_root=custom_json_dir, reusable_gate_ref="v1.8.1")
            # Malformed JSON, non-object JSON, non-string values, and substring-only spoofing in custom audit_bot_authors_json fail closed
            for bad_custom_json in (
                "{not-json",
                '["CLAUDE_AUDIT_BOT_AUTHORS","CODEX_BOT_AUTHORS"]',
                '{"CLAUDE_AUDIT_BOT_AUTHORS":123,"CODEX_BOT_AUTHORS":"ok"}',
                '{"OTHER_BOT_AUTHORS":"CLAUDE_AUDIT_BOT_AUTHORS,CODEX_BOT_AUTHORS"}',
                "${{ vars.OPAQUE_AUTHORS_JSON }}",
            ):
                with self.subTest(bad_custom_json=bad_custom_json), self.assertRaises(ValueError):
                    agent_rules.render_thin_gate_caller_workflow(
                        reusable_ref="v1.8.0",
                        author_inputs={"audit_bot_authors_json": bad_custom_json},
                    )
            # Unportable standalone author override expression fails closed
            (custom_std_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Eval\n        env:\n          CLAUDE_AUDIT_BOT_AUTHORS: ${{ steps.x.outputs.bots }}\n        run: echo ok\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=custom_std_dir, reusable_gate_ref="v1.8.0")
            (custom_std_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - name: Eval\n        env:\n          CODE_MOWER_GATE_AUTOMERGE_TOKEN: ${{ steps.mint.outputs.token }}\n        run: gh pr merge 1 --auto\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=custom_std_dir, reusable_gate_ref="v1.8.0")
            bad_am_ctx_dir = td / "standalone-bad-am-ctx"
            (bad_am_ctx_dir / ".github/workflows").mkdir(parents=True)
            (bad_am_ctx_dir / ".github/workflows/code-mower-gate.yml").write_text(
                "name: Gate\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    env:\n      CODE_MOWER_GATE_ENABLE_AUTO_MERGE: ${{ steps.check.outputs.am }}\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=bad_am_ctx_dir, reusable_gate_ref="v1.8.0")
            # .gitignore keeps root .code-mower/AGENT_RULES.md trackable while recursively ignoring runtime state & nested .code-mower/
            ign_rules = subprocess.run(["git", "check-ignore", agent_rules.AGENT_RULES_PATH], cwd=ROOT, capture_output=True, text=True, check=False)
            ign_state = subprocess.run(["git", "check-ignore", ".code-mower/runtime-state.json"], cwd=ROOT, capture_output=True, text=True, check=False)
            ign_nested_state = subprocess.run(["git", "check-ignore", "sub/.code-mower/runtime-state.json"], cwd=ROOT, capture_output=True, text=True, check=False)
            ign_nested_rules = subprocess.run(["git", "check-ignore", "sub/.code-mower/AGENT_RULES.md"], cwd=ROOT, capture_output=True, text=True, check=False)
            self.assertNotEqual(ign_rules.returncode, 0, msg=f"AGENT_RULES.md should not be gitignored: {ign_rules.stdout}")
            self.assertEqual(ign_state.returncode, 0, msg="runtime state under .code-mower/ should stay gitignored")
            self.assertEqual(ign_nested_state.returncode, 0, msg="nested sub/.code-mower/ runtime state should stay gitignored")
            self.assertEqual(ign_nested_rules.returncode, 0, msg="nested sub/.code-mower/AGENT_RULES.md should stay gitignored")
            # Target repo ignoring .code-mower/ triggers a clear warning in init plan; recursive un-ignore pattern clears it
            ign_repo = td / "ignored-agent-rules-repo"
            ign_repo.mkdir()
            (ign_repo / ".gitignore").write_text(".code-mower/\n", encoding="utf-8")
            ign_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=ign_repo)
            self.assertTrue(
                any(agent_rules.AGENT_RULES_PATH in w and "!/.code-mower/AGENT_RULES.md" in w for w in ign_plan.data["warnings"]),
                msg=ign_plan.data["warnings"],
            )
            self.assertIn("!/.code-mower/AGENT_RULES.md", ign_plan.text)
            # init --apply (both plain text and --json) also surfaces the .gitignore warning
            (ign_repo / "code-mower.yml").write_text(STARTER_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            prev_ign_cwd = Path.cwd()
            try:
                os.chdir(ign_repo)
                txt_buf, json_buf = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(txt_buf):
                    rc_txt = code_mower_init.main(["code-mower.yml", "--apply", "--output-dir", str(td / "ign-out-txt"), "--skip-actionlint", "--skip-github-labels"])
                with contextlib.redirect_stdout(json_buf):
                    rc_json = code_mower_init.main(["code-mower.yml", "--apply", "--output-dir", str(td / "ign-out-json"), "--skip-actionlint", "--skip-github-labels", "--json"])
            finally:
                os.chdir(prev_ign_cwd)
            self.assertEqual(rc_txt, 0)
            self.assertEqual(rc_json, 0)
            self.assertIn("Warnings:", txt_buf.getvalue())
            self.assertIn("!/.code-mower/AGENT_RULES.md", txt_buf.getvalue())
            apply_json = json.loads(json_buf.getvalue())
            self.assertTrue(
                any(agent_rules.AGENT_RULES_PATH in w and "!/.code-mower/AGENT_RULES.md" in w for w in apply_json["warnings"]),
                msg=apply_json,
            )
            (ign_repo / ".gitignore").write_text("**/.code-mower/\n!/.code-mower/\n/.code-mower/*\n!/.code-mower/AGENT_RULES.md\n", encoding="utf-8")
            unign_plan = code_mower_init.render_init_plan(cfg_obj, package_mode=True, repo_root=ign_repo)
            self.assertFalse(any(agent_rules.AGENT_RULES_PATH in w for w in unign_plan.data["warnings"]))

            actionlint_bin = shutil.which("actionlint")
            if actionlint_bin is not None:
                c1, c2, c3, c4, c5, c6, c7, c8, c9 = (
                    td / "caller-no-app.yml", td / "caller-with-app.yml", td / "caller-am-expr.yml",
                    td / "caller-str-expr.yml", td / "caller-truthy.yml", td / "caller-custom.yml",
                    td / "caller-no-sec.yml", td / "caller-mig-custom.yml", td / "caller-extra-lane.yml",
                )
                c1.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0"), encoding="utf-8")
                c2.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref=VALID_SHA, use_github_app_token=True), encoding="utf-8")
                c3.write_text(expr_gate["rendered_text"], encoding="utf-8")
                c4.write_text(mig_str_gate["rendered_text"], encoding="utf-8")
                c5.write_text(truthy_gate["rendered_text"], encoding="utf-8")
                c6.write_text(custom_gate["rendered_text"], encoding="utf-8")
                c7.write_text(no_sec_gate["rendered_text"], encoding="utf-8")
                c8.write_text(mig_custom_gate["rendered_text"], encoding="utf-8")
                c9.write_text(extra_lane_gate["rendered_text"], encoding="utf-8")
                c10 = td / "caller-custom-3lane.yml"
                c10.write_text(custom_3lane_gate["rendered_text"], encoding="utf-8")
                c11 = td / "caller-wf-run.yml"
                c11.write_text(wf_run_bump_gate["rendered_text"], encoding="utf-8")
                c12 = td / "caller-nested-authors.yml"
                c12.write_text(nested_lane_bump_gate["rendered_text"], encoding="utf-8")
                res = subprocess.run([actionlint_bin, str(REUSABLE_WORKFLOW_PATH), str(c1), str(c2), str(c3), str(c4), str(c5), str(c6), str(c7), str(c8), str(c9), str(c10), str(c11), str(c12)], text=True, capture_output=True, check=False)
                self.assertEqual(res.returncode, 0, msg=f"{res.stdout}\n{res.stderr}")


if __name__ == "__main__":
    unittest.main()
