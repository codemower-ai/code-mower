from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import antigravity_shadow_helper as shadow_helper  # noqa: E402
from code_mower.claude_cli_environment import isolated_claude_cli_env  # noqa: E402
from code_mower.provider_runners.process import MAX_EPHEMERAL_AUTH_FILE_BYTES, prepare_ephemeral_audit_home  # noqa: E402

_POLLUTED_FILES = {
    ".gemini/oauth_creds.json": '{"token":"fixture-oauth"}\n',
    ".gemini/google_accounts.json": '{"active":"user@example.test"}\n',
    ".gemini/antigravity/oauth_creds.json": '{"token":"fixture-ag"}\n',
    ".gemini/plugins.json": '{"plugins":["/opt/ext"]}\n',
    ".gemini/config/plugins/bad/plugin.json": '{"name":"bad"}\n',
    ".gemini/antigravity/mcp_config.json": '{"mcpServers":{"x":{}}}\n',
    ".gemini/antigravity-cli/hooks.json": '{"PreToolUse":["cmd"]}\n',
    ".gemini/antigravity-cli/skills/custom/SKILL.md": "# skill\n",
    ".gemini/config/rules/custom.md": "# rule\n",
    ".gemini/GEMINI.md": "# prompt\n", ".gemini/AGENTS.md": "# agents\n",
    "AGENTS.md": "# root agents\n", "GEMINI.md": "# root gemini\n",
    ".agents/skills/extra/SKILL.md": "# extra\n", ".bashrc": "export LEAK=1\n",
}


def _pollute_home(home: Path) -> None:
    for rel, content in _POLLUTED_FILES.items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


