import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from code_mower import __version__, agent_rules, config, onboarding_v2 as onboarding, policy_spec
from code_mower.policy_profiles import POLICY_PROFILES


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_obsolete_workflows(self):
        self.assertEqual(onboarding.ZERO_WORKFLOW_OBSOLETE_WORKFLOWS, {
            "code-mower-gate.yml", "code-mower-pr-ops.yml", "code-mower-agent-pr-labeler.yml",
            "codex-clear-stale.yml", "claude-clear-stale.yml", "codex-audit-labeler.yml",
            "claude-audit-labeler.yml", "needs-owner-notify.yml", "code-mower-fix-round-dispatch.yml",
            "audit-label-cleanup.yml", "hosted-bridge.yml", "weekly-status.yml",
            "code-mower-gate-health.yml", "local-audit-request.yml", "local-audit-publication.yml",
        })
        self.assertEqual(onboarding.ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS, {
            "local-cli-audit.yml", "local-audit-request.yml", "local-audit-publication.yml",
        })

    def test_git_origin(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, check=True)

        git("init", "-q")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/release/next")
        for url in ("git@github.com:owner/repo.git", "https://github.com/owner/repo"):
            git("config", "remote.origin.url", url)
            env = onboarding.detect_repo_environment(self.root)
            self.assertEqual((env.repo_slug, env.default_branch), ("owner/repo", "release/next"))

    def test_branch_fallback(self):
        for refs, expected in [({"main", "master"}, "main"), ({"master"}, "master"), (set(), "main")]:
            def run(args, branches=refs, **kwargs):
                exists = args[-1] == "refs/remotes/origin/HEAD" or args[-1].removeprefix("refs/heads/") in branches
                return subprocess.CompletedProcess(args, 0 if exists else 1, "origin/bad branch\n")

            with patch("subprocess.run", run):
                self.assertEqual(onboarding.detect_repo_environment(self.root).default_branch, expected)

    def test_branch_timeout(self):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("git", 5)) as run:
            self.assertEqual(onboarding._default_branch(self.root, "git"), "main")
            self.assertEqual({call.kwargs["timeout"] for call in run.call_args_list}, {5})

    def test_invalid_roots_and_linked_configs(self):
        target = self.root / "target"
        self.assertRaises(ValueError, onboarding.detect_repo_environment, target)
        target.touch()
        self.assertRaises(ValueError, onboarding.detect_repo_environment, target)
        (self.root / "code-mower.yml").symlink_to(target)
        (self.root / ".code-mower").mkdir()
        (self.root / ".code-mower/policy.yml").symlink_to(target)
        env = onboarding.detect_repo_environment(self.root)
        self.assertFalse(env.has_legacy_config or env.has_policy_yml)

    def test_discovery_and_thin_plan(self):
        workflows = self.root / ".github/workflows"
        workflows.mkdir(parents=True)
        (self.root / "code-mower.yml").touch()
        (self.root / ".code-mower").mkdir()
        (self.root / ".code-mower/policy.yml").touch()
        legacy = ("CODE-MOWER-PR-OPS.YML", "code-mower-gate.yaml")
        for name in ("ci.yaml", *reversed(legacy)):
            (workflows / name).write_text("on: pull_request\n")
        for link in ("linked.yml", "weekly-status.yml", "code-mower.yaml"):
            (workflows / link).symlink_to("ci.yaml")
        env = onboarding.detect_repo_environment(self.root, git_bin="missing-git", which={"gh": "gh", "agy": "agy"}.get)
        self.assertEqual((env.to_dict()["repo_root"], env.repo_slug, env.default_branch), (str(self.root), "", "main"))
        self.assertTrue(env.has_policy_yml and env.has_legacy_config and env.has_legacy_workflows)
        self.assertEqual(env.available_clis, ("gh", "agy"))
        self.assertEqual(env.ci_workflows, (".github/workflows/ci.yaml",))
        self.assertEqual(env.legacy_workflows, tuple(f".github/workflows/{name}" for name in legacy))
        plan = onboarding.build_zero_guesswork_plan(env, preset="solo", workflow_mode=" THIN ")
        self.assertEqual(plan.workflows_to_prune, env.legacy_workflows)
        ((path, caller),) = plan.workflows_to_write
        self.assertEqual(path, ".github/workflows/code-mower.yml")
        self.assertEqual(caller, agent_rules.render_thin_gate_caller_workflow(
            reusable_ref=f"v{__version__}", policy_profile="solo", gate_publisher="cloud_app",
        ))
        workflow = yaml.load(caller, Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"pull_request_target", "issue_comment", "workflow_run", "workflow_dispatch"})
        self.assertEqual(workflow["jobs"]["gate"]["with"]["gate_publisher"], "cloud_app")
        if actionlint := shutil.which("actionlint"):
            subprocess.run([actionlint, "-"], input=caller, text=True, check=True, timeout=10)
        self.assertEqual(plan.next_steps[1], f"Commit .code-mower/policy.yml and add {path} and prune obsolete workflows")

    def test_existing_thin_callers(self):
        canonical, alternate = agent_rules.THIN_WORKFLOW_RELPATHS
        (self.root / canonical).parent.mkdir(parents=True)
        for path in (canonical, alternate):
            (self.root / path).write_text("on: pull_request\n")
        env = onboarding.detect_repo_environment(self.root)
        self.assertEqual((env.thin_workflows, env.ci_workflows), ((alternate, canonical), ()))
        zero = onboarding.build_zero_guesswork_plan(env)
        self.assertEqual(zero.workflows_to_prune, (alternate, canonical))
        self.assertIn("prune", zero.next_steps[1])
        thin = onboarding.build_zero_guesswork_plan(env, workflow_mode="thin")
        self.assertEqual(thin.workflows_to_prune, (alternate,))
        self.assertEqual(thin.workflows_to_write[0][0], canonical)

    def test_zero_workflow_presets(self):
        env = onboarding.detect_repo_environment(self.root)
        for name, profile in POLICY_PROFILES.items():
            plan = onboarding.build_zero_guesswork_plan(env, preset=name.upper())
            self.assertEqual(plan.workflows_to_write, ())
            self.assertEqual(plan.to_dict()["workflow_mode"], "zero_workflow")
            self.assertLessEqual(len(plan.policy_yml.splitlines()), 18)
            self.assertEqual(yaml.safe_load(plan.policy_yml).keys(), policy_spec.ALLOWED_TOP_LEVEL_KEYS - {"publication"})
            extra = policy_spec.REGULATED_BASELINE_PROTECTED_PATHS if name == "regulated" else ()
            self.assertEqual(policy_spec.load_policy_spec_text(plan.policy_yml), policy_spec.PolicySpec(
                version=2, preset=name, blocking_severities=profile.blocking_severities,
                p2_round_limit=None if name == "solo" else 6, lanes=("codex", "claude"), gate_publisher="cloud_app",
                protected_paths=config.DEFAULT_PROTECTED_PATHS + extra, max_diff_bytes=180000, max_pr_lines=600,
                publication=policy_spec.PublicationPolicy(include_structured_findings=name in {"solo", "team"}),
            ))
            self.assertEqual(
                plan.next_steps,
                (
                    "Install the Code Mower GitHub App on this repository",
                    "Commit .code-mower/policy.yml",
                    "Run code-mower doctor --packaged-starter --fix-branch-protection",
                    "Run code-mower smoke",
                    "Optional: run code-mower replay --last 5 (sends recent commit diffs to configured reviewer CLIs)",
                ),
            )
        for repo, preset, mode in [(None, "team", "thin"), (env, "other", "thin"), (env, None, "thin"), (env, "team", "full")]:
            self.assertRaises(ValueError, onboarding.build_zero_guesswork_plan, repo, preset=preset, workflow_mode=mode)

    def test_prompt(self):
        select = onboarding.prompt_preset_selection
        self.assertEqual(select(default="SOLO", is_interactive=False, input_fn=self.fail), "solo")
        self.assertRaises(ValueError, select, default="other", is_interactive=False)
        for replies, expected in [([""], "team"), (["1"], "solo"), (["3"], "regulated"), ([" Regulated "], "regulated"),
                                  ([EOFError], "team"), (["bad", "1"], "solo")]:
            output = io.StringIO()
            self.assertEqual(select(input_fn=Mock(side_effect=replies), output=output), expected)
            for i, profile in enumerate(POLICY_PROFILES.values(), 1):
                self.assertIn(f"{i}) {profile.name} — {profile.description}", output.getvalue())
        for replies in (["bad", "bad"], ["bad", EOFError]):
            self.assertRaises(ValueError, select, input_fn=Mock(side_effect=replies), output=io.StringIO())
