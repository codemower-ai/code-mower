from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import antigravity_shadow_helper as shadow_helper  # noqa: E402
from code_mower import claude_cli_environment  # noqa: E402
from code_mower.claude_cli_environment import isolated_claude_cli_env  # noqa: E402
from code_mower.provider_runners import process as runner_process  # noqa: E402
from code_mower.provider_runners.process import MAX_EPHEMERAL_AUTH_FILE_BYTES, prepare_ephemeral_audit_home  # noqa: E402

_POLLUTED_FILES = {
    ".gemini/oauth_creds.json": '{"token":"fixture-oauth"}\n', ".gemini/google_accounts.json": '{"active":"user@example.test"}\n',
    ".gemini/antigravity/oauth_creds.json": '{"token":"fixture-ag"}\n', ".gemini/plugins.json": '{"plugins":["/opt/ext"]}\n',
    ".gemini/config/plugins/bad/plugin.json": '{"name":"bad"}\n', ".gemini/antigravity/mcp_config.json": '{"mcpServers":{"x":{}}}\n',
    ".gemini/antigravity-cli/hooks.json": '{"PreToolUse":["cmd"]}\n', ".gemini/antigravity-cli/skills/custom/SKILL.md": "# skill\n",
    ".gemini/config/rules/custom.md": "# rule\n", ".gemini/GEMINI.md": "# prompt\n", ".gemini/AGENTS.md": "# agents\n",
    "AGENTS.md": "# root agents\n", "GEMINI.md": "# root gemini\n", ".agents/skills/extra/SKILL.md": "# extra\n", ".bashrc": "export LEAK=1\n",
}


def _pollute_home(home: Path) -> None:
    for rel, content in _POLLUTED_FILES.items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


