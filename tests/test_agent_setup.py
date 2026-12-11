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

from code_mower import agent_setup, builder_lineage, cli, preflight

SRC_ROOT = str(Path(agent_setup.__file__).resolve().parents[1])


def _hook_env(base_dir: Path, **extra: str) -> dict[str, str]:
    cleaned = {k: v for k, v in os.environ.items() if k != "CODE_MOWER_BUILDER" and k not in agent_setup._HEURISTIC_EXACT}
    return {**cleaned, "HOME": str(base_dir), "CODE_MOWER_CONFIG_DIR": str(base_dir / "cfg"), "PYTHONPATH": SRC_ROOT, **extra}


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout.strip()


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
            with self.assertRaises(agent_setup.AgentSetupError) as amb:
                agent_setup.resolve_default_builder(env={**env_base, "CLAUDECODE": "1", "CODEX_SANDBOX": "seatbelt"})
            self.assertEqual((amb.exception.code, "seatbelt" not in amb.exception.message), ("AMBIGUOUS_BUILDER", True))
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
            cfg_dir, repo, env = tmp_path / "cfg", _init_repo(tmp_path / "r"), {"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg")}
            rc_miss, out_miss, _ = _run_agent(["setup", "--json"], env=env)
            rc_ok, out_ok, _ = _run_agent(["setup", "--json"], env={**env, "AGY_SESSION_ID": "1"})
            payload = json.loads(out_ok)
            cfg_file = Path(payload["config_path"])
            self.assertEqual((rc_miss, json.loads(out_miss)["error_code"], rc_ok, payload["builder"], payload["detected_source"]), (2, "MISSING_BUILDER", 0, "antigravity", "heuristic"))
            self.assertEqual((json.loads(cfg_file.read_text(encoding="utf-8")), stat.S_IMODE(cfg_file.stat().st_mode), [p.name for p in cfg_dir.iterdir()]), ({"schema": agent_setup.AGENT_CONFIG_SCHEMA, "builder": "antigravity"}, 0o600, ["agent.json"]))
            rc_st, out_st, _ = _run_agent(["status", "--repo-root", str(repo), "--json"], env=env)
            rc_txt, txt_out, _ = _run_agent(["status", "--repo-root", str(repo)], env=env)
            st = json.loads(out_st)
            self.assertEqual((rc_st, st["builder"], st["source"], st["hook_status"], rc_txt, "Builder: antigravity (source: config)" in txt_out), (0, "antigravity", "config", "not_installed", 0, True))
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

            git_env = _hook_env(tmp_path)

            def _commit_msg(content: str, message: str, *, extra_env: dict[str, str] | None = None) -> str:
                (repo / "app.py").write_text(content, encoding="utf-8")
                _git(repo, "add", "app.py", env=git_env)
                _git(repo, "commit", "-m", message, env={**git_env, **(extra_env or {})})
                return _git(repo, "log", "-1", "--format=%B", env=git_env)

            # Normal commit, interactive & `--no-edit` same/cross-vendor amends, dynamic builder, and comma-separated CODE_MOWER_BUILDER.
            self.assertEqual(builder_lineage.extract_commit_builder_trailers(_commit_msg("x = 3\n", "feat: via hook")), ("claude",))
            for amend_args, extra, want in (
                (["commit", "--amend", "--no-edit"], {}, ("claude",)),
                (["commit", "--amend"], {"GIT_EDITOR": "true"}, ("claude",)),
                (["commit", "--amend"], {"GIT_EDITOR": "true", "CODEX_THREAD_ID": "t-1"}, ("claude", "codex")),
            ):
                _git(repo, *amend_args, env={**git_env, **extra})
                got_amend = _git(repo, "log", "-1", "--format=%B")
                self.assertEqual((builder_lineage.extract_commit_builder_trailers(got_amend), got_amend.count("CODE_MOWER_BUILDER:")), (want, len(want)))
            self.assertEqual(builder_lineage.extract_commit_builder_trailers(_commit_msg("x = 3.2\n", "feat: codex in claude hook repo", extra_env={"CODEX_THREAD_ID": "t-2"})), ("codex",))
            pair_msg = _commit_msg("x = 3.3\n", "feat: pair", extra_env={"CODE_MOWER_BUILDER": "claude,codex"})
            self.assertEqual((builder_lineage.extract_commit_builder_trailers(pair_msg), "CODE_MOWER_BUILDER:claude\nCODE_MOWER_BUILDER:codex" in pair_msg), (("claude", "codex"), True))
            # Empty commit, unchanged `commit.template`, `--cleanup=strip -m '# comment'`, and localized empty comments abort cleanly.
            head_before = _git(repo, "rev-parse", "HEAD")
            (repo / "app.py").write_text("x = 3.5\n", encoding="utf-8")
            _git(repo, "add", "app.py", env=git_env)
            tmpl_file = tmp_path / "commit-template.txt"
            tmpl_file.write_text("feat: <placeholder>\n# template note\n", encoding="utf-8")
            for args, use_tmpl in ((["git", "commit"], False), (["git", "commit"], True), (["git", "commit", "--cleanup=strip", "-m", "# comment"], False)):
                if use_tmpl:
                    _git(repo, "config", "commit.template", str(tmpl_file))
                proc = subprocess.run(args, cwd=repo, env={**git_env, "GIT_EDITOR": "true"}, capture_output=True, text=True, check=False)
                if use_tmpl:
                    _git(repo, "config", "--unset", "commit.template")
                self.assertEqual((proc.returncode != 0, _git(repo, "rev-parse", "HEAD")), (True, head_before))
            loc_empty = tmp_path / "LOC_EMPTY"
            loc_empty.write_text("\n# Bitte geben Sie die Commit-Nachricht ein.\n# Auf Branch feat/demo\n", encoding="utf-8")
            self.assertFalse(agent_setup.apply_commit_msg_hook(loc_empty, fallback_builder="claude", repo_root=repo, env=env))
            self.assertNotIn("CODE_MOWER_BUILDER", loc_empty.read_text(encoding="utf-8"))
            # `#`-prefixed subjects, multi-`#` `-m`/`-F` bodies, trailers, prose mentions, `fixup!` skip, and `--amend --no-edit` after `#note`.
            for idx, (msg, snippet, expected) in enumerate((
                ("#123: fix bug", "#123: fix bug\n\nCODE_MOWER_BUILDER:claude", ("claude",)),
                ("Fix\n\n# note 1\n# note 2", "# note 1\n# note 2\n\nCODE_MOWER_BUILDER:claude", ("claude",)),
                ("feat: signed\n\nSigned-off-by: Dev <dev@example.invalid>", "Signed-off-by: Dev <dev@example.invalid>\nCODE_MOWER_BUILDER:claude", ("claude",)),
                ("feat: prose\n\nCODE_MOWER_BUILDER:foo\n\nMore prose.", "More prose.\n\nCODE_MOWER_BUILDER:claude", ("claude",)),
                ("feat: scissors\n\n# ------------------------ >8 ------------------------\nProse after scissors.", "Prose after scissors.\n\nCODE_MOWER_BUILDER:claude", ("claude",)),
                ("fixup! feat: via hook", "fixup! feat: via hook", ()),
            ), start=4):
                got = _commit_msg(f"x = {idx}\n", msg)
                self.assertEqual((snippet in got, builder_lineage.extract_commit_builder_trailers(got)), (True, expected))
            (repo / "app.py").write_text("x = 12\n", encoding="utf-8")
            _git(repo, "add", "app.py", env=git_env)
            _git(repo, "commit", "--no-verify", "-m", "feat: with hash\n\n#note", env=git_env)
            _git(repo, "commit", "--amend", "--no-edit", env=git_env)
            note_msg = _git(repo, "log", "-1", "--format=%B")
            self.assertEqual((note_msg.rstrip().endswith("#note\n\nCODE_MOWER_BUILDER:claude"), builder_lineage.extract_commit_builder_trailers(note_msg)), (True, ("claude",)))
            # UTF-8 `ń` (0x85 NEL byte), `core.commentChar=auto` with blank lines, and ISO-8859-1 raw bytes survive untouched.
            _git(repo, "config", "core.commentChar", "auto")
            self.assertEqual(_commit_msg("x = 9.5\n", "Fix koń\n\nBody").rstrip(), "Fix koń\n\nBody\n\nCODE_MOWER_BUILDER:claude")
            _git(repo, "config", "--unset", "core.commentChar")
            _git(repo, "config", "i18n.commitEncoding", "ISO-8859-1")
            (latin1 := tmp_path / "latin1.txt").write_bytes(b"Fix caf\xe9\n\n# note 1\n# note 2\n")
            (repo / "app.py").write_text("x = 10\n", encoding="utf-8")
            _git(repo, "add", "app.py", env=git_env)
            subprocess.run(["git", "commit", "-F", str(latin1)], cwd=repo, env=git_env, check=True, capture_output=True)
            _git(repo, "config", "--unset", "i18n.commitEncoding")
            self.assertIn(b"Fix caf\xe9\n\n# note 1\n# note 2\n\nCODE_MOWER_BUILDER:claude\n", subprocess.run(["git", "cat-file", "commit", "HEAD"], cwd=repo, check=True, capture_output=True).stdout)
            # Explicit `commit.cleanup=strip` preserves `#` / `;` comments & trailer blocks with interleaved comments; merge & ambiguity skip safely.
            _git(repo, "config", "commit.cleanup", "strip")
            for cc, raw, want in (
                (None, "feat: comments\n\n# Bitte geben Sie die Commit-Nachricht ein.\n# Auf Branch feat/demo\n", "feat: comments\n\nCODE_MOWER_BUILDER:claude\n# Bitte geben Sie die Commit-Nachricht ein.\n# Auf Branch feat/demo\n"),
                (";", "#123: keep hash\n\n; Please enter the commit message\n; On branch feat/demo\n", "#123: keep hash\n\nCODE_MOWER_BUILDER:claude\n; Please enter the commit message\n; On branch feat/demo\n"),
            ):
                if cc:
                    _git(repo, "config", "core.commentChar", cc)
                (mf := tmp_path / f"COMMIT_{cc or 'hash'}").write_text(raw, encoding="utf-8")
                subprocess.run([str(hook_path), str(mf)], cwd=repo, env=git_env, check=True)
                if cc:
                    _git(repo, "config", "--unset", "core.commentChar")
                self.assertEqual(mf.read_text(encoding="utf-8"), want)
            strip_msg = _commit_msg("x = 11\n", "feat: strip interleaved\n\nCODE_MOWER_BUILDER:claude\n# note between trailers\nSigned-off-by: Alice <alice@example.invalid>", extra_env={"CODEX_THREAD_ID": "t-3"})
            self.assertEqual((builder_lineage.extract_commit_builder_trailers(strip_msg), "CODE_MOWER_BUILDER:claude\nSigned-off-by: Alice <alice@example.invalid>\nCODE_MOWER_BUILDER:codex" in strip_msg), (("claude", "codex"), True))
            _git(repo, "config", "--unset", "commit.cleanup")
            (repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n", encoding="utf-8")
            (mf := tmp_path / "MSG_MERGE").write_text("Merge branch 'main'\n", encoding="utf-8")
            subprocess.run([str(hook_path), str(mf)], cwd=repo, env=git_env, check=True)
            (repo / ".git" / "MERGE_HEAD").unlink()
            (amb := tmp_path / "MSG_AMB").write_text("feat: amb\n", encoding="utf-8")
            with redirect_stderr(StringIO()) as amb_err:
                amb_res = agent_setup.apply_commit_msg_hook(amb, fallback_builder="claude", repo_root=repo, env={**env, "CLAUDECODE": "1", "CODEX_SANDBOX": "1"})
            self.assertEqual((mf.read_text(encoding="utf-8"), amb_res, "AMBIGUOUS_BUILDER" in amb_err.getvalue(), amb.read_text(encoding="utf-8")), ("Merge branch 'main'\n", False, True, "feat: amb\n"))
            # Foreign hook is refused; non-directory config/hook parents return structured errors.
            foreign_repo = _init_repo(tmp_path / "foreign")
            (fh := foreign_repo / ".git" / "hooks" / "commit-msg").parent.mkdir(parents=True, exist_ok=True)
            fh.write_text("#!/bin/sh\necho custom hook\n", encoding="utf-8")
            rc_for, out_for, _ = _run_agent(["setup", "--builder", "codex", "--install-hook", "--repo-root", str(foreign_repo), "--json"], env={"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg-foreign")})
            (blocker := tmp_path / "not-a-dir").write_text("file\n", encoding="utf-8")
            rc_c, out_c, _ = _run_agent(["setup", "--builder", "codex", "--json"], env={"CODE_MOWER_CONFIG_DIR": str(blocker)})
            _git(foreign_repo, "config", "core.hooksPath", str(blocker))
            rc_h, out_h, _ = _run_agent(["setup", "--builder", "codex", "--install-hook", "--repo-root", str(foreign_repo), "--json"], env={"CODE_MOWER_CONFIG_DIR": str(tmp_path / "cfg-hk")})
            self.assertEqual((rc_for, json.loads(out_for)["error_code"], fh.read_text(encoding="utf-8"), (tmp_path / "cfg-foreign" / "agent.json").exists(), rc_c, json.loads(out_c)["error_code"], rc_h, json.loads(out_h)["error_code"]), (2, "HOOK_CONFLICT", "#!/bin/sh\necho custom hook\n", False, 2, "CONFIG_ERROR", 2, "HOOK_ERROR"))


if __name__ == "__main__":
    unittest.main()