class EphemeralRunnerHomeTests(unittest.TestCase):
    def test_copies_only_allowlisted_auth_files_readonly_and_excludes_pollution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, base = root / "dirty-home", root / "ephemeral"
            _pollute_home(src)
            self.assertFalse(shadow_helper.audit_ambient_home(src)["clean"])

            env = prepare_ephemeral_audit_home(base, provider="antigravity", source_home=src)
            iso_home, iso_tmp = Path(env["HOME"]), Path(env["TMPDIR"])
            self.assertEqual((env["TEMP"], env["TMP"]), (str(iso_tmp), str(iso_tmp)))
            self.assertEqual((env["XDG_CONFIG_HOME"], env["XDG_CACHE_HOME"], env["XDG_STATE_HOME"]), (str(iso_home / ".config"), str(iso_home / ".cache"), str(iso_home / ".local" / "state")))
            for d in (iso_home, iso_tmp, iso_home / ".config", iso_home / ".cache", iso_home / ".local" / "state", iso_home / ".gemini"):
                self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
            allowed = {".gemini/oauth_creds.json", ".gemini/google_accounts.json", ".gemini/antigravity/oauth_creds.json"}
            for rel in allowed:
                copied = iso_home / rel
                self.assertEqual((copied.is_file(), stat.S_IMODE(copied.stat().st_mode), copied.read_text(encoding="utf-8")), (True, 0o400, (src / rel).read_text(encoding="utf-8")))
            for excluded in set(_POLLUTED_FILES) - allowed:
                self.assertFalse((iso_home / excluded).exists(), f"unexpectedly copied {excluded}")
            self.assertTrue(shadow_helper.audit_ambient_home(iso_home)["clean"])

    def test_security_fail_closed_symlinks_traversal_size_and_non_regular(self) -> None:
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

            for name, setup in (
                ("symlink-file", lambda p: ((p / ".codex").mkdir(parents=True), (p / ".codex/auth.json").symlink_to(outside))),
                ("dangling", lambda p: ((p / ".codex").mkdir(parents=True), (p / ".codex/auth.json").symlink_to(root / "missing.json"))),
                ("symlink-dir", lambda p: (p.mkdir(), (p / ".codex").symlink_to(root))),
                ("oversized", lambda p: ((p / ".codex").mkdir(parents=True), (p / ".codex/auth.json").write_bytes(b"a" * (MAX_EPHEMERAL_AUTH_FILE_BYTES + 1)))),
                ("dir-leaf", lambda p: (p / ".codex/auth.json").mkdir(parents=True)),
                ("fifo-leaf", lambda p: ((p / ".codex").mkdir(parents=True), os.mkfifo(p / ".codex/auth.json"))),
            ):
                src = root / f"src-{name}"
                setup(src)
                with self.assertRaises(ValueError, msg=f"expected fail-closed for {name}"):
                    prepare_ephemeral_audit_home(root / f"out-{name}", provider="codex", source_home=src)

            link_home = root / "link-home"
            link_home.symlink_to(root / "nonexistent")
            for args_kw in ((root / "out-link-src", {"provider": "codex", "source_home": link_home}), (link_home, {"provider": "codex"})):
                with self.assertRaises(ValueError):
                    prepare_ephemeral_audit_home(args_kw[0], **args_kw[1])  # type: ignore[arg-type]
            exact = root / "src-exact"
            (exact / ".codex").mkdir(parents=True)
            (exact / ".codex/auth.json").write_bytes(b"a" * MAX_EPHEMERAL_AUTH_FILE_BYTES)
            ok_env = prepare_ephemeral_audit_home(root / "out-exact", provider="codex", source_home=exact)
            self.assertEqual((Path(ok_env["HOME"]) / ".codex/auth.json").stat().st_size, MAX_EPHEMERAL_AUTH_FILE_BYTES)
            # Reusing a base_dir with pre-existing home/tmp or group/world-writable base_dir must fail closed.
            with self.assertRaises(ValueError):
                prepare_ephemeral_audit_home(root / "out-exact", provider="codex", source_home=exact)
            writable_base = root / "writable-base"
            writable_base.mkdir()
            os.chmod(writable_base, 0o777)
            with self.assertRaises(ValueError):
                prepare_ephemeral_audit_home(writable_base, provider="codex")
            # Partial failure after copying a first credential must clean up home/tmp on disk.
            partial_src = root / "src-partial"
            (partial_src / ".gemini").mkdir(parents=True)
            (partial_src / ".gemini/oauth_creds.json").write_text('{"tok":1}\n', encoding="utf-8")
            (partial_src / ".gemini/google_accounts.json").symlink_to(outside)
            partial_out = root / "out-partial"
            with self.assertRaises(ValueError):
                prepare_ephemeral_audit_home(partial_out, provider="gemini", source_home=partial_src)
            self.assertFalse((partial_out / "home").exists() or (partial_out / "tmp").exists())

    def test_claude_isolated_env_and_shadow_prepare_home_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_claude = root / "claude-src"
            (src_claude / ".claude").mkdir(parents=True)
            (src_claude / ".claude/.credentials.json").write_text('{"oauth":"ok"}\n', encoding="utf-8")
            (src_claude / ".claude.json").write_text('{"mcpServers":{"bad":{}}}\n', encoding="utf-8")
            (src_claude / ".claude/settings.json").write_text('{"hooks":{"PreToolUse":[]}}\n', encoding="utf-8")
            env, removed = isolated_claude_cli_env(
                root / "claude-iso",
                {"PATH": "/usr/bin", "HOME": str(src_claude), "ANTHROPIC_API_KEY": "stale", "CLAUDE_CONFIG_DIR": str(src_claude / ".claude"), "CLAUDE_CODE_OAUTH_TOKEN": "keep-oauth", "GITHUB_TOKEN": "gh-secret"},
            )
            self.assertEqual((env["CLAUDE_CODE_OAUTH_TOKEN"], "ANTHROPIC_API_KEY" in env, "GITHUB_TOKEN" in env, "GITHUB_TOKEN" in removed), ("keep-oauth", False, False, True))
            self.assertEqual((Path(env["HOME"]), Path(env["TMPDIR"])), ((root / "claude-iso/home").resolve(), (root / "claude-iso/tmp").resolve()))
            self.assertEqual(stat.S_IMODE((Path(env["HOME"]) / ".claude/.credentials.json").stat().st_mode), 0o400)
            self.assertFalse((Path(env["HOME"]) / ".claude.json").exists() or (Path(env["HOME"]) / ".claude/settings.json").exists())
            env_keep, removed_keep = isolated_claude_cli_env(root / "claude-iso-keep", {"HOME": str(src_claude), "ANTHROPIC_API_KEY": "explicit", "CLAUDE_CONFIG_DIR": str(src_claude / ".claude")}, scrub_auth_overrides=False)
            self.assertEqual((env_keep["ANTHROPIC_API_KEY"], "CLAUDE_CONFIG_DIR" in env_keep, "CLAUDE_CONFIG_DIR" in removed_keep), ("explicit", False, True))

            dirty_ag = root / "ag-dirty"
            _pollute_home(dirty_ag)
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf):
                rc = shadow_helper.main(["prepare-home", "--base-dir", str(root / "ag-iso"), "--source-home", str(dirty_ag)])
            parsed = json.loads(out_buf.getvalue())
            self.assertEqual((rc, parsed["clean"], parsed["audit"]["clean"], Path(parsed["home"])), (0, True, True, (root / "ag-iso/home").resolve()))
            self.assertTrue((Path(parsed["home"]) / ".gemini/oauth_creds.json").is_file())
            bad_ag = root / "ag-bad"
            (bad_ag / ".gemini").mkdir(parents=True)
            (bad_ag / ".gemini/oauth_creds.json").symlink_to(dirty_ag / ".bashrc")
            with redirect_stderr(err_buf):
                rc_bad = shadow_helper.main(["prepare-home", "--base-dir", str(root / "ag-iso-bad"), "--source-home", str(bad_ag)])
            self.assertTrue(rc_bad == 1 and "error:" in err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