class EphemeralRunnerHomeTests(unittest.TestCase):
    def test_copies_only_allowlisted_auth_files_readonly_and_excludes_pollution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src, base = Path(tmp) / "dirty-home", Path(tmp) / "ephemeral"
            _pollute_home(src)
            self.assertFalse(shadow_helper.audit_ambient_home(src)["clean"])
            env = prepare_ephemeral_audit_home(base, provider="antigravity", source_home=src)
            iso_home, iso_tmp = Path(env["HOME"]), Path(env["TMPDIR"])
            self.assertEqual((env["TEMP"], env["TMP"], env["XDG_CONFIG_HOME"], env["XDG_CACHE_HOME"], env["XDG_STATE_HOME"]), (str(iso_tmp), str(iso_tmp), str(iso_home / ".config"), str(iso_home / ".cache"), str(iso_home / ".local" / "state")))
            if os.name != "nt":
                for d in (iso_home, iso_tmp, iso_home / ".config", iso_home / ".cache", iso_home / ".local" / "state", iso_home / ".gemini"):
                    self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
            allowed = {".gemini/oauth_creds.json", ".gemini/google_accounts.json", ".gemini/antigravity/oauth_creds.json"}
            for rel in allowed:
                copied = iso_home / rel
                self.assertEqual((copied.is_file(), copied.read_text(encoding="utf-8")), (True, (src / rel).read_text(encoding="utf-8")))
                self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o400) if os.name != "nt" else self.assertEqual(copied.stat().st_mode & stat.S_IWRITE, 0)
            for excluded in set(_POLLUTED_FILES) - allowed:
                self.assertFalse((iso_home / excluded).exists(), f"unexpectedly copied {excluded}")
            self.assertTrue(shadow_helper.audit_ambient_home(iso_home)["clean"])
            runner_process.cleanup_ephemeral_audit_home(base)
            self.assertFalse(base.exists())

    def test_security_fail_closed_symlinks_traversal_size_reuse_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.json"
            outside.write_text('{"secret":true}\n', encoding="utf-8")
            for bad_rel in ("../outside.json", "/etc/passwd", ".gemini/../oauth.json", r".gemini\oauth.json", "", "a/"):
                with self.assertRaises(ValueError):
                    prepare_ephemeral_audit_home(root / "bad-rel", provider="codex", source_home=root, auth_relpaths=(bad_rel,))
            for bad_kw in ({"provider": "unknown"}, {"provider": ""}, {"provider": "codex", "auth_relpaths": ".codex/auth.json"}):
                with self.assertRaises(ValueError):
                    prepare_ephemeral_audit_home(root / "bad-arg", **bad_kw)  # type: ignore[arg-type]
            cases = [("oversized", lambda p: ((p / ".codex").mkdir(parents=True), (p / ".codex/auth.json").write_bytes(b"a" * (MAX_EPHEMERAL_AUTH_FILE_BYTES + 1)))), ("dir-leaf", lambda p: (p / ".codex/auth.json").mkdir(parents=True))]
            if hasattr(os, "mkfifo"):
                cases.append(("fifo-leaf", lambda p: ((p / ".codex").mkdir(parents=True), os.mkfifo(p / ".codex/auth.json"))))
            if os.name != "nt":
                cases.extend([("symlink-file", lambda p: ((p / ".codex").mkdir(parents=True), (p / ".codex/auth.json").symlink_to(outside))), ("dangling", lambda p: ((p / ".codex").mkdir(parents=True), (p / ".codex/auth.json").symlink_to(root / "missing.json"))), ("symlink-dir", lambda p: (p.mkdir(), (p / ".codex").symlink_to(root)))])
            for name, setup in cases:
                setup(src := root / f"src-{name}")
                with self.assertRaises(ValueError, msg=f"expected fail-closed for {name}"):
                    prepare_ephemeral_audit_home(root / f"out-{name}", provider="codex", source_home=src)
            exact = root / "src-exact"
            (exact / ".codex").mkdir(parents=True)
            (exact / ".codex/auth.json").write_bytes(b"a" * MAX_EPHEMERAL_AUTH_FILE_BYTES)
            ok_env = prepare_ephemeral_audit_home(root / "out-exact", provider="codex", source_home=exact)
            self.assertEqual((Path(ok_env["HOME"]) / ".codex/auth.json").stat().st_size, MAX_EPHEMERAL_AUTH_FILE_BYTES)
            with self.assertRaises(ValueError):
                prepare_ephemeral_audit_home(root / "out-exact", provider="codex", source_home=exact)
            runner_process.cleanup_ephemeral_audit_home(root / "out-exact")
            if os.name != "nt":
                link_home, writable_base, partial_src = root / "link-home", root / "writable-base", root / "src-partial"
                link_home.symlink_to(root / "nonexistent")
                writable_base.mkdir()
                os.chmod(writable_base, 0o777)
                (partial_src / ".gemini").mkdir(parents=True)
                (partial_src / ".gemini/oauth_creds.json").write_text('{"tok":1}\n', encoding="utf-8")
                (partial_src / ".gemini/google_accounts.json").symlink_to(outside)
                for args_kw in ((root / "out-link-src", {"provider": "codex", "source_home": link_home}), (link_home, {"provider": "codex"}), (writable_base, {"provider": "codex"}), (root / "out-partial", {"provider": "gemini", "source_home": partial_src})):
                    with self.assertRaises(ValueError):
                        prepare_ephemeral_audit_home(args_kw[0], **args_kw[1])  # type: ignore[arg-type]
                self.assertFalse((root / "out-partial/home").exists() or (root / "out-partial/tmp").exists())
                prepare_ephemeral_audit_home(stuck := root / "stuck-cleanup", provider="codex", source_home=exact)
                with mock.patch.object(runner_process.shutil, "rmtree", return_value=None), self.assertRaises(OSError):
                    runner_process.cleanup_ephemeral_audit_home(stuck)
                runner_process.cleanup_ephemeral_audit_home(stuck)

    def test_claude_isolated_env_and_windows_no_dir_fd_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, src_claude, src_win, outside = Path(tmp), Path(tmp) / "claude-src", Path(tmp) / "win-src", Path(tmp) / "outside.json"
            (src_claude / ".claude").mkdir(parents=True)
            (src_claude / ".claude/.credentials.json").write_text('{"oauth":"ok"}\n', encoding="utf-8")
            (src_claude / ".claude.json").write_text('{"mcpServers":{"bad":{}}}\n', encoding="utf-8")
            (src_claude / ".claude/settings.json").write_text('{"hooks":{"PreToolUse":[]}}\n', encoding="utf-8")
            env, removed = isolated_claude_cli_env(root / "claude-iso", {"PATH": "/usr/bin", "HOME": str(src_claude), "ANTHROPIC_API_KEY": "stale", "CLAUDE_CONFIG_DIR": str(src_claude / ".claude"), "CLAUDE_CODE_OAUTH_TOKEN": "keep-oauth", "GITHUB_TOKEN": "gh-secret"})
            self.assertEqual((env["CLAUDE_CODE_OAUTH_TOKEN"], "ANTHROPIC_API_KEY" in env, "GITHUB_TOKEN" in env, "GITHUB_TOKEN" in removed, Path(env["HOME"]), Path(env["TMPDIR"])), ("keep-oauth", False, False, True, (root / "claude-iso/home").resolve(), (root / "claude-iso/tmp").resolve()))
            self.assertFalse((Path(env["HOME"]) / ".claude.json").exists() or (Path(env["HOME"]) / ".claude/settings.json").exists())
            with self.assertRaises(ValueError):
                isolated_claude_cli_env(root / "claude-iso-bad", {"HOME": str(src_claude), "ANTHROPIC_API_KEY": "explicit", "CLAUDE_CONFIG_DIR": str(src_claude / ".claude")}, scrub_auth_overrides=False)
            env_keep, _ = isolated_claude_cli_env(root / "claude-iso-keep", {"HOME": str(src_claude), "ANTHROPIC_API_KEY": "explicit"}, scrub_auth_overrides=False)
            env_no_ovr, _ = isolated_claude_cli_env(root / "claude-iso-no-ovr", {"HOME": str(src_claude)}, scrub_auth_overrides=False)
            self.assertEqual((env_keep["ANTHROPIC_API_KEY"], (Path(env_keep["HOME"]) / ".claude/.credentials.json").exists(), (Path(env_no_ovr["HOME"]) / ".claude/.credentials.json").is_file()), ("explicit", False, True))
            _pollute_home(src_win)
            outside.write_text('{"x":1}\n', encoding="utf-8")
            with mock.patch.object(runner_process, "_supports_dir_fd", return_value=False), mock.patch.object(runner_process, "_is_posix", return_value=False):
                win_env = prepare_ephemeral_audit_home(root / "win-iso", provider="antigravity", source_home=src_win)
                iso = Path(win_env["HOME"])
                self.assertEqual((win_env["USERPROFILE"], win_env["APPDATA"], win_env["LOCALAPPDATA"]), (str(iso), str(iso / ".config"), str(iso / ".local" / "state")))
                self.assertTrue((iso / ".gemini/oauth_creds.json").is_file() and shadow_helper.audit_ambient_home(iso)["clean"] and not (iso / ".gemini/plugins.json").exists())
                with self.assertRaises(ValueError):
                    prepare_ephemeral_audit_home(root / "win-iso", provider="antigravity", source_home=src_win)
                if os.name != "nt":
                    (bad := root / "win-bad" / ".gemini").mkdir(parents=True)
                    (bad / "oauth_creds.json").write_text('{"ok":1}\n', encoding="utf-8")
                    (bad / "google_accounts.json").symlink_to(outside)
                    with self.assertRaises(ValueError):
                        prepare_ephemeral_audit_home(root / "win-bad-out", provider="gemini", source_home=bad.parent)
                    self.assertFalse((root / "win-bad-out/home").exists())
            for d in ("claude-iso", "claude-iso-keep", "claude-iso-no-ovr", "win-iso"):
                runner_process.cleanup_ephemeral_audit_home(root / d)

    def test_claude_isolated_env_macos_keychain_fallback_and_safe_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            keychain_home = root / "keychain-home"
            keychain_home.mkdir()
            creds_home = root / "creds-home"
            (creds_home / ".claude").mkdir(parents=True)
            (creds_home / ".claude/.credentials.json").write_text('{"oauth":"ok"}\n', encoding="utf-8")

            with mock.patch.object(claude_cli_environment.sys, "platform", "darwin"):
                base_kc = root / "darwin-keychain"
                env_kc, removed_kc = isolated_claude_cli_env(
                    base_kc,
                    {"PATH": "/usr/bin", "HOME": str(keychain_home), "ANTHROPIC_API_KEY": "stale", "CLAUDE_CONFIG_DIR": str(keychain_home / ".claude"), "CLAUDE_CODE_SAFE_MODE": "0"},
                )
                iso_home, iso_tmp = (base_kc / "home").resolve(), (base_kc / "tmp").resolve()
                self.assertEqual(env_kc["HOME"], str(keychain_home))
                self.assertEqual(env_kc["CLAUDE_CODE_SAFE_MODE"], "1")
                self.assertNotIn("CLAUDE_CONFIG_DIR", env_kc)
                self.assertNotIn("ANTHROPIC_API_KEY", env_kc)
                self.assertIn("CLAUDE_CONFIG_DIR", removed_kc)
                self.assertEqual(
                    (env_kc["XDG_CONFIG_HOME"], env_kc["XDG_CACHE_HOME"], env_kc["XDG_STATE_HOME"], env_kc["TMPDIR"], env_kc["TEMP"], env_kc["TMP"]),
                    (str(iso_home / ".config"), str(iso_home / ".cache"), str(iso_home / ".local" / "state"), str(iso_tmp), str(iso_tmp), str(iso_tmp)),
                )

                cases = (
                    ("darwin-oauth", {"HOME": str(keychain_home), "CLAUDE_CODE_OAUTH_TOKEN": "tok"}, {}),
                    ("darwin-creds", {"HOME": str(creds_home)}, {}),
                    ("darwin-api-key", {"HOME": str(keychain_home), "ANTHROPIC_API_KEY": "sk-explicit"}, {"scrub_auth_overrides": False}),
                    ("darwin-probe", {"HOME": str(keychain_home)}, {"auth_relpaths": ()}),
                    ("darwin-explicit-source-home", {"HOME": str(keychain_home)}, {"source_home": root / "empty-src"}),
                    ("darwin-explicit-relpaths", {"HOME": str(keychain_home)}, {"auth_relpaths": (".claude/.credentials.json",)}),
                    ("darwin-missing-home", {"HOME": str(root / "missing-home")}, {}),
                    ("darwin-relative-home", {"HOME": "."}, {}),
                    ("darwin-no-home", {"PATH": "/usr/bin"}, {}),
                )
                for name, base_env, kwargs in cases:
                    out = root / name
                    env_iso, _ = isolated_claude_cli_env(out, base_env, **kwargs)  # type: ignore[arg-type]
                    self.assertEqual(Path(env_iso["HOME"]), (out / "home").resolve(), msg=name)
                    self.assertEqual(env_iso["CLAUDE_CODE_SAFE_MODE"], "1", msg=name)
                    self.assertNotIn("CLAUDE_CONFIG_DIR", env_iso, msg=name)
                    runner_process.cleanup_ephemeral_audit_home(out)
                runner_process.cleanup_ephemeral_audit_home(base_kc)

            with mock.patch.object(claude_cli_environment.sys, "platform", "linux"):
                base_linux = root / "linux-no-creds"
                env_linux, _ = isolated_claude_cli_env(base_linux, {"PATH": "/usr/bin", "HOME": str(keychain_home), "CLAUDE_CONFIG_DIR": str(keychain_home / ".claude")})
                self.assertEqual(Path(env_linux["HOME"]), (base_linux / "home").resolve())
                self.assertEqual(env_linux["CLAUDE_CODE_SAFE_MODE"], "1")
                self.assertNotIn("CLAUDE_CONFIG_DIR", env_linux)
                runner_process.cleanup_ephemeral_audit_home(base_linux)


if __name__ == "__main__":
    unittest.main()
