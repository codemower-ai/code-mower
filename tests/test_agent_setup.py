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
    def test_resolve_default_builder_priority_sentinels_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            env_base = {"CODE_MOWER_CONFIG_DIR": str(cfg_dir)}
            self.assertEqual(agent_setup.resolve_default_builder(env={}), (None, "none"))
            self.assertEqual(
                agent_setup.resolve_default_builder(
                    env={"CLAUDECODE": "", "CODEX_CI": "0", "CURSOR_AGENT": "false", "CLAUDE_CODE_OAUTH_TOKEN": "tok", "CLAUDE_CODE_USE_BEDROCK": "1", "DEVIN_API_KEY": "key"}
                ),
                (None, "none"),
            )
            for key, expected in (
                ("CLAUDECODE", "claude"), ("CLAUDE_CODE_ENTRYPOINT", "claude"), ("CODEX_SANDBOX", "codex"),
                ("CODEX_CI", "codex"), ("CODEX_THREAD_ID", "codex"), ("CURSOR_AGENT", "cursor"), ("CURSOR_TRACE_ID", "cursor"),
                ("DEVIN_SESSION_ID", "devin"), ("ANTIGRAVITY_SESSION_ID", "antigravity"), ("AGY_SESSION_ID", "antigravity"),
            ):
                self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, key: "1"}), (expected, "heuristic"))
            agent_setup.write_agent_config("claude-code", env=env_base)
            with self.assertRaises(agent_setup.AgentSetupError) as amb:
                agent_setup.resolve_default_builder(env={**env_base, "CLAUDECODE": "1", "CODEX_SANDBOX": "seatbelt"})
            self.assertEqual((amb.exception.code, "seatbelt" not in amb.exception.message), ("AMBIGUOUS_BUILDER", True))
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "DEVIN_API_KEY": "key"}), ("claude", "config"))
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
            self.assertEqual((rc_txt, "Builder: codex (source: config)" in txt_out, "Commit trailer: CODE_MOWER_BUILDER:codex" in txt_out), (0, True, True))

            # `grok-build` preserves `("grok-bot", "xai")` across setup/agent.json/status/preflight while legacy `grok-bot` stays `cursor`.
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
            self.assertEqual((grok_cfg_id[:2], legacy_id[:2]), ((("grok-bot",), ("xai",)), (("cursor",), ("cursor",))))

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
