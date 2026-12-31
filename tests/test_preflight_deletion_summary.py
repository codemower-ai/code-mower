from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from code_mower import preflight


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(base_dir: Path, files: dict[str, str | bytes]) -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.invalid")
    _git(repo, "config", "user.name", "Test Dev")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content) if isinstance(content, bytes) else path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return repo


def _run(repo: Path, *, lane: str = "claude", runner=None) -> tuple[int, dict]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = preflight.main(
            ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--lane", lane, "--json"],
            runner=runner or (lambda _req: {"verdict": "pass", "findings": []}),
            env={},
        )
    return rc, json.loads(out.getvalue())


class PreflightDeletionSummaryTests(unittest.TestCase):
    def test_large_deleted_file_with_small_modified_and_renamed_file_succeeds(self) -> None:
        huge = "".join(f"legacy_row_{i} = {'x' * 70}\n" for i in range(3200))
        self.assertGreater(len(huge.encode("utf-8")), preflight.MAX_PROMPT_DIFF_BYTES)
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp), {
                "legacy/huge.py": huge,
                "legacy/extra.py": "unused = 1\n",
                "app.py": "value = 1\n",
                "old_name.py": "".join(f"keep_{i} = {i}\n" for i in range(20)),
            })
            _git(repo, "checkout", "-b", "feat/cleanup")
            (repo / "legacy/huge.py").unlink()
            (repo / "legacy/extra.py").unlink()
            (repo / "app.py").write_text("value = 2\n", encoding="utf-8")
            _git(repo, "mv", "old_name.py", "new_name.py")
            (repo / "new_name.py").write_text("".join(f"keep_{i} = {i}\n" for i in range(19)) + "keep_19 = 99\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "remove legacy and update app")

            seen: list[preflight.PreflightLaneRequest] = []
            rc, report = _run(repo, runner=lambda req: seen.append(req) or {"verdict": "pass", "findings": []})
            self.assertEqual((rc, report["verdict"]), (0, "pass"))
            self.assertEqual(report["diff_summary"]["omitted_deleted_files"], 2)
            self.assertEqual(report["diff_summary"]["omitted_deleted_lines"], 3201)
            self.assertLessEqual(report["diff_summary"]["diff_bytes"], preflight.MAX_PROMPT_DIFF_BYTES)
            self.assertIsNone(report["pr_budget"]["diff_bytes"])
            self.assertIs(report["pr_budget"]["diff_bytes_evaluated"], False)

            diff_text = seen[0].diff_text
            self.assertIn("# Deleted-only files omitted from unified diff (2 file(s), 3201 line(s) removed; listed below):", diff_text)
            self.assertIn("# - legacy/extra.py (-1 line)", diff_text)
            self.assertIn("# - legacy/huge.py (-3200 lines)", diff_text)
            self.assertLess(diff_text.index("legacy/extra.py"), diff_text.index("legacy/huge.py"))
            self.assertNotIn("legacy_row_0", diff_text)
            self.assertIn("+value = 2", diff_text)
            self.assertIn("rename from old_name.py", diff_text)
            self.assertIn("rename to new_name.py", diff_text)
            self.assertIn("omitted 2 pure deleted file(s) (3201 line(s))", preflight.render_preflight_text(report))

            # Antigravity allows file-level line==1 citations on summarized deleted files,
            # while rejecting fabricated line numbers or unrelated unchanged files.
            rc_ok, ag_ok = _run(
                repo, lane="antigravity",
                runner=lambda _req: {"verdict": "blocked", "findings": [{"severity": "P1", "file": "legacy/huge.py", "line": 1, "title": "Dangling import"}]},
            )
            self.assertEqual((rc_ok, ag_ok["verdict"], ag_ok["findings"][0]["file"]), (1, "blocked", "legacy/huge.py"))
            for bad_finding in (
                {"severity": "P1", "file": "legacy/huge.py", "line": 42, "title": "Nonexistent line"},
                {"severity": "P1", "file": "unchanged.py", "line": 1, "title": "Bogus"},
            ):
                rc_bad, ag_bad = _run(repo, lane="antigravity", runner=lambda _req, f=bad_finding: {"verdict": "blocked", "findings": [f]})
                self.assertEqual((rc_bad, ag_bad["error_code"]), (2, "INVALID_RUNNER_OUTPUT"))

    def test_oversized_modified_content_still_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp), {"tiny.py": "old = 1\n", "app.py": "start = 1\n"})
            _git(repo, "checkout", "-b", "feat/huge-mod")
            (repo / "tiny.py").unlink()
            (repo / "app.py").write_text(("y" * 100 + "\n") * 3000, encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "oversized modified file alongside small deletion")

            called: list[str] = []
            rc, payload = _run(repo, runner=lambda req: called.append(req.lane) or {"verdict": "pass", "findings": []})
            self.assertEqual((rc, payload["error_code"], called), (2, "DIFF_TOO_LARGE", []))
            self.assertIn(str(preflight.MAX_PROMPT_DIFF_BYTES), payload["message"])

    def test_deleted_symlink_and_malformed_numstat_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp), {
                "huge.py": "".join(f"line_{i} = {'z' * 70}\n" for i in range(3200)),
                "app.py": "a = 1\n",
            })
            (repo / "sym.py").symlink_to("app.py")
            _git(repo, "add", "sym.py")
            _git(repo, "commit", "-m", "add symlink")
            _git(repo, "checkout", "-b", "feat/del-symlink")
            (repo / "huge.py").unlink()
            (repo / "sym.py").unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "delete regular file and symlink")

            with self.assertRaises(preflight.PreflightError) as ctx:
                preflight.collect_local_diff(repo, "main")
            self.assertEqual(ctx.exception.code, "DIFF_TOO_LARGE")

        for bad in (
            b"",
            b":100644 000000 aaaa 0000 D\x00a.py\x000\t10\ta.py",
            b":120000 000000 aaaa 0000 D\x00link.py\x000\t1\tlink.py\x00",
            b":160000 000000 aaaa 0000 D\x00vendor/sub\x000\t1\tvendor/sub\x00",
            b":100644 000000 aaaa 0000 D\x00bad/\tctrl.py\x000\t1\tbad/\tctrl.py\x00",
            b":100644 000000 aaaa 0000 D\x00bad/\xff.py\x000\t1\tbad/\xff.py\x00",
            b":100644 000000 aaaa 0000 D\x00a.py\x001\t10\ta.py\x00",
            b":100644 000000 aaaa 0000 D\x00a.py\x00:100644 000000 bbbb 0000 D\x00b.py\x000\t10\ta.py\x00",
            b":100644 000000 aaaa 0000 D\x00a.py\x00:100644 100644 bbbb cccc M\x00m.py\x000\t10\ta.py\x001\t1\twrong.py\x00",
        ):
            self.assertIsNone(preflight._extract_pure_deleted_regular_files_for_summary(bad)[0], msg=repr(bad))

        weird_ok = ":100644 000000 aaaa 0000 D\x00:weird name café.py\x000\t7\t:weird name café.py\x00".encode("utf-8")
        self.assertEqual(preflight._extract_pure_deleted_regular_files_for_summary(weird_ok), ({":weird name café.py": 7}, False))

    def test_pure_deletion_all_files_and_omission_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp), {
                "b_huge.py": "".join(f"b_{i} = {'b' * 70}\n" for i in range(3200)),
                "a_huge.py": "".join(f"a_{i} = {'a' * 70}\n" for i in range(3200)),
                "old.bin": b"\x00\x01\x02\x03",
            })
            _git(repo, "checkout", "-b", "feat/delete-text-only")
            (repo / "a_huge.py").unlink()
            (repo / "b_huge.py").unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "delete all text files")

            diff = preflight.collect_local_diff(repo, "main")
            self.assertEqual((diff.omitted_deleted_files, diff.omitted_deleted_lines, diff.omitted_deleted_binary_files), (2, 6400, 0))
            self.assertLess(diff.diff_text.index("# - a_huge.py (-3200 lines)"), diff.diff_text.index("# - b_huge.py (-3200 lines)"))
            self.assertNotIn("diff --git ", diff.diff_text)
            self.assertEqual(_run(repo)[0], 0)

            with mock.patch.object(preflight, "MAX_PROMPT_DIFF_BYTES", 40):
                with self.assertRaises(preflight.PreflightError) as ctx:
                    preflight.collect_local_diff(repo, "main")
            self.assertEqual(ctx.exception.code, "DIFF_TOO_LARGE")

            # Binary deletion preserves insufficient_context before-image guard even when summarized.
            (repo / "old.bin").unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "also delete binary file")
            bin_diff = preflight.collect_local_diff(repo, "main")
            self.assertEqual((bin_diff.omitted_deleted_files, bin_diff.omitted_deleted_binary_files), (3, 1))
            self.assertIn("# - old.bin (binary)", bin_diff.diff_text)
            rc_bin, rep_bin = _run(repo)
            self.assertEqual((rc_bin, rep_bin["verdict"], rep_bin["status"]), (1, "blocked", "insufficient_context"))

            # Oversized deletion (>200 KiB) cannot hide omitted before-image in a modified `-diff` file.
            _git(repo, "checkout", "-b", "feat/hidden-mod", "main")
            (repo / "a_huge.py").unlink()
            (repo / ".gitattributes").write_text("b_huge.py -diff\n", encoding="utf-8")
            (repo / "b_huge.py").write_text("hidden_secret = 1\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "huge deletion plus -diff modification")
            rc_h, rep_h = _run(repo)
            self.assertEqual((rc_h, rep_h["diff_summary"]["omitted_deleted_files"], rep_h["verdict"], rep_h["status"]), (1, 1, "blocked", "insufficient_context"))


if __name__ == "__main__":
    unittest.main()
