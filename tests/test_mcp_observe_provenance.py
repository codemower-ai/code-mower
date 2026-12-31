"""Unit tests for Observe MCP fail-closed provenance and base-ref reviewer eligibility."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from code_mower import mcp_observe_provenance as prov
from code_mower import mcp_observe_workspace as ws

FORBIDDEN_CLI_BINS = frozenset({"claude", "codex", "gemini", "antigravity", "devin", "grok", "curl", "wget"})


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, rel: str, content: str, msg: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", msg)


def _init_repo(path: Path, *, policy_text: str = "version: 2\npreset: solo\nlanes: [claude, codex, antigravity]\n") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    _commit(path, ".code-mower/policy.yml", policy_text, "add policy")
    return path.resolve()


class McpObserveProvenanceTests(unittest.TestCase):
    def test_verified_conflict_mixed_unattributed_assignees_and_base_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp).resolve() / "repo")
            # Shared agent.json must NEVER be used to infer builder identity.
            (repo / ".code-mower" / "agent.json").write_text(json.dumps({"builder": "codex"}), encoding="utf-8")

            # Clean branch with declared_builder only is NOT reported as "verified".
            decl_only = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="antigravity", env={})
            self.assertEqual((decl_only["ok"], decl_only["status"], decl_only["eligible_reviewers"]), (True, "declared_only", ["claude", "codex"]))

            _git(repo, "checkout", "-q", "-b", "antigravity/feat")
            # Weakening .code-mower/policy.yml in PR checkout must NOT weaken reviewer eligibility.
            _commit(repo, ".code-mower/policy.yml", "version: 2\npreset: solo\nlanes: [antigravity]\n", "feat: edit policy\n\nCODE_MOWER_BUILDER:antigravity")

            ok_res = ws.verify_workspace_provenance(repo, base_ref="main", declared_builder="antigravity", allowed_roots=[repo], env={})
            self.assertEqual((ok_res["ok"], ok_res["status"], ok_res["observed_commit_builders"], ok_res["eligible_reviewers"]), (True, "verified", ["antigravity"], ["claude", "codex"]))
            self.assertTrue(ok_res["base_ref"]["untrusted"] and len(ok_res["base_sha"]) == 40)

            no_decl = prov.verify_workspace_provenance(repo, base_ref="main", env={})
            self.assertIsNone(no_decl["declared_builder"])
            self.assertEqual(no_decl["eligible_reviewers"], ["claude", "codex"])

            # Conflicting declared_builder, builder:human label, or malformed labels fail closed.
            self.assertEqual(prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="codex", env={})["status"], "provenance_conflict")
            self.assertEqual(prov.verify_workspace_provenance(repo, base_ref="main", pr_labels=["builder:human"], env={})["status"], "provenance_conflict")
            self.assertEqual(prov.verify_workspace_provenance(repo, base_ref="main", pr_labels="builder:antigravity", env={})["status"], "provenance_conflict")  # type: ignore[arg-type]

            # PR bot assignee contributes to mixed-builder exclusion.
            assigned = prov.verify_workspace_provenance(repo, base_ref="main", pr_assignees=["chatgpt-codex-connector[bot]"], env={})
            self.assertEqual((assigned["ok"], assigned["mixed_builders"], assigned["eligible_reviewers"]), (True, True, ["claude"]))

            # Mixed-builder commits exclude ALL observed author vendor families.
            _commit(repo, "b.py", "y = 2\n", "feat: add b\n\nCODE_MOWER_BUILDER:codex")
            mixed = prov.verify_workspace_provenance(repo, base_ref="main", env={})
            self.assertEqual((mixed["ok"], mixed["mixed_builders"], mixed["status"], mixed["eligible_reviewers"]), (True, True, "mixed_builders", ["claude"]))
            self.assertEqual(set(mixed["excluded_lanes"]), {"codex", "antigravity"})

            # Merge commits are inspected for builder provenance on a clean single-vendor branch.
            _git(repo, "checkout", "-q", "-b", "merge-check", "main")
            _commit(repo, "m1.py", "m = 1\n", "feat: m1\n\nCODE_MOWER_BUILDER:antigravity")
            _git(repo, "checkout", "-q", "-b", "side-branch", "main")
            _commit(repo, "side.py", "s = 1\n", "feat: side\n\nCODE_MOWER_BUILDER:antigravity")
            _git(repo, "checkout", "-q", "merge-check")
            _git(repo, "merge", "-q", "--no-ff", "side-branch", "-m", "merge side\n\nCODE_MOWER_BUILDER:codex")
            merged = prov.verify_workspace_provenance(repo, base_ref="main", env={})
            self.assertEqual((merged["ok"], merged["mixed_builders"], merged["observed_commit_builders"], merged["eligible_reviewers"]), (True, True, ["antigravity", "codex"], ["claude"]))

            # Explicit non-default base_ref still loads policy from default branch `main` (cannot weaken policy).
            _git(repo, "checkout", "-q", "antigravity/feat")
            stacked = prov.verify_workspace_provenance(repo, base_ref="merge-check", env={})
            self.assertEqual(stacked["configured_lanes"], ["claude", "codex", "antigravity"])

            # Any commit lacking a CODE_MOWER_BUILDER trailer fails closed.
            _commit(repo, "c.py", "z = 3\n", "unattributed commit")
            unattr = prov.verify_workspace_provenance(repo, base_ref="main", env={})
            self.assertEqual((unattr["ok"], unattr["status"], unattr["eligible_reviewers"]), (False, "unattributed_commits", []))

    def test_custom_provider_lane_exclusion_invalid_policy_containment_and_zero_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # Legacy code-mower.yml with custom lane name backed by codex provider + containment check.
            custom = Path(root / "custom")
            custom.mkdir()
            _git(custom, "init", "-q", "-b", "main")
            _git(custom, "config", "user.name", "Test User")
            _git(custom, "config", "user.email", "test@example.com")
            _commit(custom, "code-mower.yml", (
                "version: 1\nproject:\n  name: demo\n  state_dir: .cache/cm\nrepositories:\n  - slug: acme/demo\n    default_branch: main\n"
                "merge_authority_excludes_author: true\nlanes:\n"
                "  primary:\n    type: audit\n    provider: codex\n    driver: local_cli\n    merge_authority: true\n"
                "    labels:\n      needs: needs-primary-audit\n      done: primary-audit-done\n      blocked: primary-audit-blocked\n    token_env:\n      - GITHUB_TOKEN\n"
                "  secondary:\n    type: audit\n    provider: claude\n    driver: local_cli\n    merge_authority: true\n"
                "    labels:\n      needs: needs-secondary-audit\n      done: secondary-audit-done\n      blocked: secondary-audit-blocked\n    token_env:\n      - GITHUB_TOKEN\n"
            ), "add legacy config")
            _git(custom, "checkout", "-q", "-b", "codex/work")
            _commit(custom, "x.py", "1\n", "feat: x\n\nCODE_MOWER_BUILDER:codex")

            res = prov.verify_workspace_provenance(custom, base_ref="main", declared_builder="codex", allowed_roots=[custom], env={})
            self.assertEqual((res["ok"], res["eligible_reviewers"], res["excluded_lanes"]), (True, ["secondary"], ["primary"]))
            self.assertEqual(prov.verify_workspace_provenance(custom, base_ref="main", allowed_roots=[root / "other"], env={})["error"], "workspace_not_allowed")

            bad = _init_repo(root / "bad-policy", policy_text="version: 999\ninvalid: true\n")
            _git(bad, "checkout", "-q", "-b", "antigravity/test")
            _commit(bad, "x.py", "1\n", "feat: x\n\nCODE_MOWER_BUILDER:antigravity")
            invoked, real_popen = [], subprocess.Popen
            def _spy(argv, *args, **kwargs):
                invoked.append(Path(str(argv[0])).name)
                return real_popen(argv, *args, **kwargs)
            with patch("subprocess.Popen", side_effect=_spy):
                bad_res = prov.verify_workspace_provenance(bad, base_ref="main", declared_builder="antigravity", env={})
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res["eligible_reviewers"], [])
            self.assertIn("invalid_base_policy", bad_res["warnings"])
            self.assertEqual(set(invoked), {"git"})
            self.assertTrue(set(invoked).isdisjoint(FORBIDDEN_CLI_BINS))


if __name__ == "__main__":
    unittest.main()
