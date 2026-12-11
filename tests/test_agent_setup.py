from __future__ import annotations

import json
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from code_mower import agent_setup, builder_lineage, cli, preflight


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(base_dir: Path, *, commit_trailer: str = "") -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True)
    for cmd in (("init", "-b", "main"), ("config", "user.email", "dev@example.invalid"), ("config", "user.name", "Test Dev")):
        _git(repo, *cmd)
    for val, msg, branch in (("x = 1\n", "init", None), ("x = 2\n", "feat: bump x" + (f"\n\n{commit_trailer}" if commit_trailer else ""), "feat/demo")):
        if branch:
            _git(repo, "checkout", "-b", branch)
        (repo / "app.py").write_text(val, encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", msg)
    return repo


def _run_agent(argv: list[str], *, env: dict[str, str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        return agent_setup.main(argv, env=env), out.getvalue(), err.getvalue()


class AgentSetupTests(unittest.TestCase):
    def test_resolve_default_builder_priority_heuristics_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            env_base = {"CODE_MOWER_CONFIG_DIR": str(cfg_dir)}
            self.assertEqual(agent_setup.resolve_default_builder(env={}), (None, "none"))
            self.assertEqual(agent_setup.resolve_default_builder(env={"CLAUDECODE": "", "CODEX_CI": "0", "CURSOR_AGENT": "false", "CLAUDE_CODE_OAUTH_TOKEN": "tok", "CLAUDE_CODE_USE_BEDROCK": "1", "DEVIN_API_KEY": "key"}), (None, "none"))
            for key, expected in (
                ("CLAUDECODE", "claude"), ("CLAUDE_CODE_ENTRYPOINT", "claude"), ("CODEX_SANDBOX", "codex"),
                ("CODEX_CI", "codex"), ("CODEX_THREAD_ID", "codex"), ("CURSOR_AGENT", "cursor"), ("CURSOR_TRACE_ID", "cursor"),
                ("DEVIN_SESSION_ID", "devin"), ("ANTIGRAVITY_SESSION_ID", "antigravity"), ("AGY_SESSION_ID", "antigravity"),
            ):
                self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, key: "1"}), (expected, "heuristic"))
            agent_setup.write_agent_config("claude-code", env=env_base)
            # Multi-vendor exact sentinels fail closed even if agent.json exists.
            with self.assertRaises(agent_setup.AgentSetupError) as amb:
                agent_setup.resolve_default_builder(env={**env_base, "CLAUDECODE": "1", "CODEX_SANDBOX": "seatbelt"})
            self.assertEqual(amb.exception.code, "AMBIGUOUS_BUILDER")
            self.assertNotIn("seatbelt", amb.exception.message)
            # Priority: CODE_MOWER_BUILDER env > live exact session sentinel > saved agent.json.
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "DEVIN_API_KEY": "key"}), ("claude", "config"))
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "CODEX_SANDBOX": "1"}), ("codex", "heuristic"))
            self.assertEqual(agent_setup.resolve_default_builder(env={**env_base, "CODE_MOWER_BUILDER": "agy", "CODEX_SANDBOX": "1"}), ("antigravity", "env"))
            (cfg_dir / "agent.json").write_text("{bad json", encoding="utf-8")
            with self.assertRaises(agent_setup.AgentSetupError) as bad:
                agent_setup.resolve_default_builder(env=env_base)
            self.assertEqual(bad.exception.code, "INVALID_CONFIG")

    def test_preflight_precedence_with_config_and_heuristics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_cfg = {"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg")}
            agent_setup.write_agent_config("codex", env=env_cfg)
            repo_plain, repo_trailer = _init_repo(tmp_path / "plain"), _init_repo(tmp_path / "trailer", commit_trailer="CODE_MOWER_BUILDER:claude")

            def _run(repo: Path, env: dict[str, str]) -> tuple[int, dict, list[str]]:
                seen, out, err = [], StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = preflight.main(["--repo-root", str(repo), "--base", "main", "--lane", "auto", "--json"], runner=lambda req: seen.append(req.lane) or {"verdict": "pass", "findings": []}, env=env)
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

    def test_setup_atomic_write_status_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_dir, repo = tmp_path / "cfg", _init_repo(tmp_path / "r")
            env = {"CODE_MOWER_CONFIG_DIR": str(cfg_dir)}
            rc_miss, out_miss, _ = _run_agent(["setup", "--json"], env=env)
            self.assertEqual((rc_miss, json.loads(out_miss)["error_code"]), (2, "MISSING_BUILDER"))
            rc_ok, out_ok, _ = _run_agent(["setup", "--json"], env={**env, "AGY_SESSION_ID": "1"})
            payload = json.loads(out_ok)
            cfg_file = Path(payload["config_path"])
            self.assertEqual((rc_ok, payload["builder"], payload["detected_source"]), (0, "antigravity", "heuristic"))
            self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8")), {"schema": agent_setup.AGENT_CONFIG_SCHEMA, "builder": "antigravity"})
            self.assertEqual((stat.S_IMODE(cfg_file.stat().st_mode), [p.name for p in cfg_dir.iterdir()]), (0o600, ["agent.json"]))
            rc_st, out_st, _ = _run_agent(["status", "--repo-root", str(repo), "--json"], env=env)
            st = json.loads(out_st)
            self.assertEqual((rc_st, st["builder"], st["source"], st["hook_status"]), (0, "antigravity", "config", "not_installed"))
            rc_txt, txt_out, _ = _run_agent(["status", "--repo-root", str(repo)], env=env)
            self.assertEqual((rc_txt, "Builder: antigravity (source: config)" in txt_out), (0, True))
            with self.assertRaises(SystemExit) as help_exc, redirect_stdout(StringIO()):
                cli.main(["agent", "--help"])
            self.assertEqual(help_exc.exception.code, 0)

    def test_hook_install_idempotency_foreign_refusal_and_commit_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env, repo = {"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg")}, _init_repo(tmp_path / "hook-repo")
            (repo / ".githooks").mkdir()
            _git(repo, "config", "core.hooksPath", ".githooks")

            rc, out, _ = _run_agent(["setup", "--builder", "openai-codex", "--install-hook", "--repo-root", str(repo), "--json"], env=env)
            hook_path = Path(json.loads(out)["hook_path"])
            self.assertEqual((rc, hook_path, bool(hook_path.stat().st_mode & stat.S_IXUSR)), (0, (repo / ".githooks" / "commit-msg").resolve(), True))
            rc2, _, _ = _run_agent(["setup", "--builder", "claude", "--install-hook", "--repo-root", str(repo), "--json"], env=env)
            rc_st, out_st, _ = _run_agent(["status", "--repo-root", str(repo), "--json"], env=env)
            self.assertEqual((rc2, rc_st, json.loads(out_st)["hook_status"], json.loads(out_st)["hook_builder"]), (0, 0, "installed", "claude"))

            def _commit_msg(content: str, message: str) -> str:
                (repo / "app.py").write_text(content, encoding="utf-8")
                _git(repo, "add", "app.py")
                _git(repo, "commit", "-m", message)
                return _git(repo, "log", "-1", "--format=%B")

            # Normal commit, same-vendor amend (idempotent), and cross-vendor amend (retains BOTH!).
            self.assertEqual(builder_lineage.extract_commit_builder_trailers(_commit_msg("x = 3\n", "feat: via hook")), ("claude",))
            _git(repo, "commit", "--amend", "--no-edit")
            self.assertEqual(builder_lineage.extract_commit_builder_trailers(_git(repo, "log", "-1", "--format=%B")), ("claude",))
            _run_agent(["setup", "--builder", "codex", "--install-hook", "--repo-root", str(repo), "--json"], env=env)
            _git(repo, "commit", "--amend", "--no-edit")
            both = _git(repo, "log", "-1", "--format=%B")
            self.assertEqual(("CODE_MOWER_BUILDER:claude\nCODE_MOWER_BUILDER:codex" in both, builder_lineage.extract_commit_builder_trailers(both)), (True, ("claude", "codex")))
            _run_agent(["setup", "--builder", "claude", "--install-hook", "--repo-root", str(repo), "--json"], env=env)

            # Empty interactive commit and unchanged `commit.template` both abort cleanly.
            head_before = _git(repo, "rev-parse", "HEAD")
            (repo / "app.py").write_text("x = 3.5\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            tmpl_file = tmp_path / "commit-template.txt"
            tmpl_file.write_text("feat: <placeholder>\n# template note\n", encoding="utf-8")
            for use_tmpl in (False, True):
                if use_tmpl:
                    _git(repo, "config", "commit.template", str(tmpl_file))
                proc = subprocess.run(["git", "commit"], cwd=repo, env={**subprocess.os.environ, "GIT_EDITOR": "true"}, capture_output=True, text=True, check=False)
                if use_tmpl:
                    _git(repo, "config", "--unset", "commit.template")
                self.assertEqual((proc.returncode != 0, _git(repo, "rev-parse", "HEAD")), (True, head_before))

            # `#`-prefixed subject, existing trailer block, prose mention, and `fixup!` skip.
            for idx, (msg, snippet, expected) in enumerate((
                ("#123: fix bug", "#123: fix bug\n\nCODE_MOWER_BUILDER:claude", ("claude",)),
                ("feat: signed\n\nSigned-off-by: Dev <dev@example.invalid>", "Signed-off-by: Dev <dev@example.invalid>\nCODE_MOWER_BUILDER:claude", ("claude",)),
                ("feat: prose\n\nCODE_MOWER_BUILDER:foo\n\nMore prose.", "More prose.\n\nCODE_MOWER_BUILDER:claude", ("claude",)),
                ("fixup! feat: via hook", "fixup! feat: via hook", ()),
            ), start=4):
                got = _commit_msg(f"x = {idx}\n", msg)
                self.assertEqual((snippet in got, builder_lineage.extract_commit_builder_trailers(got)), (True, expected))

            # `--amend --no-edit` on commit ending with literal `#note` appends trailer AFTER `#note`.
            (repo / "app.py").write_text("x = 8\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "--no-verify", "-m", "feat: with hash\n\n#note")
            _git(repo, "commit", "--amend", "--no-edit")
            note_msg = _git(repo, "log", "-1", "--format=%B")
            self.assertEqual((note_msg.rstrip().endswith("#note\n\nCODE_MOWER_BUILDER:claude"), builder_lineage.extract_commit_builder_trailers(note_msg)), (True, ("claude",)))

            # Direct hook invocation preserves `#` and custom `;` editor comments and skips merge commits.
            for cc, raw, want in (
                (None, "feat: comments\n\n# Please enter the commit message\n# On branch feat/demo\n", "feat: comments\n\nCODE_MOWER_BUILDER:claude\n# Please enter the commit message\n# On branch feat/demo\n"),
                (";", "#123: keep hash\n\n; Please enter the commit message\n; On branch feat/demo\n", "#123: keep hash\n\nCODE_MOWER_BUILDER:claude\n; Please enter the commit message\n; On branch feat/demo\n"),
            ):
                if cc:
                    _git(repo, "config", "core.commentChar", cc)
                mf = tmp_path / f"COMMIT_{cc or 'hash'}"
                mf.write_text(raw, encoding="utf-8")
                subprocess.run([str(hook_path), str(mf)], cwd=repo, check=True)
                if cc:
                    _git(repo, "config", "--unset", "core.commentChar")
                self.assertEqual(mf.read_text(encoding="utf-8"), want)

            (repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n", encoding="utf-8")
            merge_file = tmp_path / "MSG_MERGE"
            merge_file.write_text("Merge branch 'main'\n", encoding="utf-8")
            subprocess.run([str(hook_path), str(merge_file)], cwd=repo, check=True)
            (repo / ".git" / "MERGE_HEAD").unlink()
            self.assertEqual(merge_file.read_text(encoding="utf-8"), "Merge branch 'main'\n")

            # Foreign hook is refused; non-directory config/hook parents return structured errors.
            foreign_repo = _init_repo(tmp_path / "foreign")
            foreign_hook = foreign_repo / ".git" / "hooks" / "commit-msg"
            foreign_hook.parent.mkdir(parents=True, exist_ok=True)
            foreign_hook.write_text("#!/bin/sh\necho custom hook\n", encoding="utf-8")
            rc_for, out_for, _ = _run_agent(["setup", "--builder", "codex", "--install-hook", "--repo-root", str(foreign_repo), "--json"], env={"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg-foreign")})
            self.assertEqual((rc_for, json.loads(out_for)["error_code"], foreign_hook.read_text(encoding="utf-8"), (tmp_path / "cfg-foreign" / "agent.json").exists()), (2, "HOOK_CONFLICT", "#!/bin/sh\necho custom hook\n", False))

            blocker_file = tmp_path / "not-a-dir"
            blocker_file.write_text("file\n", encoding="utf-8")
            rc_cfg_err, out_cfg_err, _ = _run_agent(["setup", "--builder", "codex", "--json"], env={"CODE_MOWER_CONFIG_DIR": str(blocker_file)})
            _git(foreign_repo, "config", "core.hooksPath", str(blocker_file))
            rc_hk_err, out_hk_err, _ = _run_agent(["setup", "--builder", "codex", "--install-hook", "--repo-root", str(foreign_repo), "--json"], env={"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg-hk")})
            self.assertEqual((rc_cfg_err, json.loads(out_cfg_err)["error_code"], rc_hk_err, json.loads(out_hk_err)["error_code"]), (2, "CONFIG_ERROR", 2, "HOOK_ERROR"))


if __name__ == "__main__":
    unittest.main()
