from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from code_mower import agent_rules, init as code_mower_init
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
            "Do not hand-roll complex parsers", "focused local tests", "code-mower upgrade", "Never self-audit", "`team`",
        ):
            self.assertIn(expected, first)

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
                self.assertIn(f"uses: {agent_rules.REUSABLE_GATE_WORKFLOW}@{ref}", rendered)
                self.assertIn(f'runtime_ref: "{ref}"', rendered)
                self.assertIn('lane_profile: "recommended"', rendered)
                self.assertIn("claude_audit_bot_authors: ${{ vars.CLAUDE_AUDIT_BOT_AUTHORS || '' }}", rendered)
                self.assertIn("codex_audit_bot_authors: ${{ vars.CODEX_BOT_AUTHORS || '' }}", rendered)
                self.assertIn("use_github_app_token: false", rendered)
                self.assertNotIn("secrets:", rendered)
                self.assertLessEqual(len(rendered.splitlines()), 40)

        with_app = agent_rules.render_thin_gate_caller_workflow(
            reusable_ref=VALID_SHA, use_github_app_token=True, policy_profile="solo", lane_profile="deep_review"
        )
        for expected in (
            'lane_profile: "deep_review"', 'policy_profile: "solo"', "use_github_app_token: true",
            "CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}",
            "CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}",
        ):
            self.assertIn(expected, with_app)
        self.assertNotIn("secrets: inherit", with_app)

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
        plan = code_mower_init.render_init_plan(
            cfg, profile_id="deep_review", package_mode=True, repo_root=ROOT, reusable_gate_ref="v1.8.0", use_github_app_token=True
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            result = code_mower_init.apply_init_plan(plan, out, source_root=ROOT)
            self.assertNotIn(str(out / agent_rules.AGENT_RULES_PATH), result["placeholder_files"])
            self.assertEqual((out / agent_rules.AGENT_RULES_PATH).read_text(encoding="utf-8"), agent_rules.render_agent_rules_markdown())
            self.assertEqual(
                (out / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"),
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", use_github_app_token=True, lane_profile="deep_review"),
            )
        no_rules = code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, include_agent_rules=False)
        self.assertNotIn(agent_rules.AGENT_RULES_PATH, {e["path"] for e in no_rules.data["generated_files"]})
        with self.assertRaises(ConfigError):
            code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, reusable_gate_ref="main")
        with self.assertRaises(ConfigError):
            code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, use_github_app_token=True)

    def test_reusable_gate_workflow_schema_actionlint_and_runtime_behaviors(self) -> None:
        text = REUSABLE_WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertNotIn("github.workflow_sha", text)
        parsed = yaml.safe_load(text)
        wf_call = (parsed.get("on") or parsed.get(True))["workflow_call"]
        self.assertTrue(wf_call["inputs"]["runtime_ref"]["required"])
        self.assertEqual(wf_call["inputs"]["lane_profile"]["default"], "recommended")
        self.assertEqual(wf_call["inputs"]["use_github_app_token"]["type"], "boolean")
        for key in ("claude_audit_bot_authors", "codex_audit_bot_authors", "audit_bot_authors_json"):
            self.assertEqual(wf_call["inputs"][key]["type"], "string")
        self.assertIn("CODE_MOWER_APP_ID", wf_call["secrets"])
        self.assertIn("CODE_MOWER_APP_PRIVATE_KEY", wf_call["secrets"])

        validate_step = parsed["jobs"]["gate"]["steps"][0]["run"]
        for ref, expect_rc in (("v1.8.0", 0), (VALID_SHA, 0), ("main", 1), ("v1.8.0\nevil", 1)):
            proc = subprocess.run(["bash", "-c", validate_step], env={**os.environ, "RUNTIME_REF": ref}, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, expect_rc, msg=ref)
        gate_run = parsed["jobs"]["gate"]["steps"][-1]["run"]
        py_src = gate_run.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        compile(py_src, str(REUSABLE_WORKFLOW_PATH), "exec")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            bin_dir, posted = td / "bin", td / "posted.json"
            bin_dir.mkdir()
            sha = VALID_SHA
            gh_bin = bin_dir / "gh"
            gh_bin.write_text(
                f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\nargs = sys.argv[1:]\n"
                f"if '-X' in args and 'POST' in args: Path({str(posted)!r}).write_text(json.dumps(args)); sys.exit(0)\n"
                f"ep = args[-1]\n"
                f"if ep.endswith('/pulls/42'): print(json.dumps({{'number':42,'state':'open','commits':1,'base':{{'repo':{{'full_name':'owner/repo'}}}},'head':{{'sha':{sha!r},'ref':'feat/x','repo':{{'full_name':'owner/repo'}}}},'user':{{'login':'dev'}},'labels':[{{'name':'claude-audit-done'}}]}}))\n"
                f"elif '/labels' in ep: print(json.dumps([[{{'name':'claude-audit-done'}}]]))\n"
                f"elif '/comments' in ep: print(json.dumps([{{'id':101,'created_at':'2026-01-01T00:00:00Z','user':{{'login':'custom-claude-bot'}},'body':'Head SHA: `{sha}`\\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->'}}]))\n"
                f"elif '/commits?' in ep: print(json.dumps([{{'sha':{sha!r},'commit':{{'message':'feat: x\\n\\nCODE_MOWER_BUILDER:codex'}}}}]))\n"
                f"elif '/actions/runs?' in ep and 'status=in_progress' in ep and os.environ.get('MOCK_INFLIGHT') == '1': print(json.dumps([{{'workflow_runs':[{{'id':77,'status':'in_progress','path':'.github/workflows/local-cli-audit.yml','head_sha':{sha!r},'created_at':'2026-01-01T00:05:00Z','pull_requests':[{{'number':42,'head':{{'sha':{sha!r}}}}}]}}]}}]))\n"
                f"elif '/actions/runs/77/jobs' in ep: print(json.dumps({{'jobs':[{{'name':'Claude audit','status':'in_progress','created_at':'2026-01-01T00:05:00Z'}}]}}))\n"
                f"else: print('[]')\n",
                encoding="utf-8",
            )
            gh_bin.chmod(0o755)
            base_env = {
                **os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "PYTHONPATH": str(ROOT / "src"),
                "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "99", "GH_TOKEN": "tok",
                "INPUT_PR_NUMBER": "42", "INPUT_LANE_PROFILE": "recommended", "INPUT_POLICY_PROFILE": "team",
                "INPUT_CLAUDE_AUDIT_BOT_AUTHORS": "custom-claude-bot", "EVENT_HEAD_SHA": sha,
                "CALLER_CONFIG_PATH": str(ROOT / "code-mower.yml"),
            }
            ok = subprocess.run([sys.executable, "-c", py_src], env=base_env, text=True, capture_output=True, check=False)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("state=success", posted.read_text(encoding="utf-8"))

            inflight = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "MOCK_INFLIGHT": "1"}, text=True, capture_output=True, check=False)
            self.assertEqual(inflight.returncode, 0, inflight.stderr)
            self.assertIn("state=pending", posted.read_text(encoding="utf-8"))
            self.assertIn("audit in flight: Claude", inflight.stdout)

            bad_prof = subprocess.run([sys.executable, "-c", py_src], env={**base_env, "INPUT_LANE_PROFILE": "nonexistent"}, text=True, capture_output=True, check=False)
            self.assertEqual(bad_prof.returncode, 0, bad_prof.stderr)
            self.assertIn("state=failure", posted.read_text(encoding="utf-8"))

            actionlint_bin = shutil.which("actionlint")
            if actionlint_bin is not None:
                c1, c2 = td / "caller-no-app.yml", td / "caller-with-app.yml"
                c1.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0"), encoding="utf-8")
                c2.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref=VALID_SHA, use_github_app_token=True), encoding="utf-8")
                res = subprocess.run([actionlint_bin, str(REUSABLE_WORKFLOW_PATH), str(c1), str(c2)], text=True, capture_output=True, check=False)
                self.assertEqual(res.returncode, 0, msg=f"{res.stdout}\n{res.stderr}")


if __name__ == "__main__":
    unittest.main()
