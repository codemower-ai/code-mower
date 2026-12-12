"""Unit tests for `code-mower companion init` scaffolder and drift checker (#1251)."""

from __future__ import annotations

import io
import json
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import cli, companion

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class CompanionInitTests(unittest.TestCase):
    def test_scaffolds_devin_and_grok_from_canonical_templates_and_idempotent(self) -> None:
        for vendor, src_rel, default_out, builder, label, expected_heading in (
            ("devin-bot", "integrations/devin-bot/playbook.md", ".code-mower/companions/devin-bot.md", "devin", "builder:devin", "# Code Mower Devin Playbook"),
            ("grok-bot", "integrations/grok-bot/instructions.md", ".code-mower/companions/grok-bot.md", "grok", "builder:grok-bot", "# Code Mower Grok Bot Instructions"),
        ):
            with self.subTest(vendor=vendor), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                (repo / "code-mower.yml").write_text("version: 1\nrepositories:\n  - slug: acme/widgets\n    default_branch: trunk\n", encoding="utf-8")
                unrelated = repo / "README.md"
                unrelated.write_text("# Unrelated\n", encoding="utf-8")

                code, out, err = _run_cli(["companion", "init", "--vendor", vendor, "--repo-root", str(repo), "--json"])
                self.assertEqual((code, err), (0, ""))
                payload = json.loads(out)
                self.assertEqual(
                    (payload["schema"], payload["vendor"], payload["builder"], payload["builder_label"], payload["repo_slug"], payload["repo_slug_source"], payload["default_branch"], payload["source_template"], payload["output_path"], payload["status"], payload["changed"], payload["ok"]),
                    (companion.COMPANION_INIT_SCHEMA, vendor, builder, label, "acme/widgets", "code-mower.yml", "trunk", src_rel, default_out, "created", True, True),
                )
                target = repo / default_out
                rendered = target.read_text(encoding="utf-8")
                canonical = (REPO_ROOT / src_rel).read_text(encoding="utf-8")
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
                self.assertTrue(rendered.startswith(companion.GENERATED_MARKER_PREFIX))
                self.assertIn(expected_heading, rendered)
                self.assertIn("gh api repos/acme/widgets", rendered)
                self.assertIn("--repo acme/widgets", rendered)
                self.assertIn("origin/trunk", rendered)
                self.assertNotIn("repos/owner/repo", rendered)
                self.assertIn(canonical.splitlines()[-1], rendered)
                self.assertEqual(unrelated.read_text(encoding="utf-8"), "# Unrelated\n")

                code2, out2, _ = _run_cli(["companion", "init", "--vendor", vendor, "--repo-root", str(repo), "--json"])
                self.assertEqual(code2, 0)
                payload2 = json.loads(out2)
                self.assertEqual((payload2["status"], payload2["changed"], payload2["ok"], payload2["content_sha256"]), ("unchanged", False, True, payload2["existing_sha256"]))

    def test_check_mode_missing_up_to_date_and_drifted_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            code, out, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--check", "--json"])
            self.assertEqual(code, 1)
            self.assertEqual((json.loads(out)["mode"], json.loads(out)["status"], json.loads(out)["ok"], (repo / ".code-mower").exists()), ("check", "missing", False, False))

            self.assertEqual(_run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo)])[0], 0)
            code_ok, out_ok, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--check", "--json"])
            self.assertEqual((code_ok, json.loads(out_ok)["status"]), (0, "unchanged"))

            target = repo / ".code-mower/companions/devin-bot.md"
            target.write_text(target.read_text(encoding="utf-8") + "\n# local drift\n", encoding="utf-8")
            code_d, out_d, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--check", "--json"])
            self.assertEqual((code_d, json.loads(out_d)["status"], json.loads(out_d)["ok"]), (1, "drifted", False))
            self.assertIn("# local drift", target.read_text(encoding="utf-8"))

            code_u, out_u, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--json"])
            self.assertEqual((code_u, json.loads(out_u)["status"]), (0, "updated"))
            self.assertNotIn("# local drift", target.read_text(encoding="utf-8"))

    def test_unmanaged_and_cross_vendor_conflicts_require_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            target = repo / "docs/custom-grok.md"
            target.parent.mkdir(parents=True)
            target.write_text("# Hand-written notes\n", encoding="utf-8")
            code, out, _ = _run_cli(["companion", "init", "--vendor", "grok-bot", "--repo-root", str(repo), "--out", "docs/custom-grok.md", "--json"])
            self.assertEqual((code, json.loads(out)["status"], target.read_text(encoding="utf-8")), (1, "conflict", "# Hand-written notes\n"))

            code_f, out_f, _ = _run_cli(["companion", "init", "--vendor", "grok-bot", "--repo-root", str(repo), "--out", "docs/custom-grok.md", "--force", "--json"])
            self.assertEqual((code_f, json.loads(out_f)["status"]), (0, "updated"))
            self.assertTrue(target.read_text(encoding="utf-8").startswith(companion.GENERATED_MARKER_PREFIX))

            # Cross-vendor write to the same target without --force must also refuse.
            code_x, out_x, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--out", "docs/custom-grok.md", "--json"])
            self.assertEqual((code_x, json.loads(out_x)["status"]), (1, "conflict"))

    def test_repo_slug_auto_detection_git_remote_and_safe_fallback(self) -> None:
        for url, expected in (
            ("https://github.com/octo-org/demo-repo.git", "octo-org/demo-repo"),
            ("https://token@github.com/octo-org/demo-repo/", "octo-org/demo-repo"),
            ("git@github.com:octo-org/demo-repo.git", "octo-org/demo-repo"),
            ("ssh://git@github.com:22/octo-org/demo-repo.git", "octo-org/demo-repo"),
            ("https://gitlab.example/a/b/c.git", None),
            ("https://gitlab.example/octo-org/demo-repo.git", None),
            ("git@gitlab.example:octo-org/demo-repo.git", None),
            ("/local/bare.git", None),
            ("https://[bad/owner/repo.git", None),
            ("https://github.com:notaport/owner/repo.git", None),
        ):
            self.assertEqual(companion.parse_git_remote_slug(url), expected, url)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:demo-org/service.git"], check=True)
            self.assertEqual(companion.detect_repo_metadata(repo)[:2], ("demo-org/service", "git-remote"))
            # Multi-repo config selects the entry matching origin instead of entry 0.
            (repo / "code-mower.yml").write_text("version: 1\nrepositories:\n  - slug: other/first\n    default_branch: main\n  - slug: demo-org/service\n    default_branch: release\n", encoding="utf-8")
            self.assertEqual(companion.detect_repo_metadata(repo), ("demo-org/service", "code-mower.yml", "release"))
        with tempfile.TemporaryDirectory() as tmp:
            # Multi-repo config with no matching remote falls back safely instead of picking entry 0.
            repo = Path(tmp)
            (repo / "code-mower.yml").write_text("version: 1\nrepositories:\n  - slug: other/first\n    default_branch: main\n  - slug: other/second\n    default_branch: dev\n", encoding="utf-8")
            self.assertEqual(companion.detect_repo_metadata(repo), ("owner/repo", "default", None))

    def test_path_traversal_and_symlink_escape_are_rejected_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside_tmp:
            repo, outside = Path(tmp), Path(outside_tmp)
            for bad_out in ("../escape.md", "sub/../../escape.md", str(outside / "escape.md"), ".", ""):
                code, out, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--out", bad_out, "--json"])
                self.assertEqual((code, json.loads(out)["ok"]), (2, False), f"expected failure for --out {bad_out!r}")

            code, out, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--out", str(repo / "custom/devin.md"), "--json"])
            self.assertEqual((code, json.loads(out)["status"]), (0, "created"))
            self.assertTrue((repo / "custom/devin.md").is_file())

            (repo / "linked").symlink_to(outside)
            code_l, out_l, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--out", "linked/devin.md", "--json"])
            self.assertEqual((code_l, json.loads(out_l)["error_code"], (outside / "devin.md").exists()), (2, "SYMLINK_NOT_ALLOWED", False))

            secret_file = outside / "target.md"
            secret_file.write_text("untouched\n", encoding="utf-8")
            (repo / ".code-mower/companions").mkdir(parents=True)
            (repo / ".code-mower/companions/devin-bot.md").symlink_to(secret_file)
            code_f, out_f, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", str(repo), "--json"])
            self.assertEqual((code_f, json.loads(out_f)["error_code"], secret_file.read_text(encoding="utf-8")), (2, "SYMLINK_NOT_ALLOWED", "untouched\n"))

    def test_wheel_data_files_fallback_and_cli_wiring(self) -> None:
        self.assertIn("companion", cli.COMMAND_HANDLERS)
        self.assertTrue(cli.COMMAND_DESCRIPTIONS.get("companion"))
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            packaged = data_dir / "share/code-mower/integrations/devin-bot/playbook.md"
            packaged.parent.mkdir(parents=True)
            packaged.write_text("# Packaged Playbook\n", encoding="utf-8")
            fake_mod = Path(tmp) / "site-packages/code_mower/companion.py"
            with mock.patch.object(companion, "__file__", str(fake_mod)), mock.patch.object(companion.sysconfig, "get_path", return_value=str(data_dir)):
                self.assertEqual(companion.resolve_template_path("devin-bot"), packaged)
            code, out, _ = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", tmp, "--check", "--force", "--json"])
            self.assertEqual((code, json.loads(out)["error_code"]), (2, "INVALID_ARGS"))

    def test_mkdir_oserror_returns_structured_error_and_packaging_ships_templates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(Path, "mkdir", side_effect=PermissionError("read-only")):
                code, out, err = _run_cli(["companion", "init", "--vendor", "devin-bot", "--repo-root", tmp, "--json"])
            self.assertEqual((code, err), (2, ""))
            self.assertEqual((json.loads(out)["ok"], json.loads(out)["error_code"]), (False, "FS_ERROR"))
        for dockerfile in ("docker/gate.Dockerfile", "docker/runtime.Dockerfile"):
            self.assertIn("COPY integrations ./integrations", (REPO_ROOT / dockerfile).read_text(encoding="utf-8"))
        manifest = json.loads((REPO_ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8"))
        targets = {entry["target"] for entry in manifest["files_written"]}
        self.assertTrue({"integrations/devin-bot/playbook.md", "integrations/grok-bot/instructions.md"} <= targets)


if __name__ == "__main__":
    unittest.main()
