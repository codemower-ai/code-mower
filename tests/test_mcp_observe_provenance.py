"""Unit tests for Observe MCP fail-closed provenance and base-ref reviewer eligibility."""

from __future__ import annotations

import json
import os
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

    def test_default_branch_policy_requires_origin_head_and_rejects_ambiguity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bare, seed, clone = root / "origin.git", root / "seed", root / "clone"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "trunk", str(bare)], check=True)
            subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True)
            for k, v in (("user.name", "Test User"), ("user.email", "test@example.com")):
                _git(seed, "config", k, v)
            _commit(seed, ".code-mower/policy.yml", "version: 2\npreset: solo\nlanes: [claude, codex, antigravity]\n", "authoritative policy")
            _git(seed, "push", "-q", "-u", "origin", "trunk")
            # Weakened `main` on origin must never override `origin/HEAD` (`trunk`).
            _git(seed, "checkout", "-q", "-b", "main")
            _commit(seed, ".code-mower/policy.yml", "version: 2\npreset: solo\nlanes: [antigravity]\n", "weakened main\n\nCODE_MOWER_BUILDER:antigravity")
            _git(seed, "push", "-q", "origin", "main")

            subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True)
            for k, v in (("user.name", "Test User"), ("user.email", "test@example.com")):
                _git(clone, "config", k, v)
            _git(clone, "checkout", "-q", "-b", "main", "origin/main")
            _git(clone, "checkout", "-q", "-b", "antigravity/work", "origin/trunk")
            _commit(clone, "feat.py", "x = 1\n", "feat: work\n\nCODE_MOWER_BUILDER:antigravity")
            self.assertEqual(prov.resolve_base_ref(clone, env={}), "origin/trunk")
            ok_res = prov.verify_workspace_provenance(clone, declared_builder="antigravity", env={})
            self.assertEqual((ok_res["ok"], ok_res["status"], ok_res["eligible_reviewers"]), (True, "verified", ["claude", "codex"]))

            # Missing, dangling, DWIM-spoofed, or chained refs/remotes/origin/HEAD fail closed.
            _git(clone, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
            self.assertIsNone(prov.resolve_base_ref(clone, env={}))
            missing = prov.verify_workspace_provenance(clone, base_ref="origin/main", declared_builder="antigravity", env={})
            self.assertEqual((missing["ok"], missing["status"], missing["eligible_reviewers"]), (False, "provenance_unverifiable", []))
            self.assertIn("default_branch_unresolved", missing["warnings"])
            _git(clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/nonexistent")
            _git(clone, "update-ref", "refs/tags/refs/remotes/origin/nonexistent", _git(clone, "rev-parse", "main"))
            self.assertIsNone(prov.resolve_base_ref(clone, env={}))
            _git(clone, "symbolic-ref", "refs/heads/hop", "refs/remotes/origin/trunk")
            _git(clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/heads/hop")
            self.assertIsNone(prov.resolve_base_ref(clone, env={}))
            _git(clone, "symbolic-ref", "refs/remotes/origin/alias", "refs/heads/main")
            _git(clone, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/alias")
            self.assertIsNone(prov.resolve_base_ref(clone, env={}))

            # Single fetched remote branch without refs/remotes/origin/HEAD must not impersonate default branch.
            single = root / "single-fetch"
            _git(root, "init", "-q", "-b", "main", str(single))
            _git(single, "remote", "add", "origin", str(bare))
            _git(single, "fetch", "-q", "origin", "main:refs/remotes/origin/main")
            self.assertIsNone(prov.resolve_base_ref(single, env={}))

            # Namespace dir `master/feature` is ignored, while dangling or real `master` fails closed as ambiguous.
            ambig = _init_repo(root / "ambig-local")
            _git(ambig, "branch", "master/feature")
            self.assertEqual(prov.resolve_base_ref(ambig, env={}), "main")
            _git(ambig, "branch", "-D", "master/feature")
            _git(ambig, "symbolic-ref", "refs/heads/master", "refs/heads/nonexistent")
            self.assertIsNone(prov.resolve_base_ref(ambig, env={}))
            _git(ambig, "branch", "-f", "master", "main")
            self.assertIsNone(prov.resolve_base_ref(ambig, env={}))
            ambig_res = prov.verify_workspace_provenance(ambig, base_ref="main", declared_builder="antigravity", env={})
            self.assertEqual((ambig_res["ok"], ambig_res["status"], ambig_res["eligible_reviewers"]), (False, "provenance_unverifiable", []))

    def test_git_discovery_containment_worktree_and_config_include_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            parent = _init_repo(root / "parent")
            _git(parent, "checkout", "-q", "-b", "antigravity/parent")
            _commit(parent, "p.py", "p = 1\n", "parent\n\nCODE_MOWER_BUILDER:antigravity")

            # Empty `.git` dir or plain subdir inside a parent repo must NOT escape allowed_roots upward.
            fake_sub = parent / "fake-sub"
            (fake_sub / ".git").mkdir(parents=True)
            plain_sub = parent / "plain-sub"
            plain_sub.mkdir()
            for candidate in (fake_sub, plain_sub):
                res = prov.verify_workspace_provenance(candidate, base_ref="main", allowed_roots=[candidate], env={})
                self.assertEqual((res["ok"], res["status"], res["error"]), (False, "invalid_workspace", "not_a_git_repository"))
                self.assertIsNone(prov.resolve_base_ref(candidate, allowed_roots=[candidate], env={}))

            # Escaping `.git` gitfile fails closed before invoking git.
            escaped = root / "escaped"
            escaped.mkdir()
            (escaped / ".git").write_text(f"gitdir: {parent / '.git'}\n", encoding="utf-8")
            esc_res = prov.verify_workspace_provenance(escaped, base_ref="main", allowed_roots=[escaped], env={})
            self.assertEqual((esc_res["ok"], esc_res["status"], esc_res["error"]), (False, "invalid_workspace", "git_metadata_outside_allowed_roots"))

            # Genuine linked worktree resolves safely within its own allowed_roots.
            wt = root / "linked-wt"
            _git(parent, "worktree", "add", "-q", "-b", "antigravity/wt", str(wt), "main")
            _commit(wt, "w.py", "w = 1\n", "wt\n\nCODE_MOWER_BUILDER:antigravity")
            wt_res = prov.verify_workspace_provenance(wt, base_ref="main", declared_builder="antigravity", allowed_roots=[wt], env={})
            self.assertEqual((wt_res["ok"], wt_res["status"], wt_res["eligible_reviewers"]), (True, "verified", ["claude", "codex"]))

            # `.git/config` `[include]`, `[includeIf]`, `config.worktree`, symlinked config, and escaping `core.worktree` fail closed under allowed_roots.
            repo = _init_repo(root / "cfg-check")
            _git(repo, "checkout", "-q", "-b", "antigravity/cfg")
            _commit(repo, "a.py", "a = 1\n", "feat\n\nCODE_MOWER_BUILDER:antigravity")
            cfg_file = repo / ".git" / "config"
            base_cfg = cfg_file.read_text(encoding="utf-8")
            trap_target = root / "trap.fifo"
            if hasattr(os, "mkfifo"):
                os.mkfifo(trap_target)
            else:
                trap_target.write_text("[core]\n\tbare = false\n", encoding="utf-8")

            for snippet in (f"\n[include]\n\tpath = {trap_target}\n", f"\n[includeIf \"gitdir:/\"]\n\tpath = {trap_target}\n"):
                cfg_file.write_text(base_cfg + snippet, encoding="utf-8")
                inc_res = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="antigravity", allowed_roots=[repo], env={})
                self.assertEqual((inc_res["ok"], inc_res["status"], inc_res["error"]), (False, "invalid_workspace", "git_config_include_rejected"))
                self.assertIsNone(prov.resolve_base_ref(repo, allowed_roots=[repo], env={}))

            cfg_file.write_text(base_cfg, encoding="utf-8")
            wt_cfg = repo / ".git" / "config.worktree"
            wt_cfg.write_text(f"[include]\n\tpath = {trap_target}\n", encoding="utf-8")
            wt_cfg_res = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="antigravity", allowed_roots=[repo], env={})
            self.assertEqual((wt_cfg_res["ok"], wt_cfg_res["status"], wt_cfg_res["error"]), (False, "invalid_workspace", "git_config_include_rejected"))
            wt_cfg.unlink()

            outside = root / "outside-wt"
            outside.mkdir()
            cfg_file.write_text(base_cfg + f"\n[core]\n\tworktree = {outside}\n", encoding="utf-8")
            bad_wt = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="antigravity", allowed_roots=[repo], env={})
            self.assertEqual((bad_wt["ok"], bad_wt["status"]), (False, "invalid_workspace"))

            cfg_file.unlink()
            ext_cfg = root / "ext.cfg"
            ext_cfg.write_text(base_cfg, encoding="utf-8")
            cfg_file.symlink_to(ext_cfg)
            sym_res = prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="antigravity", allowed_roots=[repo], env={})
            self.assertEqual((sym_res["ok"], sym_res["status"], sym_res["error"]), (False, "invalid_workspace", "git_config_symlink_rejected"))
            cfg_file.unlink()
            cfg_file.write_text(base_cfg, encoding="utf-8")

            # Git alternates and nested symlinks inside refs/objects fail closed under allowed_roots.
            alt_file = repo / ".git" / "objects" / "info" / "alternates"
            alt_file.parent.mkdir(parents=True, exist_ok=True)
            alt_file.write_text(f"{parent / '.git' / 'objects'}\n", encoding="utf-8")
            self.assertEqual(prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="antigravity", allowed_roots=[repo], env={})["error"], "git_alternates_rejected")
            alt_file.unlink()
            nested_sym = repo / ".git" / "refs" / "heads" / "ext-ref"
            nested_sym.symlink_to(parent / ".git" / "refs" / "heads" / "main")
            self.assertEqual(prov.verify_workspace_provenance(repo, base_ref="main", declared_builder="antigravity", allowed_roots=[repo], env={})["error"], "git_metadata_symlink_rejected")
            nested_sym.unlink()


if __name__ == "__main__":
    unittest.main()
