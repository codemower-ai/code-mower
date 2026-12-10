from __future__ import annotations

import shutil
import subprocess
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
        for expected in ("<= 450", "`regulated`", "Configured builders:** `codex`, `claude`", "CODE_MOWER_BUILDER:codex", "code-mower preflight --builder codex"):
            self.assertIn(expected, custom)

    def test_render_agent_rules_rejects_invalid_inputs_fail_closed(self) -> None:
        for bad_lines in (0, -1, 99, 5001, True, False, 600.0, "600"):
            with self.subTest(max_pr_lines=bad_lines), self.assertRaises(ValueError):
                agent_rules.render_agent_rules_markdown(max_pr_lines=bad_lines)  # type: ignore[arg-type]

        for bad_profile in ("", "unknown", "TEAM", "team\n", "team ", "solo\x00", None, 123):
            with self.subTest(policy_profile=bad_profile), self.assertRaises(ValueError):
                agent_rules.render_agent_rules_markdown(policy_profile=bad_profile)  # type: ignore[arg-type]

        bad_builder_cases = (
            "codex", b"codex", [""], ["codex\n## evil"], ["codex\r"], ["codex\x00"],
            ["codex; rm -rf /"], ["../codex"], ["-bad"], ["codex`cmd`"], ["codex claude"], [123],
        )
        for bad_builders in bad_builder_cases:
            with self.subTest(builders=bad_builders), self.assertRaises(ValueError):
                agent_rules.render_agent_rules_markdown(builders=bad_builders)  # type: ignore[arg-type]

    def test_render_thin_gate_caller_validates_refs_and_toggles_app_secrets(self) -> None:
        for ref in ("v1.8.0", "v0.9.4", VALID_SHA):
            with self.subTest(ref=ref):
                rendered = agent_rules.render_thin_gate_caller_workflow(reusable_ref=ref)
                self.assertIn(f"uses: {agent_rules.REUSABLE_GATE_WORKFLOW}@{ref}", rendered)
                self.assertIn("use_github_app_token: false", rendered)
                self.assertNotIn("secrets:", rendered)
                self.assertTrue(25 <= len(rendered.splitlines()) <= 35)

        with_app = agent_rules.render_thin_gate_caller_workflow(reusable_ref=VALID_SHA, use_github_app_token=True, policy_profile="solo")
        for expected in (
            "policy_profile: solo", "use_github_app_token: true",
            "CODE_MOWER_APP_ID: ${{ secrets.CODE_MOWER_APP_ID }}",
            "CODE_MOWER_APP_PRIVATE_KEY: ${{ secrets.CODE_MOWER_APP_PRIVATE_KEY }}",
        ):
            self.assertIn(expected, with_app)
        self.assertNotIn("secrets: inherit", with_app)

        bad_refs = (
            "main", "master", "HEAD", "v1", "v1.8", "v01.0.0", "../bad",
            "v1.8.0\nrun: pwn", "v1.8.0 # comment", "v1.8.0; echo hi", "v1.8.0\x00",
            "A" * 40, "a" * 39, "", None, 123,
        )
        for bad_ref in bad_refs:
            with self.subTest(bad_ref=bad_ref), self.assertRaises(ValueError):
                agent_rules.render_thin_gate_caller_workflow(reusable_ref=bad_ref)  # type: ignore[arg-type]
        for bad_flag in ("true", 1, None):
            with self.assertRaises(ValueError):
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", use_github_app_token=bad_flag)  # type: ignore[arg-type]

    def test_init_wiring_emits_agent_rules_and_optional_thin_caller(self) -> None:
        cfg = load_config(STARTER_CONFIG)
        plan = code_mower_init.render_init_plan(
            cfg, package_mode=True, repo_root=ROOT, reusable_gate_ref="v1.8.0", use_github_app_token=True
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            result = code_mower_init.apply_init_plan(plan, out, source_root=ROOT)
            self.assertNotIn(str(out / agent_rules.AGENT_RULES_PATH), result["placeholder_files"])
            self.assertEqual((out / agent_rules.AGENT_RULES_PATH).read_text(encoding="utf-8"), agent_rules.render_agent_rules_markdown())
            self.assertEqual(
                (out / ".github/workflows/code-mower-gate.yml").read_text(encoding="utf-8"),
                agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0", use_github_app_token=True),
            )
        no_rules = code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, include_agent_rules=False)
        self.assertNotIn(agent_rules.AGENT_RULES_PATH, {e["path"] for e in no_rules.data["generated_files"]})
        with self.assertRaises(ConfigError):
            code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, reusable_gate_ref="main")
        with self.assertRaises(ConfigError):
            code_mower_init.render_init_plan(cfg, package_mode=True, repo_root=ROOT, use_github_app_token=True)

    def test_reusable_gate_workflow_schema_syntax_and_actionlint(self) -> None:
        self.assertTrue(REUSABLE_WORKFLOW_PATH.is_file())
        parsed = yaml.safe_load(REUSABLE_WORKFLOW_PATH.read_text(encoding="utf-8"))
        wf_call = (parsed.get("on") or parsed.get(True))["workflow_call"]
        self.assertEqual(wf_call["inputs"]["pr_number"]["type"], "string")
        self.assertEqual(wf_call["inputs"]["policy_profile"]["type"], "string")
        self.assertEqual(wf_call["inputs"]["use_github_app_token"]["type"], "boolean")
        self.assertIn("CODE_MOWER_APP_ID", wf_call["secrets"])
        self.assertIn("CODE_MOWER_APP_PRIVATE_KEY", wf_call["secrets"])
        gate_run = parsed["jobs"]["gate"]["steps"][-1]["run"]
        py_src = gate_run.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        compile(py_src, str(REUSABLE_WORKFLOW_PATH), "exec")

        actionlint_bin = shutil.which("actionlint")
        if actionlint_bin is None:
            self.skipTest("actionlint binary not installed in PATH")
        with tempfile.TemporaryDirectory() as tmp:
            c1, c2 = Path(tmp) / "caller-no-app.yml", Path(tmp) / "caller-with-app.yml"
            c1.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref="v1.8.0"), encoding="utf-8")
            c2.write_text(agent_rules.render_thin_gate_caller_workflow(reusable_ref=VALID_SHA, use_github_app_token=True), encoding="utf-8")
            res = subprocess.run([actionlint_bin, str(REUSABLE_WORKFLOW_PATH), str(c1), str(c2)], text=True, capture_output=True, check=False)
            self.assertEqual(res.returncode, 0, msg=f"{res.stdout}\n{res.stderr}")


if __name__ == "__main__":
    unittest.main()
