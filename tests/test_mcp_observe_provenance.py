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

            # Explicit non-default base_ref with weakened policy still loads policy from default branch `main`.
            _git(repo, "checkout", "-q", "-b", "stacked-base", "main")
            _commit(repo, ".code-mower/policy.yml", "version: 2\npreset: solo\nlanes: [claude]\n", "feat: weaken policy on stacked base\n\nCODE_MOWER_BUILDER:antigravity")
            _git(repo, "checkout", "-q", "-b", "antigravity/stacked-child", "stacked-base")
            _commit(repo, "stacked.py", "s = 2\n", "feat: stacked child\n\nCODE_MOWER_BUILDER:antigravity")
            stacked = prov.verify_workspace_provenance(repo, base_ref="stacked-base", declared_builder="antigravity", env={})
            self.assertEqual(
                (stacked["ok"], stacked["status"], stacked["commits_inspected"], stacked["configured_lanes"], stacked["eligible_reviewers"]),
                (True, "verified", 1, ["claude", "codex", "antigravity"], ["claude", "codex"]),
            )

            # Any commit lacking a CODE_MOWER_BUILDER trailer fails closed.
            _git(repo, "checkout", "-q", "antigravity/feat")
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

    def test_custom_lane_identities_and_legacy_trailer_alias_normalization(self) -> None:
        def _lane(name: str, provider: str, *, author_lane: str = "", trailer_lane: str = "", info: bool = False) -> str:
            extra = (f"    author_lane: {author_lane}\n" if author_lane else "") + (f"    trailer_lane: {trailer_lane}\n" if trailer_lane else "")
            extra += "    informational: true\n    merge_authority: false\n" if info else "    merge_authority: true\n"
            return (
                f"  {name}:\n    type: audit\n    provider: {provider}\n    driver: local_cli\n{extra}"
                f"    labels:\n      needs: needs-{name}-audit\n      done: {name}-audit-done\n      blocked: {name}-audit-blocked\n"
                "    token_env:\n      - GITHUB_TOKEN\n"
            )

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "custom-identities"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            _git(repo, "config", "user.name", "Test User")
            _git(repo, "config", "user.email", "test@example.com")
            _commit(repo, "code-mower.yml", (
                "version: 1\nproject:\n  name: demo\n  state_dir: .cache/cm\n"
                "repositories:\n  - slug: acme/demo\n    default_branch: main\nmerge_authority_excludes_author: true\n"
                "builder_identity:\n  trailers:\n"
                "    'CODE_MOWER_BUILDER: custom__codex_bot': primary\n"
                "    'CODE_MOWER_BUILDER: codex': primary\n"
                "    'CODE_MOWER_BUILDER : my_claude__bot': claude\n"
                "lanes:\n"
                + _lane("primary", "codex", author_lane="custom-primary", trailer_lane="custom_codex")
                + _lane("backup_codex", "codex")
                + _lane("secondary", "claude", author_lane="custom-secondary")
                + _lane("local_primary", "local-llm", author_lane="primary")
                + _lane("info_bridge", "codex", author_lane="claude", info=True)
            ), "add custom identity legacy config")

            # Declared codex (no custom trailer) still excludes `primary`, `backup_codex`, AND `local_primary` (whose author_lane `primary` maps to codex).
            decl_codex = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="codex", env={})
            self.assertEqual((decl_codex["ok"], decl_codex["eligible_reviewers"]), (True, ["secondary"]))
            self.assertEqual(set(decl_codex["excluded_lanes"]), {"primary", "backup_codex", "local_primary"})

            # Custom author_lane/trailer_lane must NOT bypass provider: codex exclusion; canonical fallback preserves raw target `primary`.
            _git(repo, "checkout", "-q", "-b", "codex/work")
            _commit(repo, "a.py", "a = 1\n", "feat: a\n\nCODE_MOWER_BUILDER:gpt")
            by_provider = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="codex", env={})
            self.assertEqual((by_provider["ok"], by_provider["eligible_reviewers"]), (True, ["secondary"]))
            self.assertEqual(set(by_provider["excluded_lanes"]), {"primary", "backup_codex", "local_primary"})

            # Legacy trailer aliases normalize to canonical backing vendor, match declared_builder, AND keep raw alias for exclusion.
            _git(repo, "checkout", "-q", "-b", "custom/alias-work", "main")
            _commit(repo, "b.py", "b = 1\n", "feat: b\n\nCODE_MOWER_BUILDER: custom__codex_bot")
            by_alias = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="codex", env={})
            self.assertEqual((by_alias["ok"], by_alias["status"], by_alias["observed_commit_builders"], by_alias["eligible_reviewers"]), (True, "verified", ["codex"], ["secondary"]))
            self.assertEqual(set(by_alias["excluded_lanes"]), {"primary", "backup_codex", "local_primary"})

            _git(repo, "checkout", "-q", "-b", "claude/alias-work", "main")
            _commit(repo, "c.py", "c = 1\n", "feat: c\n\nCODE_MOWER_BUILDER: my_claude__bot")
            by_claude = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="claude", env={})
            self.assertEqual((by_claude["ok"], by_claude["status"], by_claude["observed_commit_builders"], by_claude["eligible_reviewers"]), (True, "verified", ["claude"], ["primary", "backup_codex", "local_primary"]))


if __name__ == "__main__":
    unittest.main()
