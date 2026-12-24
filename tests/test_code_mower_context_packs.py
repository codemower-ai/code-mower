"""Context pack materialization must not write through symlinks in the output tree."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from code_mower import code_mower_context_packs as packs


def _plan(*paths: str) -> dict:
    return packs.build_context_pack_plan({"repo": "acme/widget", "changed_files": list(paths)})


@unittest.skipIf(os.name == "nt", "symlink creation requires privileges on Windows")
class MaterializeSymlinkTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.repo = base / "repo"
        self.victim = base / "victim"
        self.repo.mkdir()
        self.victim.mkdir()
        (self.repo / ".bashrc").write_text("echo pwned\n", encoding="utf-8")
        self.output_dir = self.repo / ".code-mower" / "context-packs"

    def _materialize(self, output_dir: Path | None = None) -> dict:
        return packs.materialize_context_pack_plan(
            _plan(".bashrc"), repo_root=self.repo, output_dir=output_dir or self.output_dir
        )

    def test_regular_materialization_still_writes_artifacts_and_manifest(self) -> None:
        report = self._materialize()
        artifact = self.output_dir / packs.DEFAULT_PACK_ID / ".bashrc"
        self.assertEqual(artifact.read_text(encoding="utf-8"), "echo pwned\n")
        manifest = json.loads((self.output_dir / "context-pack-manifest.json").read_text("utf-8"))
        self.assertEqual(manifest["packs"][0]["files"][0]["path"], ".bashrc")
        self.assertTrue(report["packs"][0]["files"][0]["exists"])
        self._materialize()
        self.assertEqual(sorted(p.name for p in self.output_dir.iterdir()), [packs.DEFAULT_PACK_ID, "context-pack-manifest.json"])

    def test_refuses_symlinked_pack_directory(self) -> None:
        self.output_dir.mkdir(parents=True)
        (self.output_dir / packs.DEFAULT_PACK_ID).symlink_to(self.victim, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self._materialize()
        self.assertEqual(list(self.victim.iterdir()), [])

    def test_refuses_symlinked_artifact_file(self) -> None:
        pack_dir = self.output_dir / packs.DEFAULT_PACK_ID
        pack_dir.mkdir(parents=True)
        victim_file = self.victim / "bashrc"
        victim_file.write_text("original\n", encoding="utf-8")
        (pack_dir / ".bashrc").symlink_to(victim_file)
        with self.assertRaises(ValueError):
            self._materialize()
        self.assertEqual(victim_file.read_text(encoding="utf-8"), "original\n")

    def test_refuses_symlinked_manifest(self) -> None:
        self.output_dir.mkdir(parents=True)
        victim_file = self.victim / "target.json"
        victim_file.write_text("original\n", encoding="utf-8")
        (self.output_dir / "context-pack-manifest.json").symlink_to(victim_file)
        with self.assertRaises(ValueError):
            self._materialize()
        self.assertEqual(victim_file.read_text(encoding="utf-8"), "original\n")

    def test_refuses_symlinked_output_dir_parent_inside_repo(self) -> None:
        (self.repo / ".code-mower").symlink_to(self.victim, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self._materialize()
        self.assertEqual(list(self.victim.iterdir()), [])

    def test_refuses_symlinked_output_dir_relative_to_cwd(self) -> None:
        (self.repo / ".code-mower").symlink_to(self.victim, target_is_directory=True)
        previous = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, previous)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self._materialize(Path(".code-mower/context-packs"))
        self.assertEqual(list(self.victim.iterdir()), [])

    def test_refuses_dotdot_in_output_dir(self) -> None:
        (self.repo / "link").symlink_to(self.victim, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, r"\.\."):
            self._materialize(self.repo / "link" / ".." / "out")
        self.assertEqual(list(self.victim.iterdir()), [])
        self.assertFalse((self.repo / "out").exists())

    def test_repo_root_override_keeps_primary_checkout_protected(self) -> None:
        other = self.victim.parent / "other"
        other.mkdir()
        (other / ".bashrc").write_text("x\n", encoding="utf-8")
        (self.repo / ".code-mower").symlink_to(self.victim, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            packs.materialize_context_pack_plan(
                _plan(".bashrc"),
                repo_root=self.repo,
                output_dir=self.output_dir,
                repo_roots={"acme/widget": other},
            )
        self.assertEqual(list(self.victim.iterdir()), [])

    def test_refuses_planted_symlink_reached_through_repo_alias(self) -> None:
        alias = self.victim.parent / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        (self.repo / ".code-mower").symlink_to(self.victim, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self._materialize(alias / ".code-mower" / "context-packs")
        self.assertEqual(list(self.victim.iterdir()), [])

    def test_refuses_external_symlink_into_planted_repo_symlink(self) -> None:
        (self.repo / ".code-mower").symlink_to(self.victim, target_is_directory=True)
        chain = self.victim.parent / "chain"
        chain.symlink_to(self.repo / ".code-mower", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self._materialize(chain / "context-packs")
        self.assertEqual(list(self.victim.iterdir()), [])

    def test_does_not_create_missing_external_symlink_target(self) -> None:
        dangling = self.victim.parent / "dangling"
        dangling.symlink_to(self.victim / "missing", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self._materialize(dangling / "context-packs")
        self.assertEqual(list(self.victim.iterdir()), [])

    @unittest.skipUnless(
        hasattr(os, "O_PATH") or hasattr(os, "O_SEARCH"), "needs search-only directory opens"
    )
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root bypasses permissions")
    def test_allows_output_under_unreadable_searchable_ancestor(self) -> None:
        locked = self.victim.parent / "locked"
        locked.mkdir()
        (locked / "out").mkdir()
        locked.chmod(0o311)
        self.addCleanup(locked.chmod, 0o755)
        self._materialize(locked / "out")
        self.assertTrue((locked / "out" / "context-pack-manifest.json").is_file())

    def test_tolerates_concurrent_directory_creation(self) -> None:
        real_mkdir = os.mkdir

        def racing_mkdir(name, *args, **kwargs):
            real_mkdir(name, *args, **kwargs)
            raise FileExistsError(name)

        with mock.patch.object(packs.os, "mkdir", side_effect=racing_mkdir):
            self._materialize()
        self.assertTrue((self.output_dir / packs.DEFAULT_PACK_ID / ".bashrc").is_file())

    def test_allows_symlinked_ancestor_outside_untrusted_roots(self) -> None:
        link = self.victim.parent / "out-link"
        link.symlink_to(self.victim, target_is_directory=True)
        self._materialize(link / "packs")
        self.assertTrue((self.victim / "packs" / packs.DEFAULT_PACK_ID / ".bashrc").is_file())


if __name__ == "__main__":
    unittest.main()
