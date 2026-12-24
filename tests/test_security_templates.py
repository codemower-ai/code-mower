"""Tests for tier-appropriate `docs/SECURITY.md` templates and `code-mower init` scaffolding."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import cli, onboarding_v2, policy_spec, security_templates

REQUIRED_SECTIONS = (
    "## 1. Assets To Protect",
    "## 2. Untrusted Inputs",
    "## 3. Trusted Actors & Boundaries",
    "## 4. Explicit Non-Goals (Do Not File Blocking Findings For These)",
)


class SecurityTemplateTests(unittest.TestCase):
    def test_all_three_presets_render_bounded_utf8_with_four_sections(self) -> None:
        for preset, expected_tier in (("solo", "Tier 1"), ("team", "Tier 2"), ("regulated", "Tier 3")):
            with self.subTest(preset=preset):
                rendered = security_templates.render_security_threat_model(preset, repo_slug="acme/widgets")
                encoded = rendered.encode("utf-8")
                self.assertLessEqual(len(encoded), 4096)
                self.assertLessEqual(len(encoded), security_templates.MAX_SECURITY_THREAT_MODEL_BYTES)
                self.assertTrue(rendered.startswith("# Security Threat Model (`acme/widgets`)\n"))
                self.assertIn(expected_tier, rendered)
                self.assertIn("## Vulnerability Reporting", rendered)
                self.assertIn("private reporting channel", rendered)
                self.assertNotIn("add a root `SECURITY.md`", rendered)
                for section in REQUIRED_SECTIONS:
                    self.assertIn(section, rendered)
        with_root = security_templates.render_security_threat_model("team", has_root_security_policy=True)
        self.assertIn("`SECURITY.md`", with_root)
        self.assertNotIn("## Vulnerability Reporting", with_root)

    def test_preset_validation_and_repo_slug_sanitization(self) -> None:
        self.assertEqual(
            security_templates.render_security_threat_model("SOLO"),
            security_templates.render_security_threat_model("solo"),
        )
        for bad_preset in ("", "unknown", "enterprise", None, 123):
            with self.subTest(bad_preset=bad_preset), self.assertRaises(ValueError):
                security_templates.render_security_threat_model(bad_preset)  # type: ignore[arg-type]

        unsafe_slugs = (
            None, "", "   ", "acme/widgets\n## Injected", "acme/widgets\r\nfoo",
            "acme/`rm -rf`", "[evil](https://example.test)/repo", "../etc/passwd", "acme/..", "a/b/c", "a" * 40 + "/repo",
        )
        for unsafe_slug in unsafe_slugs:
            with self.subTest(unsafe_slug=unsafe_slug):
                rendered = security_templates.render_security_threat_model("team", repo_slug=unsafe_slug)
                self.assertTrue(rendered.startswith("# Security Threat Model\n"))
                self.assertNotIn("Injected", rendered)
                self.assertNotIn("example.test", rendered)
        self.assertEqual(security_templates.sanitize_repo_slug("  acme/.github  "), "acme/.github")

    def test_enforces_8kb_cap_fail_closed(self) -> None:
        oversized = {"solo": "x" * (security_templates.MAX_SECURITY_THREAT_MODEL_BYTES + 1)}
        with mock.patch.object(security_templates, "_TEMPLATE_BODIES", oversized):
            with self.assertRaisesRegex(ValueError, "8192"):
                security_templates.render_security_threat_model("solo")


class InitSecurityScaffoldingTests(unittest.TestCase):
    def setUp(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.outside_dir = parent / "outside_dir"
        self.outside_dir.mkdir()
        self.outside_file = parent / "outside.md"
        self.outside_file.write_text("do-not-touch", encoding="utf-8")
        self.repo = parent / "repo"
        self.repo.mkdir()
        self.enterContext(chdir(self.repo))
        self.policy = Path(policy_spec.POLICY_SPEC_PATH)
        self.security_md = Path(security_templates.SECURITY_THREAT_MODEL_PATH)

    def _invoke(self, *args: str, code: int = 0) -> tuple[str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin.isatty", return_value=False), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(list(args)), code, err.getvalue() or out.getvalue())
        return out.getvalue(), err.getvalue()

    def test_preview_shows_security_md_without_writing_and_apply_writes_both(self) -> None:
        out_txt, _ = self._invoke("init", "--preset", "regulated", "--dry-run")
        self.assertIn("Preview docs/SECURITY.md", out_txt)
        self.assertFalse(self.policy.exists())
        self.assertFalse(self.security_md.exists())

        out_json, _ = self._invoke("init", "--preset", "regulated", "--dry-run", "--json")
        preview = json.loads(out_json)
        self.assertEqual(preview["security_md_status"], "planned")
        self.assertEqual(preview["security_md_path"], "docs/SECURITY.md")
        self.assertIn("Tier 3", preview["security_md_content"])
        self.assertEqual(preview["written_files"], [])
        self.assertFalse(preview["environment"]["has_security_md"])

        applied_json, _ = self._invoke("init", "--preset", "regulated", "--apply", "--json")
        applied = json.loads(applied_json)
        self.assertEqual(applied["security_md_status"], "written")
        self.assertEqual(applied["written_files"], [str(self.policy), str(self.security_md)])
        self.assertTrue(self.policy.is_file())
        self.assertTrue(self.security_md.is_file())
        umask = os.umask(0o022)
        os.umask(umask)
        self.assertEqual(stat.S_IMODE(self.security_md.stat().st_mode), 0o644 & ~umask)
        self.assertIn("Tier 3", self.security_md.read_text(encoding="utf-8"))
        review_idx = next(i for i, step in enumerate(applied["next_steps"]) if "Vulnerability Reporting" in step)
        commit_idx = next(i for i, step in enumerate(applied["next_steps"]) if step.startswith("Commit "))
        self.assertLess(review_idx, commit_idx)
        self.assertIn("delete the generated docs/SECURITY.md before committing", applied["next_steps"][review_idx])
        self.assertNotIn("rerun with --no-security-md", applied["next_steps"][review_idx])

    def test_existing_security_md_is_preserved_and_no_security_md_flag_skips(self) -> None:
        self.security_md.parent.mkdir()
        self.security_md.write_text("# Custom Threat Model\n", encoding="utf-8")

        preview = json.loads(self._invoke("init", "--dry-run", "--json")[0])
        self.assertTrue(preview["environment"]["has_security_md"])
        self.assertEqual(preview["security_md_status"], "exists")
        self.assertEqual(preview["security_md_content"], "")

        applied = json.loads(self._invoke("init", "--apply", "--json")[0])
        self.assertEqual(applied["security_md_status"], "exists")
        self.assertEqual(applied["written_files"], [str(self.policy)])
        self.assertEqual(self.security_md.read_text(encoding="utf-8"), "# Custom Threat Model\n")

        # --no-security-md skips scaffolding in a fresh directory
        self.policy.unlink()
        self.security_md.unlink()
        self.security_md.parent.rmdir()
        skipped = json.loads(self._invoke("init", "--apply", "--no-security-md", "--json")[0])
        self.assertEqual(skipped["security_md_status"], "skipped")
        self.assertEqual(skipped["written_files"], [str(self.policy)])
        self.assertFalse(self.security_md.exists())

    def test_refuses_symlinks_on_docs_dir_and_security_md_fail_closed(self) -> None:
        # Symlink at docs/SECURITY.md
        self.security_md.parent.mkdir()
        self.security_md.symlink_to(self.outside_file)
        self.assertFalse(onboarding_v2.detect_repo_environment(self.repo).has_security_md)
        _, err = self._invoke("init", "--apply", code=1)
        self.assertIn("symlink", err)
        self.assertFalse(self.policy.exists())
        self.assertTrue(self.security_md.is_symlink())
        self.assertEqual(self.outside_file.read_text(encoding="utf-8"), "do-not-touch")

        # Symlink at docs/ directory
        self.security_md.unlink()
        self.security_md.parent.rmdir()
        Path("docs").symlink_to(self.outside_dir, target_is_directory=True)
        (self.outside_dir / "SECURITY.md").write_text("outside-security", encoding="utf-8")
        self.assertFalse(onboarding_v2.detect_repo_environment(self.repo).has_security_md)
        _, err2 = self._invoke("init", "--apply", code=1)
        self.assertIn("symlink", err2)
        self.assertFalse(self.policy.exists())
        self.assertEqual((self.outside_dir / "SECURITY.md").read_text(encoding="utf-8"), "outside-security")

    def test_rollback_cleans_up_policy_and_dirs_when_security_md_write_fails(self) -> None:
        real_open = os.open

        def fail_on_security_md(dest: Path, flags: int, mode: int = 0o777, **kwargs: object) -> int:
            if Path(dest) == self.security_md.resolve():
                self.assertEqual(mode, 0o644)
                self.assertTrue(flags & os.O_EXCL)
                if hasattr(os, "O_NOFOLLOW"):
                    self.assertTrue(flags & os.O_NOFOLLOW)
                raise FileExistsError("concurrent writer created docs/SECURITY.md")
            return real_open(dest, flags, mode, **kwargs)

        with mock.patch.object(os, "open", side_effect=fail_on_security_md):
            self._invoke("init", "--apply", code=1)
        self.assertEqual(list(self.repo.iterdir()), [])

    def test_output_dir_determines_security_md_existence_independently_of_repo_root(self) -> None:
        # Repo lacks docs/SECURITY.md, but output-dir already has a case variant -> preserve & omit from next_steps
        out_existing = Path("out_existing")
        (out_existing / "docs").mkdir(parents=True)
        (out_existing / "docs/security.md").write_text("# Preexisting in output dir\n", encoding="utf-8")
        res_existing = json.loads(self._invoke("init", "--apply", "--output-dir", str(out_existing), "--json")[0])
        self.assertEqual(res_existing["security_md_status"], "exists")
        self.assertEqual(res_existing["written_files"], [str(self.policy)])
        self.assertEqual(res_existing["next_steps"][1], "Commit .code-mower/policy.yml")
        self.assertEqual((out_existing / "docs/security.md").read_text(encoding="utf-8"), "# Preexisting in output dir\n")

        # Repo has docs/SECURITY.md, but fresh output-dir lacks one (and has lowercase .github/security.md)
        self.security_md.parent.mkdir()
        self.security_md.write_text("# Root Threat Model\n", encoding="utf-8")
        out_fresh = Path("out_fresh")
        (out_fresh / ".github").mkdir(parents=True)
        (out_fresh / ".github/security.md").write_text("# Top-level Policy\n", encoding="utf-8")
        res_fresh = json.loads(self._invoke("init", "--apply", "--output-dir", str(out_fresh), "--json")[0])
        self.assertEqual(res_fresh["security_md_status"], "written")
        self.assertEqual(res_fresh["written_files"], [str(self.policy), str(self.security_md)])
        self.assertTrue((out_fresh / self.security_md).is_file())
        self.assertFalse(any("Vulnerability Reporting" in step for step in res_fresh["next_steps"]))
        self.assertEqual(self.security_md.read_text(encoding="utf-8"), "# Root Threat Model\n")


if __name__ == "__main__":
    unittest.main()
