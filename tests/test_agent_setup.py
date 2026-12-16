from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from code_mower import agent_setup, cli, preflight


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(base_dir: Path, *, commit_trailer: str = "") -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True)
    for cmd in (("init", "-b", "main"), ("config", "user.email", "dev@example.invalid"), ("config", "user.name", "Test Dev")):
        _git(repo, *cmd)
    for val, msg, br in (("x = 1\n", "init", None), ("x = 2\n", "feat: bump x" + (f"\n\n{commit_trailer}" if commit_trailer else ""), "feat/demo")):
        if br:
            _git(repo, "checkout", "-b", br)
        (repo / "app.py").write_text(val, encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", msg)
    return repo


def _run_agent(argv: list[str], *, env: dict[str, str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        return agent_setup.main(argv, env=env), out.getvalue(), err.getvalue()


class AgentSetupTests(unittest.TestCase):
    def test_install_hooks_shared_worktree_and_overwrite_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull):
            repo = _init_repo(Path(tmp))
            linked = Path(tmp) / "linked"
            _git(repo, "worktree", "add", "--detach", str(linked))
            hook = repo / ".git/hooks/pre-push"
            hook.parent.mkdir(exist_ok=True)
            original = f"echo {agent_setup.MANAGED_PRE_PUSH_MARKER}\n"
            hook.write_text(original)
            args = ["install-hooks", "--repo-root", str(repo), "--json"]
            rc, out, _ = _run_agent(args, env={})
            self.assertEqual((rc, json.loads(out)["error_code"], hook.read_text()), (2, "HOOK_EXISTS", original))
            rc, out, _ = _run_agent([*args, "--force"], env={})
            payload = json.loads(out)
            self.assertEqual((rc, payload["schema"]), (0, agent_setup.AGENT_INSTALL_HOOKS_SCHEMA))
            self.assertEqual(Path(payload["hook_path"]), hook.resolve())
            script = hook.read_text()
            self.assertEqual(script.splitlines()[:2], ["#!/bin/sh", agent_setup.MANAGED_PRE_PUSH_MARKER])
            for root in (linked, repo):
                rc, out, _ = _run_agent(["install-hooks", "--repo-root", str(root)], env={})
                self.assertEqual((rc, hook.read_text(), stat.S_IMODE(hook.stat().st_mode)), (0, script, 0o755))
                self.assertIn(str(hook.resolve()), out)
            hook.unlink()
            hook.symlink_to(repo / "app.py")
            rc, out, _ = _run_agent([*args, "--force"], env={})
            self.assertEqual((rc, json.loads(out)["error_code"]), (2, "HOOK_REFUSED"))

    def test_pre_push_checks_each_budget_and_requires_builder_even_with_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull):
            repo = _init_repo(Path(tmp))
            missing = _git(repo, "rev-parse", "HEAD")
            trailer = "CODE_MOWER_BUILDER:codex"
            _git(repo, "commit", "--amend", "--cleanup=verbatim", "-m", f"Bump x\r\n\r\n{trailer}\r\n")
            valid = _git(repo, "rev-parse", "HEAD")
            zero = "0" * 40

            def push(sha, ref="refs/heads/topic", override="0"):
                return subprocess.run([hook], cwd=repo, input=f"{ref} {sha} {ref} {zero}\n", text=True,
                                      capture_output=True, env={**os.environ, "CODE_MOWER_ALLOW_OVERSIZED": override})

            hook = agent_setup.run_agent_install_hooks(repo_root=repo, base_ref="main")["hook_path"]
            self.assertEqual(push(valid).returncode, 0)
            for override in ("0", "1"):
                result = push(missing, override=override)
                self.assertEqual(result.returncode, 1)
                self.assertIn("CODE_MOWER_BUILDER:", result.stderr)
            self.assertEqual(push(zero).returncode, 0)
            self.assertEqual(push(missing, "refs/tags/v1").returncode, 0)
            (repo / "binary").write_bytes(b"\0")
            _git(repo, "add", "binary")
            _git(repo, "commit", "-m", "Add binary", "-m", trailer)
            for sha, limits in ((_git(repo, "rev-parse", "HEAD"), {"max_files": 1}), (valid, {"max_loc": 1})):
                agent_setup.run_agent_install_hooks(repo_root=repo, base_ref="main", **limits)
                blocked = push(sha)
                self.assertEqual(blocked.returncode, 1)
                self.assertIn("CODE_MOWER_ALLOW_OVERSIZED=1", blocked.stderr)
                self.assertEqual(push(sha, override="1").returncode, 0)

    def test_resolve_default_builder_priority_sentinels_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            env_base = {"CODE_MOWER_CONFIG_DIR": str(cfg_dir)}
            self.assertEqual(agent_setup.resolve_default_builder(env={}), (None, "none"))
            self.assertEqual(
                agent_setup.resolve_default_builder(
                    env={
                        "CLAUDECODE": "",
                        "CODEX_CI": "0",
                        "CURSOR_AGENT": "false",
                        "ANTIGRAVITY_AGENT": "false",
                        "ANTIGRAVITY_CONVERSATION_ID": "off",
                        "ANTIGRAVITY_SESSION_ID": "no",
                        "AGY_SESSION_ID": "",
                        "CLAUDE_CODE_OAUTH_TOKEN": "tok",
                        "CLAUDE_CODE_USE_BEDROCK": "1",
                        "DEVIN_API_KEY": "key",
                    }
                ),
                (None, "none"),
            )
            for key, expected in (
                ("CLAUDECODE", "claude"), ("CLAUDE_CODE_ENTRYPOINT", "claude"), ("CODEX_SANDBOX", "codex"),
                ("CODEX_CI", "codex"), ("CODEX_THREAD_ID", "codex"), ("CURSOR_AGENT", "cursor"), ("CURSOR_TRACE_ID", "cursor"),
                ("DEVIN_SESSION_ID", "devin"), ("ANTIGRAVITY_AGENT", "antigravity"),
                ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"), ("ANTIGRAVITY_SESSION_ID", "antigravity"),
                ("AGY_SESSION_ID", "antigravity"),
            ):
                self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, key: "1"}), (expected, "heuristic"))
            self.assertEqual(
                agent_setup.resolve_default_builder(
                    env={**env_base, "ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "conv-123"}
                ),
                ("antigravity", "heuristic"),
            )
            agent_setup.write_agent_config("claude-code", env=env_base)
            with self.assertRaises(agent_setup.AgentSetupError) as amb:
                agent_setup.resolve_default_builder(env={**env_base, "CLAUDECODE": "1", "CODEX_SANDBOX": "seatbelt"})
            self.assertEqual((amb.exception.code, "seatbelt" not in amb.exception.message), ("AMBIGUOUS_BUILDER", True))
            with self.assertRaises(agent_setup.AgentSetupError) as amb_agy:
                agent_setup.resolve_default_builder(env={**env_base, "ANTIGRAVITY_AGENT": "1", "CLAUDECODE": "1"})
            self.assertEqual(amb_agy.exception.code, "AMBIGUOUS_BUILDER")
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "DEVIN_API_KEY": "key"}), ("claude", "config"))
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "ANTIGRAVITY_AGENT": "1"}), ("antigravity", "heuristic"))
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "ANTIGRAVITY_CONVERSATION_ID": "conv-123"}), ("antigravity", "heuristic"))
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "CODEX_SANDBOX": "1"}), ("codex", "heuristic"))
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "CODE_MOWER_BUILDER": "agy", "CODEX_SANDBOX": "1"}), ("antigravity", "env"))
            for bad_text in ("{bad json", "[" * 2000 + "]" * 2000):
                (cfg_dir / "agent.json").write_text(bad_text, encoding="utf-8")
                with self.assertRaises(agent_setup.AgentSetupError) as bad:
                    agent_setup.resolve_default_builder(env=env_base)
                self.assertEqual(bad.exception.code, "INVALID_CONFIG")
            # Symlinked agent.json fails closed without leaking local host paths in error messages.
            target_file = Path(tmp) / "real.json"
            target_file.write_text('{"schema": "code_mower.agent_config.v1", "builder": "codex"}\n', encoding="utf-8")
            (cfg_dir / "agent.json").unlink()
            (cfg_dir / "agent.json").symlink_to(target_file)
            with self.assertRaises(agent_setup.AgentSetupError) as sym:
                agent_setup.resolve_default_builder(env=env_base)
            self.assertEqual((sym.exception.code, str(cfg_dir) not in sym.exception.message), ("INVALID_CONFIG", True))

    def test_preflight_precedence_with_sentinels_and_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_cfg = {"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg")}
            agent_setup.write_agent_config("codex", env=env_cfg)
            repo_plain, repo_trailer = _init_repo(tmp_path / "plain"), _init_repo(tmp_path / "trailer", commit_trailer="CODE_MOWER_BUILDER:claude")

            def _run(repo: Path, env: dict[str, str]) -> tuple[int, dict, list[str]]:
                seen, out, err = [], StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = preflight.main(
                        ["--repo-root", str(repo), "--base", "main", "--lane", "auto", "--json"],
                        runner=lambda req: seen.append(req.lane) or {"verdict": "pass", "findings": []},
                        env=env,
                    )
                return rc, json.loads(out.getvalue()), seen

            for repo, env, expected in (
                (repo_trailer, {**env_cfg, "ANTIGRAVITY_SESSION_ID": "1"}, (0, "claude", "trailer", ["codex"])),
                (repo_plain, {**env_cfg, "CLAUDECODE": "1"}, (0, "claude", "heuristic", ["codex"])),
                (repo_plain, {**env_cfg, "ANTIGRAVITY_AGENT": "1"}, (0, "antigravity", "heuristic", ["codex", "claude"])),
                (repo_plain, {**env_cfg, "DEVIN_API_KEY": "tok"}, (0, "codex", "config", ["claude"])),
                (repo_plain, {"CLAUDECODE": "1"}, (0, "claude", "heuristic", ["codex"])),
            ):
                rc, d, seen = _run(repo, env)
                self.assertEqual((rc, d["builder"], d["builder_source"], seen), expected)
            rc, d, seen = _run(repo_plain, {**env_cfg, "CLAUDECODE": "1", "CODEX_CI": "1"})
            self.assertEqual((rc, d["error_code"], seen), (2, "AMBIGUOUS_BUILDER", []))

    def test_setup_atomic_write_status_errors_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_dir = tmp_path / "cfg"
            env = {"CODE_MOWER_CONFIG_DIR": str(cfg_dir)}
            rc_miss, out_miss, _ = _run_agent(["setup", "--json"], env=env)
            self.assertEqual((rc_miss, json.loads(out_miss)["error_code"]), (2, "MISSING_BUILDER"))

            rc_ok, out_ok, _ = _run_agent(["setup", "--json"], env={**env, "AGY_SESSION_ID": "1"})
            payload = json.loads(out_ok)
            cfg_file = Path(payload["config_path"])
            self.assertEqual((rc_ok, payload["builder"], payload["detected_source"], payload["commit_trailer"], payload["agent_rules_path"]), (0, "antigravity", "heuristic", "CODE_MOWER_BUILDER:antigravity", ".code-mower/AGENT_RULES.md"))
            self.assertEqual((json.loads(cfg_file.read_text(encoding="utf-8")), stat.S_IMODE(cfg_file.stat().st_mode), [p.name for p in cfg_dir.iterdir()]), ({"schema": agent_setup.AGENT_CONFIG_SCHEMA, "builder": "antigravity"}, 0o600, ["agent.json"]))

            rc_setup_txt, setup_txt, _ = _run_agent(["setup", "--builder", "openai-codex"], env=env)
            self.assertEqual((rc_setup_txt, "CODE_MOWER_BUILDER:codex" in setup_txt, ".code-mower/AGENT_RULES.md" in setup_txt), (0, True, True))

            rc_st, out_st, _ = _run_agent(["status", "--json"], env=env)
            st = json.loads(out_st)
            self.assertEqual((rc_st, st["builder"], st["source"], st["config_exists"], st["commit_trailer"]), (0, "codex", "config", True, "CODE_MOWER_BUILDER:codex"))
            rc_txt, txt_out, _ = _run_agent(["status"], env=env)
            self.assertEqual(
                (
                    rc_txt,
                    "Builder: codex (source: config)" in txt_out,
                    f"Fallback config: {cfg_dir / 'agent.json'} (present)" in txt_out,
                    "Commit trailer: CODE_MOWER_BUILDER:codex" in txt_out,
                ),
                (0, True, True, True),
            )

            # Live session env with unset fallback config renders clear non-baiting human output while keeping JSON backward-compatible.
            unset_cfg_dir = tmp_path / "unset-cfg"
            live_env = {"CODE_MOWER_CONFIG_DIR": str(unset_cfg_dir), "ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "conv-42"}
            rc_live_json, live_json_out, _ = _run_agent(["status", "--json"], env=live_env)
            live_payload = json.loads(live_json_out)
            self.assertEqual(
                (
                    rc_live_json,
                    set(live_payload.keys()),
                    live_payload["schema"],
                    live_payload["builder"],
                    live_payload["source"],
                    live_payload["config_exists"],
                    live_payload["commit_trailer"],
                ),
                (
                    0,
                    {"schema", "builder", "source", "config_path", "config_exists", "commit_trailer"},
                    agent_setup.AGENT_STATUS_SCHEMA,
                    "antigravity",
                    "heuristic",
                    False,
                    "CODE_MOWER_BUILDER:antigravity",
                ),
            )
            rc_live_txt, live_txt_out, _ = _run_agent(["status"], env=live_env)
            self.assertEqual(
                (
                    rc_live_txt,
                    "Builder: antigravity (source: live session env)" in live_txt_out,
                    "(source: heuristic)" in live_txt_out,
                    f"Fallback config: {unset_cfg_dir / 'agent.json'} (not set - optional when live session is detected)" in live_txt_out,
                    "(missing)" in live_txt_out,
                    "Commit trailer: CODE_MOWER_BUILDER:antigravity" in live_txt_out,
                    live_txt_out.isascii(),
                ),
                (0, True, False, True, False, True, True),
            )
            rc_none_txt, none_txt_out, _ = _run_agent(["status"], env={"CODE_MOWER_CONFIG_DIR": str(unset_cfg_dir)})
            rc_env_txt, env_txt_out, _ = _run_agent(
                ["status"], env={"CODE_MOWER_CONFIG_DIR": str(unset_cfg_dir), "CODE_MOWER_BUILDER": "codex"}
            )
            self.assertEqual(
                (
                    rc_none_txt,
                    "Builder: none (source: none)" in none_txt_out,
                    f"Fallback config: {unset_cfg_dir / 'agent.json'} (not set - optional when live session is detected)" in none_txt_out,
                    rc_env_txt,
                    "Builder: codex (source: env)" in env_txt_out,
                ),
                (0, True, True, 0, True),
            )
            rc_live_setup, live_setup_txt, _ = _run_agent(["setup"], env=live_env)
            self.assertEqual(
                (rc_live_setup, "Configured default builder: antigravity (source: live session env)" in live_setup_txt),
                (0, True),
            )

            # `agent setup --help` clarifies single-agent fallback vs multi-agent workstation usage.
            help_buf = StringIO()
            with mock.patch.dict(os.environ, {"COLUMNS": "120"}), self.assertRaises(SystemExit) as setup_help_exc, redirect_stdout(help_buf):
                agent_setup.main(["setup", "--help"], env=env)
            setup_help = " ".join(help_buf.getvalue().split())
            self.assertEqual(
                (
                    setup_help_exc.exception.code,
                    "single-agent fallback" in setup_help,
                    "multi-agent workstations" in setup_help,
                    "directly to preflight/other commands" in setup_help,
                ),
                (0, True, True, True),
            )

            # `grok-build` and legacy `grok-bot` both unify under vendor family `"xai"` while preserving distinct provider IDs.
            grok_env = {"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg-grok")}
            grok_repo = _init_repo(tmp_path / "grok-repo")
            grok_setup = agent_setup.run_agent_setup(builder="grok-build", env=grok_env)
            grok_status = agent_setup.run_agent_status(env=grok_env)
            grok_saved = json.loads(Path(grok_setup["config_path"]).read_text(encoding="utf-8"))["builder"]
            grok_cfg_id = preflight.resolve_builder_identities(repo_root=grok_repo, env=grok_env)
            grok_flag_id = preflight.resolve_builder_identities(repo_root=grok_repo, builder="grok-build", env={})
            legacy_id = preflight.resolve_builder_identities(repo_root=grok_repo, builder="grok-bot", env={})
            self.assertEqual((grok_setup["builder"], grok_status["builder"], grok_saved), ("grok-build", "grok-build", "grok-build"))
            self.assertEqual((grok_cfg_id[:2], grok_cfg_id[2]), (grok_flag_id[:2], "config"))
            self.assertEqual((grok_cfg_id[:2], legacy_id[:2]), ((("grok-build",), ("xai",)), (("cursor",), ("xai",))))

            # Non-directory config parent, unresolvable ~user expanduser(), and os.lstat PermissionError return structured CONFIG_ERROR JSON.
            blocker = tmp_path / "not-a-dir"
            blocker.write_text("file\n", encoding="utf-8")
            rc_err, out_err, _ = _run_agent(["setup", "--builder", "codex", "--json"], env={"CODE_MOWER_CONFIG_DIR": str(blocker)})
            self.assertEqual((rc_err, json.loads(out_err)["error_code"]), (2, "CONFIG_ERROR"))

            with mock.patch.object(Path, "expanduser", side_effect=RuntimeError("no home")):
                for argv in (["status", "--json"], ["setup", "--builder", "codex", "--json"]):
                    rc_exp, out_exp, _ = _run_agent(argv, env={"CODE_MOWER_CONFIG_DIR": "~no_such_user/cfg"})
                    self.assertEqual((rc_exp, json.loads(out_exp)["error_code"]), (2, "CONFIG_ERROR"))

            with mock.patch.object(os, "lstat", side_effect=PermissionError("denied")):
                for argv in (["status", "--json"], ["setup", "--builder", "codex", "--json"]):
                    rc_pe, out_pe, _ = _run_agent(argv, env=env)
                    self.assertEqual((rc_pe, json.loads(out_pe)["error_code"]), (2, "CONFIG_ERROR"))

            with self.assertRaises(SystemExit) as help_exc, redirect_stdout(StringIO()):
                cli.main(["agent", "--help"])
            self.assertEqual(help_exc.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
