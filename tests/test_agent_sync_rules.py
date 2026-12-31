from __future__ import annotations

import json
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from code_mower import agent_setup, agent_sync_rules, cli, config

def _run_cli(argv: list[str], *, env: dict[str, str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        return agent_setup.main(["sync-rules", *argv], env=env), out.getvalue(), err.getvalue()
class AgentSyncRulesTests(unittest.TestCase):
    def test_fresh_sync_idempotent_codex_home_and_evergreen_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, repo, claude_cfg, codex_home = (root := Path(tmp)) / "home", root / "repo", root / "custom-claude", root / "custom-codex"
            [d.mkdir(parents=True) for d in (home / ".gemini", claude_cfg, codex_home, home / ".grok", repo / ".grok")]
            env = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(claude_cfg), "CODEX_HOME": str(codex_home), "XDG_CONFIG_HOME": str(root / "xdg")}
            payload, rc = agent_sync_rules.run_sync_rules(env=env, home=home, cwd=repo)
            self.assertEqual((rc, payload["ok"], payload["schema"], payload["drifted_count"], {(r["tool"], r["scope"]): r["status"] for r in payload["results"] if r["kind"] == "local"}), (0, True, agent_sync_rules.SYNC_RULES_SCHEMA, 0, {("antigravity", "user"): "created", ("claude", "user"): "created", ("codex", "user"): "created", ("grok-build", "user"): "created", ("grok-build", "project"): "created"}))
            self.assertTrue((claude_cfg / "CLAUDE.md").is_file() and (codex_home / "AGENTS.md").is_file() and not (home / ".claude/CLAUDE.md").exists() and not (home / ".codex/AGENTS.md").exists() and (home / ".gemini/config/rules/code-mower-builder.md").read_text(encoding="utf-8").startswith("---\ntrigger: always_on\n---\n") and "builder:cursor" in (home / ".grok/RULES.md").read_text(encoding="utf-8") and "In Policy Spec v2 repos (`.code-mower/policy.yml`), `CODE_MOWER_BUILDER:grok-build` / `builder:grok-build` may also be used directly." in (home / ".grok/RULES.md").read_text(encoding="utf-8") and all(all(n in p.read_text(encoding="utf-8") for n in ("Applies in any repo configured with Code Mower (`.code-mower/policy.yml` or `.code-mower/AGENT_RULES.md`).", ".code-mower/policy.yml", ".code-mower/AGENT_RULES.md", "--base <target-ref>", "do not run `code-mower agent setup`", "Merge authorization clarity", "Do not pre-queue `gh pr merge --auto` as a builder", "code-mower:auto-merge", "gh pr merge <N> --squash --delete-branch --match-head-commit <head-sha>", "carrying the active `CODE_MOWER_BUILDER:<token>` trailer per Rule 2", "Owner-only merges on protected paths", "repo-configured `protected_paths` in `.code-mower/policy.yml`", *config.DEFAULT_PROTECTED_PATHS, "Never hand-edit verdict or override labels", "*-audit-done", "*-audit-blocked", "gate:override", "code-mower upgrade", "7. **Blocked fix rounds & Round-6 protected-path check-in:**", "genuine P2-only progress rounds", "CODE_MOWER_DECISION", "8. **Shared-workstation & worktree hygiene:**", f"`{tok}/<topic>`", "freshly fetched `origin/<default-branch>` (or target base branch for stacked PRs", "Never reset, rebase, check out, prune, remove, or push to another builder's branch or worktree", "fast-forward (`git pull --ff-only`) only when it is already on `main` with a clean working tree", "Background watchers and scheduled jobs must never mutate a shared checkout", "single-lane P2 convergence (`2` rounds on `solo`, `3` on `team`)", "9. **Owner-directed decisions & merges:**", "Never silently self-waive", "Option 1 `(Recommended)` first", "1–3 concise sentences of rationale (risk, velocity, reversibility, or cost)", "Reply 'Go' for Option 1 (Recommended)", "never making the owner copy-paste commands you can run", "explicitly confirms in the active conversation", "code-mower decide --repo <owner/repo> --pr <N> --head-sha <sha>", "--approve-protected-path --post", "as separate commands if both holds apply", "never `--admin`", "10. **Zero-config multi-model council:**", "code-mower council", "when supported by the installed CLI", "without asking for API keys or extra setup")) and all(stale not in p.read_text(encoding="utf-8") for stale in ("legacy `code-mower.yml`", "legacy `audit.protected_paths`", ".github/workflows/code-mower-gate.yml", "repo's `code-mower.yml`")) for p, tok in ((home / ".gemini/config/rules/code-mower-builder.md", "antigravity"), (claude_cfg / "CLAUDE.md", "claude"), (codex_home / "AGENTS.md", "codex"), (home / ".grok/RULES.md", "cursor"), (repo / ".grok/RULES.md", "cursor"))))
            (payload2, rc2), (payload3, rc3) = agent_sync_rules.run_sync_rules(env=env, home=home, cwd=repo), agent_sync_rules.run_sync_rules(print_hosted=True, env=env, home=home, cwd=repo)
            hosted2, hosted3 = [r for r in payload2["results"] if r["kind"] == "hosted"], [r for r in payload3["results"] if r["kind"] == "hosted"]
            self.assertTrue((rc2, {r["tool"] for r in hosted2}, rc3, stat.S_IMODE((root / "xdg/code-mower/agent-rules-state.json").stat().st_mode)) == (0, {"grok-bot", "muse"}, 0, 0o600) and all(r["status"] == "up_to_date" and not r["changed"] for r in payload2["results"] if r["kind"] == "local") and all(r["status"] == "unchanged" and not r["printed"] and "snippet" not in r and "bootstrap_pointer" not in r for r in hosted2) and all(r["status"] == "printed" and r["printed"] and "snippet" in r and "bootstrap_pointer" in r for r in hosted3))
            for item in hosted3:
                spec = agent_sync_rules.TOOL_SPECS[item["tool"]]
                pointer_lines = item["bootstrap_pointer"].strip().splitlines()
                self.assertEqual(len(pointer_lines), 5)
                for needle in ("In any Code Mower repo (`.code-mower/policy.yml` or `.code-mower/AGENT_RULES.md`):", ".code-mower/policy.yml", ".code-mower/AGENT_RULES.md", "commit first", f"code-mower preflight --builder {spec.builder_token}", "--base <target-ref>", "p2_round_limit", "owner check-in", f"CODE_MOWER_BUILDER:{spec.builder_token}", spec.pr_label, "amends/rebases/squashes", "code-mower upgrade", *config.DEFAULT_PROTECTED_PATHS, "repo-configured `protected_paths` in `.code-mower/policy.yml`", "CODE_MOWER_DECISION", "explicitly directed by the owner in the active conversation", "code-mower/gate", "--match-head-commit <head-sha>", "flow through git (`.code-mower/policy.yml` + `.code-mower/AGENT_RULES.md`)", "work in an isolated worktree from fresh origin/<default-branch> (or target base branch), never mutate another builder's branch/worktree or a dirty shared checkout"):
                    self.assertIn(needle, item["bootstrap_pointer"])
                for stale in ("legacy `code-mower.yml`", "legacy `audit.protected_paths`", ".github/workflows/code-mower-gate.yml"):
                    self.assertNotIn(stale, item["bootstrap_pointer"])
                    self.assertNotIn(stale, item["snippet"])
                if item["tool"] == "grok-bot":
                    self.assertIn("Co-Authored-By:", item["bootstrap_pointer"])
                for needle in ("Immutable 5-Line Bootstrap Pointer", item["bootstrap_pointer"].strip(), "7. **Blocked fix rounds & Round-6 protected-path check-in:**", "8. **Shared-workstation & worktree hygiene:**", "9. **Owner-directed decisions & merges:**", "10. **Zero-config multi-model council:**", "code-mower council", f"`{spec.builder_token}/<topic>`", f"code-mower preflight --builder {spec.builder_token}"):
                    self.assertIn(needle, item["snippet"])
    def test_delimited_frontmatter_crlf_size_limit_and_malformed_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            [(home := Path(tmp) / "home").joinpath(d).mkdir(parents=True) for d in (".gemini/config/rules", ".claude", ".codex")]
            agy_md, claude_md, codex_md = home / ".gemini/config/rules/code-mower-builder.md", home / ".claude/CLAUDE.md", home / ".codex/AGENTS.md"
            agy_md.write_text("---\ndefs: &d\n  k: v\ntrigger: manual\nref: *d\ndesc: |\n  keep\n  <!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\n  ---\n  <!-- END CODE_MOWER_GLOBAL_RULES -->\n---\n\n<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\nOLD\n<!-- END CODE_MOWER_GLOBAL_RULES -->\n\n# User Note\n", encoding="utf-8") and claude_md.write_text("# My Claude Notes\nKeep this untouched.\n", encoding="utf-8") and codex_md.write_bytes(b"Header\r\n<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\r\nOLD_BLOCK\r\n<!-- END CODE_MOWER_GLOBAL_RULES -->\r\nFooter\r\n")
            self.assertEqual(agent_sync_rules.run_sync_rules(tools="antigravity,claude,codex", env={"HOME": str(home)}, home=home, cwd=home)[1], 0)
            agy_out, x_raw = agy_md.read_text(encoding="utf-8"), codex_md.read_bytes().decode("utf-8")
            self.assertTrue("trigger: always_on\n" in agy_out and "trigger: manual" not in agy_out and "defs: &d\n" in agy_out and "ref: *d\n" in agy_out and "  <!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\n" in agy_out and agy_out.endswith("# User Note\n"))
            agy_md.write_text("---\n{globs: \"*.py\", desc: \"A & B\", trigger: manual}\n---\n", encoding="utf-8") and (home / ".codex/AGENTS.override.md").write_text("# Override\n", encoding="utf-8")
            self.assertEqual((agent_sync_rules.run_sync_rules(tools="antigravity", env={"HOME": str(home)}, home=home, cwd=home)[1], "trigger: always_on\n" in agy_md.read_text(encoding="utf-8")), (0, True))
            import ctypes, os as _os, sys as _sys  # noqa: E401
            closed, hmap = [], {}
            k32 = mock.Mock(CreateFileW=mock.Mock(side_effect=lambda p, *a: (h := 999 if (hmap.get("junc") and Path(p).name == ".codex") else (100 + len(hmap)), hmap.__setitem__(h, p))[0]), GetFileInformationByHandle=mock.Mock(side_effect=lambda h, p: (ctypes.c_uint32.from_address(ctypes.addressof(p._obj)).__setattr__("value", 0x410 if h == 999 else 0x10), 1)[1]), SetFileInformationByHandle=mock.Mock(side_effect=lambda h, cls, p, sz: (_os.replace(hmap[h], bytes(p._obj.FileName[: p._obj.FileNameLength]).decode("utf-16-le")), 1)[1]), CloseHandle=mock.Mock(side_effect=lambda h: closed.append(h)))
            fake_msvcrt = mock.Mock(open_osfhandle=mock.Mock(side_effect=lambda h, fl: _os.open(hmap[h], _os.O_RDONLY)))
            with mock.patch.object(agent_sync_rules.sys, "platform", "win32"), mock.patch.object(ctypes, "windll", mock.Mock(kernel32=k32), create=True), mock.patch.dict(_sys.modules, {"msvcrt": fake_msvcrt}):
                self.assertEqual((agent_sync_rules.run_sync_rules(tools="codex", env={"HOME": str(home.resolve())}, home=home.resolve(), cwd=home.resolve())[1], len(closed) > 0, k32.SetFileInformationByHandle.called, fake_msvcrt.open_osfhandle.called), (0, True, True, True))
                hmap["junc"] = True
                with self.assertRaises(agent_sync_rules.AgentSyncError) as rp_exc:
                    agent_sync_rules.run_sync_rules(tools="codex", env={"HOME": str(home.resolve())}, home=home.resolve(), cwd=home.resolve())
                self.assertEqual(rp_exc.exception.code, "UNSAFE_PATH")
            self.assertTrue("<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->" in (home / ".codex/AGENTS.override.md").read_text(encoding="utf-8") and claude_md.read_text(encoding="utf-8").startswith("# My Claude Notes\nKeep this untouched.\n\n<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\n") and x_raw.startswith("Header\r\n<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\r\n") and x_raw.endswith("<!-- END CODE_MOWER_GLOBAL_RULES -->\r\nFooter\r\n") and "OLD_BLOCK" not in x_raw)
            claude_md.write_bytes(claude_md.read_bytes().rstrip(b"\n")) and self.assertIn("Line-ending or trailing-newline", agent_sync_rules.run_sync_rules(tools="claude", dry_run=True, env={"HOME": str(home)}, home=home, cwd=home)[0]["results"][0]["diff"])
            with mock.patch.object(agent_sync_rules, "MAX_RULE_BYTES", 512), self.assertRaises(agent_sync_rules.AgentSyncError) as big:
                claude_md.write_text("short\n", encoding="utf-8") and agent_sync_rules.run_sync_rules(tools="claude", env={"HOME": str(home)}, home=home, cwd=home)
            self.assertEqual((big.exception.code, claude_md.read_text(encoding="utf-8")), ("FILE_TOO_LARGE", "short\n"))
            for bad in ("<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\nonly\n", "<!-- END CODE_MOWER_GLOBAL_RULES -->\n<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\n", "x <!-- BEGIN CODE_MOWER_GLOBAL_RULES -->\n<!-- END CODE_MOWER_GLOBAL_RULES -->\n"):
                agy_before, _ = agy_md.read_text(encoding="utf-8"), claude_md.write_text(bad, encoding="utf-8")
                with self.assertRaises(agent_sync_rules.AgentSyncError) as exc:
                    agent_sync_rules.run_sync_rules(tools="antigravity,claude", env={"HOME": str(home)}, home=home, cwd=home)
                self.assertEqual((exc.exception.code, agy_md.read_text(encoding="utf-8")), ("MALFORMED_MARKERS", agy_before))
    def test_missing_dirs_cursor_alias_legacy_project_and_dry_run_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, repo, env = (root := Path(tmp)) / "home", root / "repo", {"HOME": str(root / "home")}
            [d.mkdir(parents=True) for d in (home / ".cursor", repo / ".cursor")]
            (p_dry, rc_dry), (p_chk, rc_chk) = agent_sync_rules.run_sync_rules(dry_run=True, env=env, home=home, cwd=repo), agent_sync_rules.run_sync_rules(tools="cursor", check=True, env=env, home=home, cwd=repo)
            proj_dry = next(r for r in p_dry["results"] if r["kind"] == "local" and r["scope"] == "project_legacy")
            cursor_ui = next(r for r in p_chk["results"] if r["kind"] == "hosted" and r["state_key"] == "cursor-ui")
            self.assertTrue("7. **Blocked fix rounds & Round-6 protected-path check-in:**" in cursor_ui["snippet"] and "8. **Shared-workstation & worktree hygiene:**" in cursor_ui["snippet"] and "`cursor/<topic>`" in cursor_ui["snippet"] and "bootstrap_pointer" not in cursor_ui)
            self.assertEqual((rc_dry, (repo / ".cursor/AGENT.md").exists(), (home / ".config/code-mower/agent-rules-state.json").exists(), proj_dry["status"], proj_dry["display_name"], "+++ " in proj_dry["diff"], rc_chk, p_chk["ok"], p_chk["drifted_count"], (home / ".grok").exists(), cursor_ui["state_key"]), (0, False, False, "would_create", "Grok Build (formerly Cursor)", True, 1, False, 1, False, "cursor-ui"))
            (repo / ".cursor/AGENT.md").write_text("# Agent\n", encoding="utf-8") and (repo / ".cursor/RULES.md").write_text("# Other\n", encoding="utf-8")
            self.assertEqual((agent_sync_rules.run_sync_rules(tools="cursor", env=env, home=home, cwd=repo)[1], "<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->" in (repo / ".cursor/AGENT.md").read_text(encoding="utf-8"), (repo / ".cursor/RULES.md").read_text(encoding="utf-8"), (home / ".grok").exists(), agent_sync_rules.run_sync_rules(tools="cursor", check=True, env=env, home=home, cwd=repo)[1]), (0, True, "# Other\n", False, 0))
            self.assertEqual(((home / ".cursor/AGENT.md").exists(), any(r.get("scope") == "project_legacy" for r in agent_sync_rules.run_sync_rules(tools="cursor", env=env, home=home, cwd=home)[0]["results"]), agent_sync_rules.run_sync_rules(tools="antigravity,grok-build", env=env, home=home, cwd=home)[1], (home / ".gemini/config/rules/code-mower-builder.md").is_file(), (home / ".grok/RULES.md").is_file()), (False, False, 0, True, True))
    def test_headless_audit_runner_guard_atomic_refusal_and_force_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for trigger in ("dir", "env", "launch_agent", "systemd_link"):
                [(home := Path(tmp) / f"host-{trigger}").joinpath(d).mkdir(parents=True) for d in (".gemini", ".claude", ".codex")]
                env = {"HOME": str(home), **({"CODE_MOWER_LOCAL_AUDIT_LANE": "claude"} if trigger == "env" else {})}
                (home / "code-mower-audit-runners").mkdir() if trigger == "dir" else ((home / "Library/LaunchAgents").mkdir(parents=True) or (home / "Library/LaunchAgents/actions.runner.private-org-repo.mac-studio.plist").write_text("<plist><string>/tmp/code-mower-audit-runners/r1</string></plist>", encoding="utf-8")) if trigger == "launch_agent" else (((home / ".config/systemd/user").mkdir(parents=True) or (unit := Path(tmp) / "runner-unit.service").write_text("[Service]\nExecStart=/opt/code-mower-audit-runners/run.sh\n", encoding="utf-8") and (home / ".config/systemd/user/actions.runner.private-org-repo.service").symlink_to(unit)) if trigger == "systemd_link" else None)
                p_ref, rc_ref = agent_sync_rules.run_sync_rules(tools="antigravity,grok-bot,claude", env=env, home=home, cwd=home)
                ref_ok = (rc_ref, (home / ".gemini/config/rules/code-mower-builder.md").exists(), (home / ".claude/CLAUDE.md").exists(), {r["tool"]: r["status"] for r in p_ref["results"]})
                (p_def, rc_def), (p_force, rc_force) = agent_sync_rules.run_sync_rules(env=env, home=home, cwd=home), agent_sync_rules.run_sync_rules(tools="claude,codex", force=True, env=env, home=home, cwd=home)
                self.assertEqual((ref_ok, (rc_def, p_def["audit_runner_detected"], "private-org-repo" in json.dumps(p_def), {r["tool"]: r["status"] for r in p_def["results"] if r["kind"] == "local"}), rc_force, p_force["force"], (home / ".claude/CLAUDE.md").is_file(), (home / ".codex/AGENTS.md").is_file()), ((2, False, False, {"antigravity": "skipped", "grok-bot": "skipped", "claude": "blocked_audit_runner"}), (0, True, False, {"antigravity": "created", "claude": "blocked_audit_runner", "codex": "blocked_audit_runner", "grok-build": "skipped"}), 0, True, True, True))
    def test_symlink_concurrent_edit_hosted_merge_lazy_state_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, outside, env = (root := Path(tmp)) / "home", root / "outside.md", {"HOME": str(root / "home"), "CODE_MOWER_CONFIG_DIR": str(root / "cfg")}
            [d.mkdir(parents=True) for d in (home / ".claude", home / ".gemini", root / "cfg")]
            outside.write_text("victim\n", encoding="utf-8") and (home / ".claude/CLAUDE.md").symlink_to(outside)
            (rc_sym, out_sym, _), (rc_unk, out_unk, _) = _run_cli(["--tools", "claude", "--json"], env=env), _run_cli(["--tools", "unknown-tool", "--json"], env=env)
            self.assertEqual((rc_sym, json.loads(out_sym)["error_code"], outside.read_text(encoding="utf-8"), rc_unk, json.loads(out_unk)["error_code"]), (2, "UNSAFE_PATH", "victim\n", 2, "UNKNOWN_TOOL"))
            (root / "cfg/agent-rules-state.json").write_text("{bad json", encoding="utf-8") and self.assertEqual((_run_cli(["--tools", "antigravity", "--json"], env=env)[0], (st_res := _run_cli(["--tools", "muse", "--json"], env=env))[0], json.loads(st_res[1])["error_code"]), (0, 2, "INVALID_STATE"))
            with agent_sync_rules._pinned_dir(home / ".claude", create=False, dir_mode=0o755, label="test") as dfd:
                self.assertTrue(dfd is None if agent_sync_rules.sys.platform == "win32" else isinstance(dfd, int))
            (home / ".claude/CLAUDE.md").unlink() or (home / ".claude/CLAUDE.md").write_text("v1\n", encoding="utf-8")
            with mock.patch.object(agent_sync_rules, "_atomic_write_text", side_effect=lambda t, c, _orig=agent_sync_rules._atomic_write_text, **kw: (t.write_text("race\n", encoding="utf-8"), _orig(t, c, **kw))[1]), self.assertRaises(agent_sync_rules.AgentSyncError) as ce:
                agent_sync_rules.run_sync_rules(tools="claude", env=env, home=home, cwd=home)
            (st_file := root / "cfg/agent-rules-state.json").unlink() or [agent_sync_rules._persist_hosted_updates(st_file, upd) for upd in ({"muse": "aaa"}, {"grok-bot": "bbb"})]
            self.assertEqual((ce.exception.code, (home / ".claude/CLAUDE.md").read_text(encoding="utf-8"), json.loads(st_file.read_text(encoding="utf-8"))["hosted_hashes"]), ("CONCURRENT_MODIFICATION", "race\n", {"grok-bot": "bbb", "muse": "aaa"}))
            with mock.patch.object(agent_sync_rules, "_persist_hosted_updates", side_effect=agent_sync_rules.AgentSyncError("FS_ERROR", "disk full")):
                st_file.unlink() or None
                rc_jerr, out_jerr, _ = _run_cli(["--tools", "grok-bot", "--json"], env=env)
            for err_cls in (BrokenPipeError, KeyboardInterrupt):
                with mock.patch("builtins.print", side_effect=err_cls("stop")), self.assertRaises(err_cls):
                    agent_setup.main(["sync-rules", "--tools", "grok-bot", "--json"], env=env)
                self.assertFalse(st_file.exists())
            (lk := root / "cfg/.agent-sync-rules.lock").chmod(0o444) or (rc_txt_res := _run_cli(["--tools", "grok-bot", "--dry-run"], env=env)) and lk.chmod(0o600)
            (rc_txt, txt, _), _ = rc_txt_res, ((root / "real-dir/sub").mkdir(parents=True) or (root / "link-anc").symlink_to(root / "real-dir"))
            with self.assertRaises(SystemExit) as help_exc, redirect_stdout(StringIO()):
                cli.main(["agent", "sync-rules", "--help"])
            (so := root / "so").joinpath("sub/claude").mkdir(parents=True) or ((so.chmod(0o111), (so / "sub/claude").chmod(0o311)) if agent_sync_rules.sys.platform != "win32" else None)
            try:
                with mock.patch.object(agent_sync_rules.os, "O_SEARCH", create=True), mock.patch.object(agent_sync_rules.os, "O_EXEC", create=True):
                    (delattr(agent_sync_rules.os, "O_SEARCH"), delattr(agent_sync_rules.os, "O_EXEC")) if agent_sync_rules.sys.platform == "darwin" else None
                    so_rc = _run_cli(["--tools", "claude,grok-bot", "--json"], env={"HOME": str(home), "CLAUDE_CONFIG_DIR": str(so / "sub/claude"), "CODE_MOWER_CONFIG_DIR": str(so / "sub/cfg")})[0]
            finally:
                (so.chmod(0o700), (so / "sub/claude").chmod(0o700)) if agent_sync_rules.sys.platform != "win32" else None
            with mock.patch.object(agent_sync_rules.os, "link", side_effect=PermissionError(1, "no hard links")):
                self.assertEqual((agent_sync_rules.run_sync_rules(tools="grok-build", env=env, home=home, cwd=home)[1], (home / ".grok/RULES.md").is_file()), (0, True))
            with mock.patch.object(agent_sync_rules.os.path, "isjunction", side_effect=lambda p: Path(p).name == "real-dir"):
                junc_err = json.loads(_run_cli(["--tools", "grok-bot", "--json"], env={"HOME": str(home), "CODE_MOWER_CONFIG_DIR": str(root / "real-dir/sub/cfg")})[1])["error_code"]
            self.assertEqual((rc_jerr, (jerr := json.loads(out_jerr))["schema"], jerr["ok"], jerr["error_code"], rc_txt, "Grok Bot" in txt, "Immutable 5-Line Bootstrap Pointer" in txt, "--- End 5-line bootstrap pointer ---" in txt, "--- Optional full reference rules (Grok Bot fallback) ---" in txt, "CODE_MOWER_BUILDER:grok-bot" in txt, "7. **Blocked fix rounds & Round-6 protected-path check-in:**" in txt, help_exc.exception.code, agent_sync_rules.resolve_state_path(env={"HOME": str(home), "XDG_CONFIG_HOME": "rel/xdg"}), json.loads(_run_cli(["--tools", "grok-bot", "--json"], env={"HOME": str(home), "CODE_MOWER_CONFIG_DIR": "rel/cfg"})[1])["error_code"], json.loads(_run_cli(["--tools", "grok-bot", "--json"], env={"HOME": str(home), "CODE_MOWER_CONFIG_DIR": str(root / "link-anc/sub/cfg")})[1])["error_code"], json.loads(_run_cli(["--tools", "antigravity", "--json"], env={"HOME": str(root / "link-anc/sub/home")})[1])["error_code"], junc_err, json.loads(_run_cli(["--tools", "grok-bot", "--json"], env={"HOME": str(home), "CODE_MOWER_CONFIG_DIR": f"{root}/real-dir/../cfg"})[1])["error_code"], _run_cli(["--tools", "antigravity", "--json"], env={"HOME": str(home), "CODEX_HOME": "rel/codex"})[0], so_rc, (so / "sub/claude/CLAUDE.md").is_file()), (2, agent_sync_rules.SYNC_RULES_SCHEMA, False, "FS_ERROR", 0, True, True, True, True, True, True, 0, home / ".config/code-mower/agent-rules-state.json", "CONFIG_ERROR", "UNSAFE_PATH", "UNSAFE_PATH", "UNSAFE_PATH", "UNSAFE_PATH", 0, 0, True))
    def test_harness_decision_card_hints_and_size_budget(self) -> None:
        expected_hints = (
            ("antigravity", "interactive `ask_question` choice card"),
            ("claude", "interactive `AskUserQuestion` choice card"),
            ("codex", "interactive `request_user_input` choice card when available"),
            ("grok-build", "compact numbered Markdown Decision Card"),
            ("devin", "compact numbered Markdown Decision Card"),
            ("muse", "compact numbered Markdown Decision Card"),
        )
        for tool_id, hint_needle in expected_hints:
            with self.subTest(tool_id=tool_id):
                rendered = agent_sync_rules.render_evergreen_rules(agent_sync_rules.TOOL_SPECS[tool_id])
                self.assertLessEqual(len(rendered.encode("utf-8")), agent_sync_rules.MAX_RULE_BYTES)
                self.assertIn(hint_needle, rendered)
                self.assertIn("Option 1 `(Recommended)` first", rendered)
                self.assertIn("Reply 'Go' for Option 1 (Recommended)", rendered)
                for other_widget in ("`ask_question`", "`AskUserQuestion`", "`request_user_input`"):
                    if other_widget not in hint_needle:
                        self.assertNotIn(other_widget, rendered)
        with tempfile.TemporaryDirectory() as tmp:
            rc_devin, out_devin, _ = _run_cli(["--tools", "devin", "--print-hosted", "--json"], env={"HOME": tmp, "CODE_MOWER_CONFIG_DIR": f"{tmp}/cfg"})
            self.assertEqual(rc_devin, 0)
            devin_item = json.loads(out_devin)["results"][0]
            self.assertEqual((devin_item["tool"], devin_item["kind"], len(devin_item["bootstrap_pointer"].strip().splitlines())), ("devin", "hosted", 5))
            self.assertIn("Option 1 `(Recommended)`", devin_item["bootstrap_pointer"])
            self.assertIn("compact numbered Markdown Decision Card", devin_item["bootstrap_pointer"])
            self.assertIn("compact numbered Markdown Decision Card", devin_item["snippet"])
