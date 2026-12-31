"""Unit tests for Observe MCP workspace discovery, fleet clone registry, and untrusted framing."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from code_mower import mcp_observe_workspace as ws

FORBIDDEN_CLI_BINS = frozenset({"claude", "codex", "gemini", "antigravity", "devin", "grok", "curl", "wget"})


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _init_git_repo(path: Path, *, slug: str = "acme/demo") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "remote", "add", "origin", f"https://github.com/{slug}.git")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "initial commit")
    return path.resolve()


class McpObserveWorkspaceTests(unittest.TestCase):
    def test_fleet_clone_registry_validates_paths_and_rejects_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            clone_a = _init_git_repo(root / "clone-a", slug="acme/demo")
            clone_b = _init_git_repo(root / "clone-b", slug="acme/demo")
            (sym_clone := root / "clone-link").symlink_to(clone_a)
            (sym_parent := root / "parent-link").symlink_to(root)
            cfg_path = root / "fleet.json"
            cfg_path.write_text(json.dumps({
                "repos": ["acme/demo", "acme/other"],
                "clones": {"acme/demo": [str(clone_a), {"path": str(clone_b), "label": "secondary", "github_repo_id": 42}, str(sym_clone), str(sym_parent / "clone-b"), str(root / "missing with space"), "relative/path", "/" + "a" * 5000]},
            }), encoding="utf-8")

            reg = ws.load_fleet_clone_registry(fleet_config=cfg_path)
            self.assertTrue(reg.exists and reg.error is None)
            entries = reg.clones_for_repo("ACME/DEMO")
            valid, invalid = [e for e in entries if e.valid], [e for e in entries if not e.valid]
            self.assertEqual({e.resolved_path for e in valid}, {clone_a, clone_b})
            self.assertEqual(next(e for e in valid if e.label == "secondary").github_repo_id, 42)
            self.assertTrue({"symlink_rejected", "missing_path", "non_absolute_path", "inaccessible_path"}.issubset({e.error for e in invalid}))
            self.assertTrue(all("missing with space" not in e.path for e in invalid))
            (sym_cfg := root / "fleet-link.json").symlink_to(cfg_path)
            self.assertEqual(ws.load_fleet_clone_registry(fleet_config=sym_cfg).error, "fleet_config_symlink_rejected")

    def test_workspace_discovery_precedence_containment_and_gitdir_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            r1, r2 = _init_git_repo(root / "r1", slug="acme/one"), _init_git_repo(root / "r2", slug="acme/two")
            r3, r4 = _init_git_repo(root / "r3", slug="acme/three"), _init_git_repo(root / "r4", slug="acme/four")
            outside = _init_git_repo(root / "outside", slug="acme/out")
            (non_git := root / "plain-dir").mkdir()
            (subdir := r4 / "src" / "pkg").mkdir(parents=True)

            # 1. Explicit tool arg inside allowlist beats mcp_roots, env, cwd.
            res1 = ws.resolve_workspace(workspace_root=r1, allowed_roots=[r1, r2], mcp_roots=[f"file://{r2}"], env={"CODE_MOWER_WORKSPACE_ROOT": str(r3)}, cwd=r4)
            self.assertEqual((res1["ok"], res1["source"], res1["workspace_root"], res1["repo"]), (True, "tool_arg", str(r1), "acme/one"))
            self.assertTrue(res1["branch"]["untrusted"])

            # Non-git CWD and unauthorized client mcp_roots must NOT expand filesystem access.
            self.assertEqual(ws.resolve_workspace(workspace_root=outside, mcp_roots=[str(root)], env={}, cwd=root)["error"], "workspace_not_allowed")
            self.assertEqual(ws.resolve_workspace(mcp_roots=[str(outside)], env={}, cwd=r4)["workspace_root"], str(r4))
            # Missing path outside allowlist returns workspace_not_allowed; empty .git dir fails validity check.
            self.assertEqual(ws.resolve_workspace(workspace_root=root / "nonexistent-outside", allowed_roots=[r1], env={})["error"], "workspace_not_allowed")
            (fake_git := root / "fake-git" / ".git").mkdir(parents=True)
            self.assertEqual(ws.resolve_workspace(workspace_root=fake_git.parent, allowed_roots=[fake_git.parent], env={})["error"], "not_a_git_repository")

            # External .git gitdir pointing outside allowed_roots fails closed before running git.
            escaped = root / "escaped"
            escaped.mkdir()
            (escaped / ".git").write_text(f"gitdir: {outside / '.git'}\n", encoding="utf-8")
            self.assertEqual(ws.resolve_workspace(workspace_root=escaped, allowed_roots=[escaped], env={})["error"], "git_metadata_outside_allowed_roots")

            # Ambiguous multi-clone repo lookup fails closed; ambient GIT_DIR does not spoof repo slug.
            cfg = root / "fleet.json"
            cfg.write_text(json.dumps({"repos": ["acme/one"], "clones": {"acme/one": [str(r1), str(_init_git_repo(root / "r1b", slug="acme/one"))]}}), encoding="utf-8")
            self.assertEqual(ws.resolve_workspace(repo="acme/one", fleet_registry=ws.load_fleet_clone_registry(fleet_config=cfg), env={})["error"], "ambiguous_repo_clones")
            self.assertEqual(ws.resolve_workspace(workspace_root=r1, allowed_roots=[r1], env={"GIT_DIR": str(outside / ".git")})["repo"], "acme/one")

            # 2-5. Authorized MCP SDK root object (skipping malformed URI) > env > CWD (including subdir!) > missing_workspace.
            res2 = ws.resolve_workspace(allowed_roots=[r2, r3, r4], mcp_roots=["file://[::1", SimpleNamespace(uri=f"file://{r2}")], env={"CODE_MOWER_WORKSPACE_ROOT": str(r3)}, cwd=r4)
            self.assertEqual((res2["ok"], res2["source"], res2["workspace_root"]), (True, "mcp_roots", str(r2)))
            res3 = ws.resolve_workspace(env={"CODE_MOWER_WORKSPACE_ROOT": str(r3)}, cwd=r4)
            self.assertEqual((res3["ok"], res3["source"], res3["workspace_root"]), (True, "env", str(r3)))
            res4 = ws.resolve_workspace(env={}, cwd=subdir)
            self.assertEqual((res4["ok"], res4["source"], res4["workspace_root"]), (True, "cwd", str(r4)))
            res5 = ws.resolve_workspace(env={}, cwd=non_git)
            self.assertEqual((res5["ok"], res5["status"], res5["error"]), (False, "missing_workspace", "missing_workspace"))

            with patch("pathlib.Path.cwd", side_effect=FileNotFoundError("deleted")):
                self.assertEqual(ws.resolve_workspace(env={})["status"], "missing_workspace")

    def test_registered_linked_worktrees_resolve_and_forged_gitdirs_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main_repo = _init_git_repo(root / "main-repo", slug="acme/worktree-demo")
            wt_dir = root / "wt-branch"
            _git(main_repo, "worktree", "add", "-q", "-b", "feat/wt", str(wt_dir), "main")
            wt_sub = wt_dir / "nested" / "pkg"
            wt_sub.mkdir(parents=True)

            # Registered linked worktree resolves explicitly even when main_repo is outside allowed_roots.
            cfg = root / "fleet.json"
            cfg.write_text(json.dumps({"repos": ["acme/worktree-demo"], "clones": {"acme/worktree-demo": [str(wt_dir)]}}), encoding="utf-8")
            reg = ws.load_fleet_clone_registry(fleet_config=cfg)
            for kwargs, expected_source in (
                ({"workspace_root": wt_dir, "allowed_roots": [wt_dir], "env": {}}, "tool_arg"),
                ({"workspace_root": wt_sub, "allowed_roots": [wt_dir], "env": {}}, "tool_arg"),
                ({"workspace_root": wt_dir, "fleet_registry": reg, "env": {}}, "tool_arg"),
                ({"repo": "acme/worktree-demo", "fleet_registry": reg, "env": {}}, "tool_arg"),
                ({"workspace_root": wt_dir, "env": {}, "cwd": wt_dir}, "tool_arg"),
                ({"mcp_roots": [wt_dir.as_uri()], "allowed_roots": [wt_dir], "env": {}}, "mcp_roots"),
            ):
                res = ws.resolve_workspace(**kwargs)
                self.assertEqual((res["ok"], res["source"], res["workspace_root"], res["repo"]), (True, expected_source, str(wt_dir), "acme/worktree-demo"))
                self.assertEqual(res["branch"]["text"], "feat/wt")

            # Relative gitdir pointers (Git 2.48+ worktree.useRelativePaths) also resolve safely.
            wt_rel = root / "wt-rel"
            _git(main_repo, "worktree", "add", "-q", "-b", "feat/rel", str(wt_rel), "main")
            (wt_rel / ".git").write_text("gitdir: ../main-repo/.git/worktrees/wt-rel\n", encoding="utf-8")
            (main_repo / ".git" / "worktrees" / "wt-rel" / "gitdir").write_text("../../../../wt-rel/.git\n", encoding="utf-8")
            res_rel = ws.resolve_workspace(workspace_root=wt_rel, allowed_roots=[wt_rel], env={})
            self.assertEqual((res_rel["ok"], res_rel["workspace_root"], res_rel["branch"]["text"]), (True, str(wt_rel), "feat/rel"))

            # Forged .git pointing to another worktree's gitdir (non-reciprocal backpointer) fails closed.
            forged = root / "forged-wt"
            forged.mkdir()
            (forged / ".git").write_text(f"gitdir: {main_repo / '.git' / 'worktrees' / 'wt-branch'}\n", encoding="utf-8")
            self.assertEqual(ws.resolve_workspace(workspace_root=forged, allowed_roots=[forged], env={})["error"], "git_metadata_outside_allowed_roots")

            # Relative gitdir traversing a symlink component fails closed.
            sym_hop = root / "sym-hop"
            sym_hop.mkdir()
            (sym_hop / "link").symlink_to(main_repo)
            (sym_hop / ".git").write_text("gitdir: link/.git/worktrees/wt-branch\n", encoding="utf-8")
            self.assertEqual(ws.resolve_workspace(workspace_root=sym_hop, allowed_roots=[sym_hop], env={})["error"], "git_metadata_symlink_rejected")

            # Tampered commondir escaping outside common git dir fails closed.
            other_repo = _init_git_repo(root / "other-repo", slug="acme/other")
            (main_repo / ".git" / "worktrees" / "wt-rel" / "commondir").write_text(f"{other_repo / '.git'}\n", encoding="utf-8")
            self.assertEqual(ws.resolve_workspace(workspace_root=wt_rel, allowed_roots=[wt_rel], env={})["error"], "git_metadata_outside_allowed_roots")

            # In-boundary fake gitdir whose commondir escapes outside allowed_roots fails closed.
            in_bound = root / "in-bound-escape"
            (in_bound / "fake-gd").mkdir(parents=True)
            (in_bound / ".git").write_text("gitdir: fake-gd\n", encoding="utf-8")
            (in_bound / "fake-gd" / "commondir").write_text(f"{other_repo / '.git'}\n", encoding="utf-8")
            self.assertEqual(ws.resolve_workspace(workspace_root=in_bound, allowed_roots=[in_bound], env={})["error"], "git_metadata_outside_allowed_roots")

            # In-boundary forged .git hijacking another worktree's gitdir fails closed.
            hijack = root / "hijack-wt"
            hijack.mkdir()
            (hijack / ".git").write_text(f"gitdir: {main_repo / '.git' / 'worktrees' / 'wt-branch'}\n", encoding="utf-8")
            self.assertEqual(ws.resolve_workspace(workspace_root=hijack, allowed_roots=[root], env={})["error"], "git_metadata_invalid")

            # Directory-form .git containing an escaping commondir fails closed.
            dir_escape = root / "dir-escape"
            (dir_escape / ".git").mkdir(parents=True)
            (dir_escape / ".git" / "commondir").write_text(f"{other_repo / '.git'}\n", encoding="utf-8")
            self.assertEqual(ws.resolve_workspace(workspace_root=dir_escape, allowed_roots=[dir_escape], env={})["error"], "git_metadata_outside_allowed_roots")

    def test_untrusted_framing_and_zero_llm_subprocesses(self) -> None:
        local_sample, secret = "/var/folders/xx/T/secret.py", "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        framed = ws.frame_untrusted_data(f"PR \x1b[31mtitle\x1b[0m {local_sample} {secret}", source="github_pr_title", max_chars=200)
        self.assertTrue(framed["untrusted"] and not framed["truncated"])
        self.assertIn("[redacted-path]", framed["text"])
        self.assertIn("[redacted]", framed["text"])
        for forbidden in (local_sample, secret, "\x1b"):
            self.assertNotIn(forbidden, framed["text"])
        self.assertTrue(ws.frame_untrusted_data("feature branch title long text", source="git_branch", max_chars=10)["truncated"])

        invoked, real_popen = [], subprocess.Popen
        def _spy(argv, *args, **kwargs):
            invoked.append(Path(str(argv[0])).name)
            return real_popen(argv, *args, **kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_git_repo(Path(tmp).resolve() / "repo")
            with patch("subprocess.Popen", side_effect=_spy):
                ws.resolve_workspace(workspace_root=repo, allowed_roots=[repo], env={})
        self.assertEqual(set(invoked), {"git"})
        self.assertTrue(set(invoked).isdisjoint(FORBIDDEN_CLI_BINS))


if __name__ == "__main__":
    unittest.main()
