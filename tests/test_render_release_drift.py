"""Unit tests for strict active-doc version drift detection in scripts/render_release.py."""
from __future__ import annotations
import importlib.util, tempfile, unittest, yaml  # noqa: E401
from pathlib import Path
from code_mower import release_metadata
ROOT = Path(__file__).resolve().parents[1]; _SPEC = importlib.util.spec_from_file_location("render_release_drift_mod", ROOT / "scripts/render_release.py"); assert _SPEC and _SPEC.loader  # noqa: E702
render_release = importlib.util.module_from_spec(_SPEC); _SPEC.loader.exec_module(render_release)  # noqa: E702
class RenderReleaseActiveDocDriftTests(unittest.TestCase):
    def _make_repo(self, version: str = "2.3.0") -> Path:
        td = tempfile.TemporaryDirectory(); self.addCleanup(td.cleanup); repo = Path(td.name)  # noqa: E702
        (repo / "pyproject.toml").write_text(f'[project]\nname = "code-mower"\nversion = "{version}"\n', encoding="utf-8")
        docs = {"notes": "docs/v230-release-notes.md", "qualification": "docs/v230-qualification.md", "runbook": "docs/v230-release-runbook.md", "installation": "docs/install.md", "publication": "docs/pypi-release.md"}
        for rel in docs.values(): (repo / rel).parent.mkdir(parents=True, exist_ok=True); (repo / rel).write_text("synthetic\n", encoding="utf-8")  # noqa: E701, E702
        for rel in ("README.md", "docs/install.md", "docs/pypi-release.md"): (repo / rel).write_text(f"{render_release.START}\nplaceholder\n{render_release.END}\n", encoding="utf-8")  # noqa: E701
        (repo / release_metadata.MANIFEST_PATH).write_text(yaml.safe_dump({"schema": release_metadata.SCHEMA, "version": version, "previous_version": "2.2.0", "previous_wheel_sha256": "a" * 64, "tag": f"v{version}", "package_spec": f"code-mower=={version}", "stage": "stable", "python": {"minimum": "3.12", "tested": ["3.12"]}, "documents": docs, "required_modules": ["release_metadata.py"], "required_docs": list(docs.values()), "rehearsal_schema": "code_mower.release_rehearsal.v1"}, sort_keys=False), encoding="utf-8"); render_release.render(repo, check=False); return repo  # noqa: E702
    def test_current_repo_passes_active_doc_drift_check(self) -> None: self.assertEqual(render_release.render(ROOT, check=True), [])  # noqa: E701
    def test_stale_machine_pins_are_flagged_and_markers_fail_closed(self) -> None:
        repo = self._make_repo("2.3.0")
        (repo / "docs/guide.md").write_text(f"Install `code-mower==2.2.0`, `code.mower==2.2.0`, `code_mower[coworker]==2.3.0.post1`, `code-mower==2.3.0+local`, `codemower-ai/code-mower.git@v2.2.0`, https://github.com/codemower-ai/code-mower/blob/v2.2.0/docs/x.md, https://github.com/codemower-ai/code-mower/releases/tag/v2.2.0.\n{render_release.HIST_START}\nInstall `code-mower==1.4.2`.\n{render_release.HIST_END}\nAfter marker: `code-mower==2.2.0`.\n", encoding="utf-8")
        hits = render_release.find_active_doc_version_drift(repo, "2.3.0")
        self.assertEqual((len(hits), any("1.4.2" in h for h in hits), any("2.3.0+local" in h for h in hits), any("stale package-spec" in h for h in hits), any("stale git-pin" in h for h in hits), any("stale github-tag-url" in h for h in hits), any("guide.md:5: stale package-spec" in h for h in hits)), (8, False, True, True, True, True, True))
        with self.assertRaisesRegex(ValueError, "active-doc version drift detected"): render_release.render(repo, check=True)  # noqa: E701
        for bad_doc, want in ((f"{render_release.HIST_START}\n`code-mower==1.4.2`\n", "unclosed"), (f"{render_release.HIST_END}\n", "unmatched"), (f"{render_release.HIST_START}\n{render_release.HIST_START}\n", "nested")):
            (repo / "docs/guide.md").write_text(bad_doc, encoding="utf-8"); self.assertRaisesRegex(ValueError, want, render_release.find_active_doc_version_drift, repo, "2.3.0")  # noqa: E702
    def test_manifest_scope_current_pins_and_path_traversal_guard(self) -> None:
        repo = self._make_repo("2.3.0"); (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [{"path": "docs/install.md", "status": "canonical"}, {"path": "docs/supporting.md", "status": "supporting"}, {"path": "docs/frozen.md", "status": "frozen"}]}), encoding="utf-8")  # noqa: E702
        for rel in ("docs/supporting.md", "docs/frozen.md"): (repo / rel).write_text("Install `code-mower==1.4.0`.\n", encoding="utf-8")  # noqa: E701
        (repo / "docs/install.md").write_text((repo / "docs/install.md").read_text(encoding="utf-8") + "\nCurrent pin `code-mower==2.3.0`, `code-mower [dev]==2.3.0`, `codemower-ai/code-mower.git@v2.3.0`, `github.com/codemower-ai/code-mower@v2.3.0`, https://github.com/codemower-ai/code-mower/releases/tag/v2.3.0.\n", encoding="utf-8"); self.assertEqual((render_release.find_active_doc_version_drift(repo, "2.3.0"), render_release.render(repo, check=True)), ([], []))  # noqa: E702
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [{"path": "../outside.md", "status": "canonical"}]}), encoding="utf-8")
        self.assertRaisesRegex(ValueError, "escapes repository root", render_release.find_active_doc_version_drift, repo, "2.3.0")
    def test_spaced_extras_and_git_pins_without_dot_git_suffix(self) -> None:
        repo = self._make_repo("2.3.0")
        (repo / "docs/guide.md").write_text(
            "Install `code-mower [dev]==2.2.0`, `code-mower  [coworker, dev] == 2.2.0`, "
            "`github.com/codemower-ai/code-mower@v2.2.0`, `CodeMower-AI/Code-Mower@v2.2.0`, "
            "`other-codemower-ai/code-mower@v2.2.0`.\n",
            encoding="utf-8",
        )
        hits = render_release.find_active_doc_version_drift(repo, "2.3.0")
        self.assertEqual((len(hits), sum("stale package-spec" in h for h in hits), sum("stale git-pin" in h for h in hits)), (4, 2, 2))

    def test_render_bumps_all_active_doc_pin_shapes_and_is_idempotent(self) -> None:
        repo = self._make_repo("3.2.0")
        (repo / "README.md").write_bytes(
            f"{render_release.START}\r\nplaceholder\r\n{render_release.END}\r\n"
            "Guide: [`v3.2.0` guide](https://github.com/codemower-ai/code-mower/blob/v3.2.0/docs/try-in-10-minutes.md)\r\n".encode("utf-8")
        )
        (repo / "docs/install.md").write_text(
            f"{render_release.START}\nplaceholder\n{render_release.END}\n"
            "uv tool install --python 3.12 code-mower==3.2.0\n"
            "pipx install 'code-mower[coworker]==3.2.0'\n"
            "alt: `Code.Mower  [dev, coworker] == v3.2.0`, `code_mower==3.2.0.post1`, `code-mower==3.2.0+local`, `code-mower==3.2.*`\n"
            "emph: _code-mower==3.2.0_, __code-mower==3.2.0__, *code-mower==3.2.0*, **code-mower==3.2.0**, foo_code-mower==3.2.0, code-mower==3.2.0_custom\n"
            "tag: [v3.2.0 GitHub Release](https://github.com/codemower-ai/code-mower/releases/tag/v3.2.0)\n"
            "`code-mower --version` must print `code-mower 3.2.0`.\n"
            "python3.12 --version\ncode-mower --version\n",
            encoding="utf-8",
        )
        (repo / "docs/pypi-release.md").write_text(
            f"{render_release.START}\nplaceholder\n{render_release.END}\n"
            "`This source defines Code Mower v3.2.0, with package spec code-mower==3.2.0.`\n"
            ".venv/bin/python src/code_mower/release_identity.py --tag v3.2.0\n"
            'export RELEASE_VERSION="${RELEASE_VERSION:-3.2.0}"\r\n'
            f"{render_release.HIST_START}\n"
            'RELEASE_VERSION="${RELEASE_VERSION:-1.4.2}"\n'
            "pipx install code-mower==1.4.2\n"
            "code-mower upgrade --pin v1.4.2\n"
            "`code-mower 1.4.2`\n"
            f"{render_release.HIST_END}\n",
            encoding="utf-8",
        )
        (repo / "docs/upgrade-existing-repo.md").write_text(
            "Run `code-mower self-update --version 3.2.0 --sync-rules`.\n"
            "code-mower upgrade --fleet --worker-host <ssh-host> --version 3.2.0 --apply\n"
            "code-mower upgrade --pin-only --pin v3.2.0 --apply\n"
            'code-mower upgrade --repo "owner/repo" --pin="v3.2.0"\n'
            "git+https://github.com/codemower-ai/code-mower.git@v3.2.0\n"
            "CodeMower-AI/Code-Mower@v3.2.0\n"
            "other-codemower-ai/code-mower@v3.2.0\n"
            "Run code-mower upgrade then foo --version 1.2.3\n",
            encoding="utf-8",
        )
        (repo / "docs/release-history.md").write_text("Historic `code-mower==3.1.0`.\n", encoding="utf-8")
        (repo / "docs/supporting.md").write_text("Supporting `code-mower==3.1.0`.\n", encoding="utf-8")
        (repo / "docs/docs-manifest.yml").write_text(
            yaml.safe_dump(
                {
                    "documents": [
                        {"path": "docs/install.md", "status": "canonical"},
                        {"path": "docs/pypi-release.md", "status": "canonical"},
                        {"path": "docs/upgrade-existing-repo.md", "status": "canonical"},
                        {"path": "docs/release-history.md", "status": "canonical"},
                        {"path": "docs/supporting.md", "status": "supporting"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        render_release.render(repo, check=False)
        self.assertEqual(render_release.render(repo, check=True), [])

        # Bump release.yml + pyproject.toml from 3.2.0 -> 3.3.0
        for rel in ("docs/v330-release-notes.md", "docs/v330-qualification.md", "docs/v330-release-runbook.md"):
            (repo / rel).write_text("synthetic\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "3.3.0"\n', encoding="utf-8")
        manifest = yaml.safe_load((repo / release_metadata.MANIFEST_PATH).read_text(encoding="utf-8"))
        manifest.update(
            {
                "version": "3.3.0",
                "previous_version": "3.2.0",
                "tag": "v3.3.0",
                "package_spec": "code-mower==3.3.0",
                "documents": {
                    **manifest["documents"],
                    "notes": "docs/v330-release-notes.md",
                    "qualification": "docs/v330-qualification.md",
                    "runbook": "docs/v330-release-runbook.md",
                },
            }
        )
        (repo / release_metadata.MANIFEST_PATH).write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "active-doc version drift detected"):
            render_release.render(repo, check=True)

        changed = render_release.render(repo, check=False)
        self.assertEqual(
            changed,
            ["README.md", "docs/install.md", "docs/pypi-release.md", "docs/upgrade-existing-repo.md"],
        )
        self.assertEqual(render_release.render(repo, check=False), [])
        self.assertEqual(render_release.render(repo, check=True), [])

        readme_bytes = (repo / "README.md").read_bytes()
        self.assertIn(b"[`v3.3.0` guide](https://github.com/codemower-ai/code-mower/blob/v3.3.0/docs/try-in-10-minutes.md)\r\n", readme_bytes)
        self.assertIn(f"{render_release.START}\r\nThis source defines Code Mower `v3.3.0`".encode("utf-8"), readme_bytes)
        self.assertNotIn(b"\n", readme_bytes.replace(b"\r\n", b""))
        install_text = (repo / "docs/install.md").read_text(encoding="utf-8")
        for expected in (
            "uv tool install --python 3.12 code-mower==3.3.0",
            "pipx install 'code-mower[coworker]==3.3.0'",
            "`Code.Mower  [dev, coworker] == v3.3.0`",
            "`code_mower==3.3.0`",
            "`code-mower==3.3.0`",
            "`code-mower==3.2.*`",
            "emph: _code-mower==3.3.0_, __code-mower==3.3.0__, *code-mower==3.3.0*, **code-mower==3.3.0**, foo_code-mower==3.2.0, code-mower==3.2.0_custom",
            "[v3.3.0 GitHub Release](https://github.com/codemower-ai/code-mower/releases/tag/v3.3.0)",
            "`code-mower --version` must print `code-mower 3.3.0`.",
            "python3.12 --version",
        ):
            self.assertIn(expected, install_text)
        # Stale link label with already-updated URL is still detected by check mode
        (repo / "docs/install.md").write_text(
            install_text.replace("[v3.3.0 GitHub Release]", "[v3.2.0 GitHub Release]"),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "stale github-tag-link-label"):
            render_release.render(repo, check=True)
        (repo / "docs/install.md").write_text(install_text, encoding="utf-8")
        pypi_bytes = (repo / "docs/pypi-release.md").read_bytes()
        self.assertIn(b"`This source defines Code Mower v3.3.0, with package spec code-mower==3.3.0.`\n", pypi_bytes)
        self.assertIn(b"release_identity.py --tag v3.3.0\n", pypi_bytes)
        self.assertIn(b'export RELEASE_VERSION="${RELEASE_VERSION:-3.3.0}"\r\n', pypi_bytes)
        self.assertIn(b'RELEASE_VERSION="${RELEASE_VERSION:-1.4.2}"', pypi_bytes)
        self.assertIn(b"code-mower==1.4.2", pypi_bytes)
        self.assertIn(b"code-mower upgrade --pin v1.4.2", pypi_bytes)
        self.assertIn(b"`code-mower 1.4.2`", pypi_bytes)

        upgrade_text = (repo / "docs/upgrade-existing-repo.md").read_text(encoding="utf-8")
        for expected in (
            "code-mower self-update --version 3.3.0 --sync-rules",
            "code-mower upgrade --fleet --worker-host <ssh-host> --version 3.3.0 --apply",
            "code-mower upgrade --pin-only --pin v3.3.0 --apply",
            'code-mower upgrade --repo "owner/repo" --pin="v3.3.0"',
            "codemower-ai/code-mower.git@v3.3.0",
            "CodeMower-AI/Code-Mower@v3.3.0",
            "other-codemower-ai/code-mower@v3.2.0",
            "Run code-mower upgrade then foo --version 1.2.3",
        ):
            self.assertIn(expected, upgrade_text)
        self.assertIn("3.1.0", (repo / "docs/release-history.md").read_text(encoding="utf-8"))
        self.assertIn("3.1.0", (repo / "docs/supporting.md").read_text(encoding="utf-8"))

    def test_sync_and_render_fail_closed_on_pyproject_mismatch_markers_and_symlinks(self) -> None:
        repo = self._make_repo("3.2.0")
        (repo / "docs/guide.md").write_text("Install `code-mower==3.1.0`.\n", encoding="utf-8")
        self.assertEqual(render_release.sync_active_doc_version_pins(repo, "3.2.0", check=False), ["docs/guide.md"])
        self.assertEqual(render_release.sync_active_doc_version_pins(repo, "3.2.0", check=True), [])

        # pyproject.toml version mismatch fails closed in both check and write modes
        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "3.1.0"\n', encoding="utf-8")
        for flag in (True, False):
            with self.assertRaisesRegex(ValueError, "does not match release.yml"):
                render_release.render(repo, check=flag)
        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "3.2.0"\n', encoding="utf-8")

        # Malformed historical marker inside region or sibling doc refuses write atomically
        bad_region_readme = f"{render_release.START}\n{render_release.HIST_START}\n{render_release.END}\n"
        (repo / "README.md").write_text(bad_region_readme, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unclosed"):
            render_release.render(repo, check=False)
        self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), bad_region_readme)

        stale_readme = f"{render_release.START}\nstale\n{render_release.END}\n"
        (repo / "README.md").write_text(stale_readme, encoding="utf-8")
        (repo / "docs/guide.md").write_text(f"{render_release.HIST_START}\n`code-mower==3.1.0`\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unclosed"):
            render_release.render(repo, check=False)
        self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), stale_readme)
        (repo / "docs/guide.md").write_text("Install `code-mower==3.2.0`.\n", encoding="utf-8")
        render_release.render(repo, check=False)

        # Symlinked doc, symlinked manifest, and symlinked README all fail closed
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: (outside / "target.md").unlink(missing_ok=True) or outside.rmdir())
        target = outside / "target.md"
        target.write_text("Install `code-mower==3.1.0`.\n", encoding="utf-8")

        link_doc = repo / "docs/linked.md"
        link_doc.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "refusing symlinked path"):
            render_release.sync_active_doc_version_pins(repo, "3.2.0", check=False)
        link_doc.unlink()

        manifest_link = repo / "docs/docs-manifest.yml"
        manifest_link.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "refusing symlinked path"):
            render_release.render(repo, check=True)
        manifest_link.unlink()

        # Non-docs or non-Markdown canonical manifest entries fail closed without writing
        (repo / "src").mkdir(exist_ok=True)
        (repo / "src/config.py").write_text('SPEC = "code-mower==3.1.0"\n', encoding="utf-8")
        for bad_path in ("src/config.py", "pyproject.toml", "docs/note.txt"):
            (repo / "docs/docs-manifest.yml").write_text(
                yaml.safe_dump({"documents": [{"path": bad_path, "status": "canonical"}]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "must be a docs/\\*\\.md file"):
                render_release.render(repo, check=False)
        self.assertIn("3.1.0", (repo / "src/config.py").read_text(encoding="utf-8"))
        (repo / "docs/docs-manifest.yml").unlink()

        readme_backup = (repo / "README.md").read_text(encoding="utf-8")
        (repo / "README.md").unlink()
        (repo / "README.md").symlink_to(target)
        with self.assertRaisesRegex(ValueError, "refusing symlinked path"):
            render_release.render(repo, check=False)
        (repo / "README.md").unlink()
        (repo / "README.md").write_text(readme_backup, encoding="utf-8")

        release_backup = (repo / "release.yml").read_text(encoding="utf-8")
        (repo / "release.yml").unlink()
        (repo / "release.yml").symlink_to(target)
        with self.assertRaisesRegex(ValueError, "refusing symlinked path"):
            render_release.render(repo, check=True)
        (repo / "release.yml").unlink()
        (repo / "release.yml").write_text(release_backup, encoding="utf-8")
        self.assertEqual(render_release.render(repo, check=True), [])
