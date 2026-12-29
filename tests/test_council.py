"""Unit tests for `code-mower council`."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import cli, council, preflight


def _fake_which(present: set[str]):
    return lambda name, path=None: f"/usr/local/bin/{name}" if name in present else None


class CouncilTests(unittest.TestCase):
    def test_discover_lanes_opt_in_grok_bad_keyfile_and_shadow_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_key, target_js, gem_link, shadow = Path(tmp) / "bad.key", Path(tmp) / "index.js", Path(tmp) / "gemini", Path(tmp) / "claude"
            bad_key.write_bytes(b"\xff\xfe\x00")
            lanes, chair = council.discover_council_lanes(env={"XAI_API_KEY_FILE": str(bad_key)}, which=_fake_which({"claude", "codex", "agy", "grok"}))
            self.assertEqual((list(lanes), chair), (["claude", "codex"], "claude"))
            lanes2, chair2 = council.discover_council_lanes(env={"ANTIGRAVITY_CLI_USE_AMBIENT_HOME": "1", "XAI_API_KEY": "xai-key"}, which=_fake_which({"codex", "agy", "grok"}))
            self.assertEqual((list(lanes2), chair2), (["codex", "antigravity", "grok"], "codex"))
            for p in (target_js, shadow):
                p.write_text("#!/bin/sh\n", encoding="utf-8")
                os.chmod(p, 0o700)
            gem_link.symlink_to(target_js)
            # Disabled agy must not hide a usable symlinked gemini fallback.
            entries, _ = council._discover_lanes_with_drivers(env={"GEMINI_API_KEY": "g-key"}, which=lambda n: str(gem_link) if n == "gemini" else _fake_which({"claude", "agy"})(n))
            self.assertEqual(entries["antigravity"][1], "gemini")
            old_cwd = Path.cwd()
            try:
                os.chdir(tmp)
                self.assertIsNone(council._resolve_binary({"CLAUDE_CLI_PATH": "./claude"}, lambda _: None, ("CLAUDE_CLI_PATH",), ("claude",)))
            finally:
                os.chdir(old_cwd)
        with self.assertRaises(council.CouncilError) as low:
            council.discover_council_lanes(env={}, which=_fake_which({"claude"}))
        self.assertEqual(low.exception.code, "INSUFFICIENT_LANES")
        self.assertEqual(council.discover_council_lanes(env={}, which=_fake_which({"claude"}), allow_single_lane=True)[1], "claude")

    def test_context_and_output_containment_symlinks_binary_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, outside = Path(tmp) / "repo", Path(tmp) / "outside"
            root.mkdir()
            outside.mkdir()
            (outside / "secret.txt").write_text("top-secret", encoding="utf-8")
            (root / "good.md").write_text("design notes", encoding="utf-8")
            (root / "bin.dat").write_bytes(b"\x00\x01\x02")
            (root / "escape.md").symlink_to(outside / "secret.txt")
            (root / "internal_link.md").symlink_to(root / "good.md")
            (root / "out_link").symlink_to(outside)
            for kwargs, code in (({"topic": "x", "context_files": ["../outside/secret.txt"]}, "PATH_ESCAPE"), ({"topic": "x", "context_files": ["escape.md"]}, "SYMLINK_REJECTED"), ({"prompt_file": "internal_link.md"}, "SYMLINK_REJECTED"), ({"topic": "x", "context_files": ["bin.dat"]}, "BINARY_FILE")):
                with self.subTest(code=code), self.assertRaises(council.CouncilError) as err:
                    council.build_council_context(repo_root=root, git_summary=False, **kwargs)
                self.assertEqual(err.exception.code, code)
            with self.assertRaises(council.CouncilError) as out_sym:
                council._write_output_file(root, Path("out_link/report.md"), "data")
            self.assertEqual(out_sym.exception.code, "SYMLINK_REJECTED")
            ctx = council.build_council_context(repo_root=root, topic="RFC", context_files=["good.md"], git_summary=False)
            self.assertEqual(ctx.total_bytes, len(ctx.topic.encode("utf-8")) + len(ctx.context_text.encode("utf-8")))

    def test_full_pipeline_blind_round1_chair_synthesis_and_round2_critique(self) -> None:
        seen: list[tuple[str, str, str]] = []

        def fake_runner(req: council.CouncilLaneRequest) -> str:
            seen.append((req.lane, req.stage, req.prompt))
            if req.stage == "round1":
                return f"Proposal from {req.lane}: use SQLite WAL."
            if req.stage == "chair_synthesis":
                return '## "Best-Of" Synthesis\nUnified plan.\n\n## Open Disagreements\n| Topic | Positions | Trade-off | Recommendation |\n| --- | --- | --- | --- |\n| Storage | WAL vs PG | Simple vs scale | Start WAL |\n'
            return "P1: Omitted migration rollback." if req.lane == "codex" else council.NO_FINDINGS_SENTINEL

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "council-report.md"
            res = council.run_council(topic="Design local store", repo_root=tmp, git_summary=False, out_path=out_file, env={"ANTIGRAVITY_CLI_USE_AMBIENT_HOME": "1"}, which=_fake_which({"claude", "codex", "agy"}), runner=fake_runner)
            self.assertEqual((res["effective_chair"], sorted(res["round1"])), ("claude", ["antigravity", "claude", "codex"]))
            self.assertTrue(all("Proposal from " not in p for _, s, p in seen if s == "round1"))
            r2 = [p for _, s, p in seen if s == "round2"]
            self.assertTrue(r2 and all("BLIND ROUND 1 PROPOSALS" in p and "CHAIR SYNTHESIS" in p for p in r2))
            self.assertEqual((sorted(res["round2"]), res["unresolved_p0_p1_lanes"]), (["antigravity", "codex"], ["codex"]))
            self.assertEqual(out_file.read_text(encoding="utf-8"), res["markdown"])

    def test_partial_lane_failure_envelope_errors_and_cli_wiring(self) -> None:
        for raw_out, code in ((b'{"type":"result","subtype":"error_max_turns","result":""}', "RUNNER_FAILED"), (b"not-json-proxy-error", "INVALID_OUTPUT")):
            with self.subTest(code=code), self.assertRaises(council.CouncilError) as env_err:
                council._extract_output(preflight._BoundedSubprocessResult(0, raw_out, b"", False, False, False), lane="claude", timeout=10)
            self.assertEqual(env_err.exception.code, code)

        def flaky(req: council.CouncilLaneRequest) -> str:
            if req.lane == "claude":
                raise council.CouncilError("RUNNER_TIMEOUT", "claude timed out")
            return f"Plan from {req.lane}" if req.stage == "round1" else ('## "Best-Of" Synthesis\nFallback.' if req.stage == "chair_synthesis" else council.NO_FINDINGS_SENTINEL)

        with tempfile.TemporaryDirectory() as tmp:
            res = council.run_council(topic="API", repo_root=tmp, git_summary=False, env={"ANTIGRAVITY_CLI_USE_AMBIENT_HOME": "1"}, which=_fake_which({"claude", "codex", "agy"}), runner=flaky)
            self.assertEqual((res["effective_chair"], res["unresolved_p0_p1_lanes"]), ("codex", []))
            with self.assertRaises(council.CouncilError) as ctx:
                council.run_council(topic="API", repo_root=tmp, git_summary=False, env={}, which=_fake_which({"claude", "codex"}), runner=flaky)
            self.assertEqual(ctx.exception.code, "INSUFFICIENT_ROUND1_RESULTS")
        with redirect_stdout(io.StringIO()) as help_out, self.assertRaises(SystemExit) as raised:
            cli.main(["council", "--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("code-mower council", help_out.getvalue())
        with mock.patch.object(council.shutil, "which", side_effect=_fake_which({"claude", "codex"})), mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()) as dry_out:
            self.assertEqual(cli.main(["council", "Zero-config test", "--dry-run", "--json", "--no-git-summary"]), 0)
        parsed = json.loads(dry_out.getvalue())
        self.assertEqual((parsed["schema"], parsed["dry_run"], parsed["lanes"]), (council.COUNCIL_SCHEMA, True, ["claude", "codex"]))


if __name__ == "__main__":
    unittest.main()
