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

    def test_render_syncs_all_three_pin_patterns_and_is_idempotent(self) -> None:
        repo = self._make_repo("3.2.0")
        (repo / "README.md").write_bytes(
            f"{render_release.START}\r\nplaceholder\r\n{render_release.END}\r\n"
            "Guide: [`v3.2.0` guide](https://github.com/codemower-ai/code-mower/blob/v3.2.0/docs/try.md)\r\n".encode("utf-8")
        )
        (repo / "docs/install.md").write_text(
            f"{render_release.START}\nplaceholder\n{render_release.END}\n"
            "uv tool install --python 3.12 code-mower==3.2.0\n"
            "pipx install 'code-mower[coworker]==3.2.0' and `Code.Mower [dev] == v3.2.0` and `code-mower==3.2.*`\n"
            "tag: [v3.2.0 GitHub Release](https://github.com/codemower-ai/code-mower/releases/tag/v3.2.0)\n"
            "cmp: [v3.1.0 vs v3.2.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.2.0) and [v1.4.0 note](https://github.com/codemower-ai/code-mower/releases/tag/v3.2.0)\n"
            "host: https://mirror.github.com/codemower-ai/code-mower/releases/tag/v3.2.0\n",
            encoding="utf-8",
        )
        (repo / "docs/pypi-release.md").write_text(
            f"{render_release.START}\nplaceholder\n{render_release.END}\n"
            f"{render_release.HIST_START}\npipx install code-mower==1.4.2\n{render_release.HIST_END}\n",
            encoding="utf-8",
        )
        (repo / "docs/rehearsal.md").write_text(
            "This source defines Code Mower `v3.2.0`, with package spec `code-mower==3.2.0`.\n"
            "code-mower self-update --version 3.2.0 --sync-rules\n"
            'code-mower upgrade --fleet --worker-host "host" --version=3.2.0 --apply\n'
            'code-mower upgrade --pin-only --pin "v3.2.0" --apply\n'
            "git+https://github.com/codemower-ai/code-mower.git@v3.2.0\n"
            "CodeMower-AI/Code-Mower@v3.2.0 and other-codemower-ai/code-mower@v3.2.0\n",
            encoding="utf-8",
        )
        (repo / "docs/release-history.md").write_text("Historic `code-mower==3.1.0`.\n", encoding="utf-8")
        (repo / "docs/supporting.md").write_text("Supporting `code-mower==3.1.0`.\n", encoding="utf-8")
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [
            {"path": "docs/install.md", "status": "canonical"},
            {"path": "docs/pypi-release.md", "status": "canonical"},
            {"path": "docs/rehearsal.md", "status": "canonical"},
            {"path": "docs/release-history.md", "status": "canonical"},
            {"path": "docs/supporting.md", "status": "supporting"},
        ]}), encoding="utf-8")
        render_release.render(repo, check=False)
        self.assertEqual(render_release.render(repo, check=True), [])

        for rel in ("docs/v330-release-notes.md", "docs/v330-qualification.md", "docs/v330-release-runbook.md"):
            (repo / rel).write_text("synthetic\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "3.3.0"\n', encoding="utf-8")
        manifest = yaml.safe_load((repo / release_metadata.MANIFEST_PATH).read_text(encoding="utf-8"))
        manifest.update(
            version="3.3.0", previous_version="3.2.0", tag="v3.3.0", package_spec="code-mower==3.3.0",
            documents={**manifest["documents"], "notes": "docs/v330-release-notes.md", "qualification": "docs/v330-qualification.md", "runbook": "docs/v330-release-runbook.md"},
        )
        (repo / release_metadata.MANIFEST_PATH).write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "active-doc version drift detected"):
            render_release.render(repo, check=True)
        changed = render_release.render(repo, check=False)
        self.assertEqual(changed, ["README.md", "docs/install.md", "docs/pypi-release.md", "docs/rehearsal.md"])
        self.assertEqual((render_release.render(repo, check=False), render_release.render(repo, check=True)), ([], []))

        readme_bytes = (repo / "README.md").read_bytes()
        self.assertIn(b"[`v3.3.0` guide](https://github.com/codemower-ai/code-mower/blob/v3.3.0/docs/try.md)\r\n", readme_bytes)
        self.assertNotIn(b"\n", readme_bytes.replace(b"\r\n", b""))
        install_text = (repo / "docs/install.md").read_text(encoding="utf-8")
        for expected in (
            "--python 3.12 code-mower==3.3.0", "'code-mower[coworker]==3.3.0'", "`Code.Mower [dev] == v3.3.0`", "`code-mower==3.2.*`",
            "[v3.3.0 GitHub Release](https://github.com/codemower-ai/code-mower/releases/tag/v3.3.0)",
            "[v3.1.0 vs v3.2.0](https://github.com/codemower-ai/code-mower/releases/tag/v3.3.0) and [v1.4.0 note](https://github.com/codemower-ai/code-mower/releases/tag/v3.3.0)",
            "https://mirror.github.com/codemower-ai/code-mower/releases/tag/v3.2.0",
        ):
            self.assertIn(expected, install_text)
        self.assertIn("code-mower==1.4.2", (repo / "docs/pypi-release.md").read_text(encoding="utf-8"))
        rehearsal_text = (repo / "docs/rehearsal.md").read_text(encoding="utf-8")
        for expected in (
            "This source defines Code Mower `v3.3.0`, with package spec `code-mower==3.3.0`.",
            "code-mower self-update --version 3.3.0 --sync-rules",
            'code-mower upgrade --fleet --worker-host "host" --version=3.3.0 --apply',
            'code-mower upgrade --pin-only --pin "v3.3.0" --apply',
            "codemower-ai/code-mower.git@v3.3.0",
            "CodeMower-AI/Code-Mower@v3.3.0 and other-codemower-ai/code-mower@v3.2.0",
        ):
            self.assertIn(expected, rehearsal_text)
        self.assertIn("3.1.0", (repo / "docs/release-history.md").read_text(encoding="utf-8"))
        self.assertIn("3.1.0", (repo / "docs/supporting.md").read_text(encoding="utf-8"))

    def test_sync_and_render_fail_closed_on_mismatch_markers_scope_and_symlinks(self) -> None:
        repo = self._make_repo("3.2.0")
        (repo / "docs/guide.md").write_text("Install `code-mower==3.1.0`.\n", encoding="utf-8")
        self.assertEqual(render_release.sync_active_doc_version_pins(repo, "3.2.0", check=False), ["docs/guide.md"])
        self.assertEqual(render_release.sync_active_doc_version_pins(repo, "3.2.0", check=True), [])

        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "3.1.0"\n', encoding="utf-8")
        for flag in (True, False):
            self.assertRaisesRegex(ValueError, "does not match release.yml", render_release.render, repo, check=flag)
        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "3.2.0"\n', encoding="utf-8")

        bad_region = f"{render_release.START}\n{render_release.HIST_START}\n{render_release.END}\n"
        (repo / "README.md").write_text(bad_region, encoding="utf-8")
        self.assertRaisesRegex(ValueError, "unclosed", render_release.render, repo, check=False)
        self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), bad_region)

        stale_readme = f"{render_release.START}\nstale\n{render_release.END}\n"
        (repo / "README.md").write_text(stale_readme, encoding="utf-8")
        (repo / "docs/guide.md").write_text(f"{render_release.HIST_START}\n`code-mower==3.1.0`\n", encoding="utf-8")
        self.assertRaisesRegex(ValueError, "unclosed", render_release.render, repo, check=False)
        self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), stale_readme)
        (repo / "docs/guide.md").write_text("Install `code-mower==3.2.0`.\n", encoding="utf-8")
        render_release.render(repo, check=False)

        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: (outside / "t.md").unlink(missing_ok=True) or outside.rmdir())
        target = outside / "t.md"
        target.write_text("Install `code-mower==3.1.0`.\n", encoding="utf-8")
        for rel, flag in (("docs/linked.md", False), ("docs/docs-manifest.yml", True), ("README.md", False), ("release.yml", True)):
            p = repo / rel
            backup = p.read_text(encoding="utf-8") if p.exists() else None
            if backup is not None:
                p.unlink()
            p.symlink_to(target)
            self.assertRaisesRegex(ValueError, "refusing symlinked path", render_release.render, repo, check=flag)
            p.unlink()
            if backup is not None:
                p.write_text(backup, encoding="utf-8")

        (repo / "src").mkdir(exist_ok=True)
        (repo / "src/config.py").write_text('SPEC = "code-mower==3.1.0"\n', encoding="utf-8")
        for bad_path in ("src/config.py", "pyproject.toml", "docs/note.txt"):
            (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [{"path": bad_path, "status": "canonical"}]}), encoding="utf-8")
            self.assertRaisesRegex(ValueError, "must be a docs/\\*\\.md file", render_release.render, repo, check=False)
        self.assertIn("3.1.0", (repo / "src/config.py").read_text(encoding="utf-8"))
        (repo / "docs/docs-manifest.yml").unlink()
        self.assertEqual(render_release.render(repo, check=True), [])

    def test_simulated_340_bump_syncs_1557_and_active_supporting_docs_without_overmatching(self) -> None:
        repo = self._make_repo("3.3.1")
        (repo / "docs/pypi-release.md").write_text(
            f"{render_release.START}\nplaceholder\n{render_release.END}\n"
            ".venv/bin/python src/code_mower/release_identity.py --tag v3.3.1\n"
            'RELEASE_VERSION="${RELEASE_VERSION:-3.3.1}"\n'
            'export RELEASE_VERSION="${RELEASE_VERSION:-3.3.1}"\n'
            "run `python src/code_mower/release_identity.py --tag vX.Y.Z`\n",
            encoding="utf-8",
        )
        (repo / "docs/install.md").write_text(
            f"{render_release.START}\nplaceholder\n{render_release.END}\n"
            "`code-mower --version` must print `code-mower 3.3.1`.\n"
            "Expect `code-mower 3.3.1` after reinstall.\n"
            "In v3.3.1, new repositories use `.code-mower/policy.yml`.\n"
            "Confirm `v3.3.1` is published before using the `v3.3.1` pin below.\n",
            encoding="utf-8",
        )
        (repo / "docs/early-adopter-invite-runbook.md").write_text(
            "Start here (v3.3.1):\n"
            "https://github.com/codemower-ai/code-mower/blob/v3.3.1/docs/try-in-10-minutes.md\n",
            encoding="utf-8",
        )
        (repo / "docs/thin-onboarding.md").write_text(
            "In `v3.3.1`, Code Mower's standard onboarding is **zero-workflow**.\n"
            "> **v3.3.1 zero-workflow (recommended):** As of `v3.0.0`, init emits policy.yml.\n",
            encoding="utf-8",
        )
        (repo / "docs/graphify-setup.md").write_text(
            "Graphify landed in v1.4.0, shipped in v1.4.1, extended in v1.5.0, "
            "and remain available in current v3.3.1.\n"
            "Install `graphifyy==0.9.58` (not in v1.4.2).\n",
            encoding="utf-8",
        )
        (repo / "docs/v2-zero-workflow-onboarding.md").write_text(
            "Verify the v3.3.1 tag and `code-mower==3.3.1` on PyPI.\n",
            encoding="utf-8",
        )
        (repo / "docs/public-release-checklist.md").write_text(
            "- The v3.3.1 source defines package-index entrypoint `code-mower==3.3.1`\n"
            "  (GitHub tag `v3.3.1`). Confirm that the tag and package version are published.\n"
            "Historical [v3.3.0 qualification](v330-qualification.md) and [source inventory](v220-qualification.md#source-inventory).\n",
            encoding="utf-8",
        )
        (repo / "docs/first-run-transcript.md").write_text(
            "Start here (v1.4.0):\nExpect `code-mower 1.4.0`.\n", encoding="utf-8"
        )
        (repo / "docs/early-adopter-v05.md").write_text(
            "Start here (v0.5.0):\nInstall `code-mower==0.5.0`.\n", encoding="utf-8"
        )
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [
            {"path": "docs/install.md", "status": "canonical"},
            {"path": "docs/pypi-release.md", "status": "canonical"},
            {"path": "docs/graphify-setup.md", "status": "canonical"},
            {"path": "docs/v2-zero-workflow-onboarding.md", "status": "canonical"},
            {"path": "docs/public-release-checklist.md", "status": "canonical"},
            {"path": "docs/early-adopter-invite-runbook.md", "status": "supporting"},
            {"path": "docs/thin-onboarding.md", "status": "supporting"},
            {"path": "docs/first-run-transcript.md", "status": "supporting"},
            {"path": "docs/early-adopter-v05.md", "status": "supporting"},
        ]}), encoding="utf-8")
        render_release.render(repo, check=False)
        self.assertEqual(render_release.render(repo, check=True), [])

        for rel in ("docs/v340-release-notes.md", "docs/v340-qualification.md", "docs/v340-release-runbook.md"):
            (repo / rel).write_text("synthetic\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "3.4.0"\n', encoding="utf-8")
        manifest = yaml.safe_load((repo / release_metadata.MANIFEST_PATH).read_text(encoding="utf-8"))
        manifest.update(
            version="3.4.0", previous_version="3.3.1", tag="v3.4.0", package_spec="code-mower==3.4.0",
            documents={**manifest["documents"], "notes": "docs/v340-release-notes.md", "qualification": "docs/v340-qualification.md", "runbook": "docs/v340-release-runbook.md"},
        )
        (repo / release_metadata.MANIFEST_PATH).write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "active-doc version drift detected"):
            render_release.render(repo, check=True)
        changed = render_release.render(repo, check=False)
        self.assertEqual(changed, [
            "README.md",
            "docs/early-adopter-invite-runbook.md",
            "docs/graphify-setup.md",
            "docs/install.md",
            "docs/public-release-checklist.md",
            "docs/pypi-release.md",
            "docs/thin-onboarding.md",
            "docs/v2-zero-workflow-onboarding.md",
        ])
        self.assertEqual(render_release.render(repo, check=True), [])
        pypi_text = (repo / "docs/pypi-release.md").read_text(encoding="utf-8")
        self.assertIn("release_identity.py --tag v3.4.0", pypi_text)
        self.assertIn('RELEASE_VERSION="${RELEASE_VERSION:-3.4.0}"', pypi_text)
        self.assertIn('export RELEASE_VERSION="${RELEASE_VERSION:-3.4.0}"', pypi_text)
        self.assertIn("release_identity.py --tag vX.Y.Z", pypi_text)
        install_text = (repo / "docs/install.md").read_text(encoding="utf-8")
        for expected in (
            "must print `code-mower 3.4.0`",
            "Expect `code-mower 3.4.0`",
            "In v3.4.0, new repositories use",
            "Confirm `v3.4.0` is published before using the `v3.4.0` pin below",
        ):
            self.assertIn(expected, install_text)
        invite_text = (repo / "docs/early-adopter-invite-runbook.md").read_text(encoding="utf-8")
        self.assertIn("Start here (v3.4.0):", invite_text)
        self.assertIn("/blob/v3.4.0/docs/try-in-10-minutes.md", invite_text)
        thin_text = (repo / "docs/thin-onboarding.md").read_text(encoding="utf-8")
        self.assertIn("In `v3.4.0`, Code Mower's standard onboarding", thin_text)
        self.assertIn("> **v3.4.0 zero-workflow", thin_text)
        self.assertIn("As of `v3.0.0`", thin_text)
        graphify_text = (repo / "docs/graphify-setup.md").read_text(encoding="utf-8")
        self.assertIn("remain available in current v3.4.0.", graphify_text)
        for preserved in ("v1.4.0", "v1.4.1", "v1.5.0", "v1.4.2", "graphifyy==0.9.58"):
            self.assertIn(preserved, graphify_text)
        self.assertIn("Verify the v3.4.0 tag and `code-mower==3.4.0`", (repo / "docs/v2-zero-workflow-onboarding.md").read_text(encoding="utf-8"))
        checklist_text = (repo / "docs/public-release-checklist.md").read_text(encoding="utf-8")
        for expected in (
            "The v3.4.0 source defines package-index entrypoint `code-mower==3.4.0`",
            "(GitHub tag `v3.4.0`). Confirm that the tag and package version are published",
            "[v3.3.0 qualification](v330-qualification.md)",
            "[source inventory](v220-qualification.md#source-inventory)",
        ):
            self.assertIn(expected, checklist_text)
        self.assertIn("code-mower 1.4.0", (repo / "docs/first-run-transcript.md").read_text(encoding="utf-8"))
        self.assertIn("code-mower==0.5.0", (repo / "docs/early-adopter-v05.md").read_text(encoding="utf-8"))

        # Frozen allowlisted doc is never mutated, and symlinked supporting doc fails closed.
        (repo / "docs/thin-onboarding.md").write_text("In `v3.3.1`, Code Mower's standard onboarding.\n", encoding="utf-8")
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [
            {"path": "docs/install.md", "status": "canonical"},
            {"path": "docs/thin-onboarding.md", "status": "frozen"},
        ]}), encoding="utf-8")
        self.assertEqual(render_release.find_active_doc_version_drift(repo, "3.4.0"), [])
        target = repo / "docs/install.md"
        (repo / "docs/thin-onboarding.md").unlink()
        (repo / "docs/thin-onboarding.md").symlink_to(target)
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [
            {"path": "docs/thin-onboarding.md", "status": "supporting"},
        ]}), encoding="utf-8")
        self.assertRaisesRegex(ValueError, "refusing symlinked path", render_release.find_active_doc_version_drift, repo, "3.4.0")
