import io
import json
import os
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import cli, init, policy_spec


class OnboardingCliTests(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.outside = parent / "outside.yml"
        self.outside.write_text("untouched")
        (parent / "repo").mkdir()
        self.enterContext(chdir(parent / "repo"))
        self.policy = Path(policy_spec.POLICY_SPEC_PATH)
        self.security_md = Path("docs/SECURITY.md")
        self.workflows = Path(".github/workflows")

    def invoke(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main([*args, "--json"]), code, err.getvalue() or out.getvalue())
        return err.getvalue() if code and args[0] == "init" else json.loads(out.getvalue())

    def test_v2_policy_only(self):
        result = self.invoke("init", "--v2", "--preset", "team", "--apply")
        self.assertEqual(result["written_files"], [str(self.policy), str(self.security_md)])
        self.assertEqual(result["security_md_status"], "written")
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "team")
        self.assertLessEqual(len(self.policy.read_text().splitlines()), 18)
        self.assertCountEqual([p for p in Path().rglob("*") if p.is_file()], [self.policy, self.security_md])
        self.policy.write_text("custom policy")
        self.assertIn("refusing to overwrite", self.invoke("init", "--v2", "--apply", code=1))
        self.invoke("init", "--v2", "--apply", "--output-dir", ".code-mower.generated")
        self.assertTrue((Path(".code-mower.generated") / self.policy).is_file())
        self.assertEqual(self.policy.read_text(), "custom policy")

    def test_preview_without_config(self):
        result = self.invoke("init", "--v2", "--dry-run")
        self.assertEqual((result["preset"], result["workflow_mode"]), ("team", "zero_workflow"))
        for key in ("workflows_to_write", "workflows_to_prune", "written_files"):
            self.assertEqual(result[key], [])
        self.assertTrue(result["next_steps"])
        self.assertEqual(self.invoke("init", "--zero-workflow"), result)
        self.assertEqual(list(Path().iterdir()), [])

    def test_refuses_symlinks_and_conflicting_modes(self):
        self.policy.parent.mkdir()
        self.policy.symlink_to(self.outside)
        Path("link").symlink_to(self.outside.parent, target_is_directory=True)
        for extra, message in (([], "symlink"), (["--dry-run"], "choose either"), (["--output-dir", "link/sub"], "symlink")):
            self.assertIn(message, self.invoke("init", "--v2", "--apply", *extra, code=1))
        self.assertTrue(self.policy.is_symlink())
        self.assertEqual(self.outside.read_text(), "untouched")

    def test_preset_defaults_to_zero_workflow_and_rejects_legacy_flags(self):
        result = self.invoke("init", "--preset", "solo", "--apply")
        self.assertEqual(result["workflow_mode"], "zero_workflow")
        self.assertEqual(result["written_files"], [str(self.policy), str(self.security_md)])
        self.assertEqual(result["security_md_status"], "written")
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "solo")
        self.assertFalse((self.workflows / "code-mower.yml").exists())
        for removed_flag in ("--legacy-v1", "--easy", "--thin", "--builders"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                cli.main(["init", removed_flag])
            self.assertEqual(raised.exception.code, 2)

    def test_init_rolls_back_new_files_and_directories(self):
        output = Path("existing/new/nested")
        Path("existing").mkdir()
        with mock.patch.object(policy_spec, "render_policy_yml", return_value="\ud800"):
            error = self.invoke("init", "--preset", "team", "--apply", "--output-dir", str(output), code=1)
        self.assertIn("encode", error)
        self.assertEqual(list(Path("existing").iterdir()), [])

    def test_init_exclusive_open_preserves_concurrent_file(self):
        real_open = os.open

        def race(dest, flags, mode=0o777, **kwargs):
            if dest == self.policy.absolute():
                self.assertEqual(mode, 0o644)
                if hasattr(os, "O_NOFOLLOW"):
                    self.assertTrue(flags & os.O_NOFOLLOW)
                self.policy.write_text("concurrent writer")
            return real_open(dest, flags, mode, **kwargs)

        with mock.patch.object(os, "open", side_effect=race):
            self.invoke("init", "--preset", "team", "--apply", code=1)
        self.assertEqual(self.policy.read_text(), "concurrent writer")

    def test_v4_upgrade_dry_run_guidance_and_removed_legacy_flags(self):
        report = self.invoke("upgrade", "--dry-run", code=0)
        self.assertEqual((report["mode"], report["status"]), ("dry-run", "ok"))
        self.assertIn(".code-mower/policy.yml", report["message"])
        for removed_flag in ("--to-zero-workflow", "--keep-local-cli-audits", "--pin-only", "--sync-builder-identity"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                cli.main(["upgrade", removed_flag])
            self.assertEqual(raised.exception.code, 2)

    def test_bare_init_defaults_to_v2_policy_in_clean_repo(self):
        with mock.patch("sys.stdin.isatty", return_value=False), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["init"]), 0, err.getvalue())
        self.assertIn("Code Mower init (dry-run)  preset=team  workflow_mode=zero_workflow", out.getvalue())
        self.assertIn("code-mower replay --last 5", out.getvalue())
        self.assertIn("code-mower smoke", out.getvalue())
        self.assertEqual(list(Path().iterdir()), [])

        bare = self.invoke("init")
        self.assertEqual(bare["schema"], "code_mower.initV2.v1")
        self.assertEqual((bare["mode"], bare["preset"], bare["workflow_mode"]), ("dry-run", "team", "zero_workflow"))
        self.assertEqual(bare["written_files"], [])
        self.assertEqual(self.invoke("init", "--dry-run"), bare)
        self.assertEqual(self.invoke("init", "--v2"), bare)
        self.assertEqual(self.invoke("init", "--zero-workflow"), bare)

        with redirect_stdout(io.StringIO()) as direct_out, redirect_stderr(io.StringIO()) as direct_err:
            self.assertEqual(init.main(["--json"]), 0, direct_err.getvalue())
        self.assertEqual(json.loads(direct_out.getvalue()), bare)

        applied = self.invoke("init", "--apply")
        self.assertEqual((applied["mode"], applied["workflow_mode"]), ("apply", "zero_workflow"))
        self.assertEqual(applied["written_files"], [str(self.policy), str(self.security_md)])
        self.assertEqual(applied["security_md_status"], "written")
        self.assertCountEqual([p for p in Path().rglob("*") if p.is_file()], [self.policy, self.security_md])
        self.assertEqual(policy_spec.load_policy_spec(self.policy).preset, "team")
        self.assertIn("Run code-mower smoke", applied["next_steps"])
        self.assertIn("choose either", self.invoke("init", "--dry-run", "--apply", code=1))

    def test_help_text_leads_with_cold_adopter_flow(self):
        with redirect_stdout(io.StringIO()) as top_help:
            self.assertEqual(cli.main(["--help"]), 0)
        for snippet in (
            "code-mower replay --last 5",
            "sends local commit diffs to configured reviewer CLIs",
            "code-mower init --apply",
            "code-mower smoke",
        ):
            self.assertIn(snippet, top_help.getvalue())

        with redirect_stdout(io.StringIO()) as init_help, self.assertRaises(SystemExit) as raised:
            cli.main(["init", "--help"])
        self.assertEqual(raised.exception.code, 0)
        normalized_init_help = " ".join(init_help.getvalue().split())
        for snippet in (
            "code-mower replay --last 5",
            "sends local commit diffs to configured reviewer CLIs",
            "code-mower init --apply",
            "code-mower smoke",
        ):
            self.assertIn(snippet, normalized_init_help)
        self.assertNotIn("--legacy-v1", normalized_init_help)
