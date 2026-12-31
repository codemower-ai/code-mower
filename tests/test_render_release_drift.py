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
        fixtures = {
            "docs/pypi-release.md": (
                f"{render_release.START}\nplaceholder\n{render_release.END}\n"
                "1. Choose the exact release tag, such as `v3.3.1`.\n"
                "   in `pyproject.toml` and `src/code_mower/__init__.py` to `3.3.1`.\n"
                "2. Add exactly one matching `## 3.3.1` (or `## v3.3.1`) CHANGELOG heading.\n"
                "   A neutral heading such as `## 3.3.1 — release` works.\n"
                ".venv/bin/python src/code_mower/release_identity.py --tag v3.3.1\n"
                "substitute v3.3.1: its candidate-before-tag procedure is current.\n"
                'RELEASE_VERSION="${RELEASE_VERSION:-3.3.1}"\n'
                'export RELEASE_VERSION="${RELEASE_VERSION:-3.3.1}"\n'
                "run `python src/code_mower/release_identity.py --tag vX.Y.Z`\n"
            ),
            "docs/install.md": (
                f"{render_release.START}\nplaceholder\n{render_release.END}\n"
                "`code-mower --version` must print `code-mower 3.3.1`.\n"
                "Expect `code-mower 3.3.1` after reinstall.\n"
                "In v3.3.1, new repositories use `.code-mower/policy.yml`.\n"
                "Confirm `v3.3.1` is published before using the `v3.3.1` pin below.\n"
                "**Pure Cloud Gate (`v3.3.1`).** Follow the [zero-workflow onboarding guide](v2-zero-workflow-onboarding.md)\n"
            ),
            "docs/early-adopter-invite-runbook.md": (
                "Start here (v3.3.1):\nhttps://github.com/codemower-ai/code-mower/blob/v3.3.1/docs/try-in-10-minutes.md\n"
            ),
            "docs/thin-onboarding.md": (
                "In `v3.3.1`, Code Mower's standard onboarding is **zero-workflow**.\n"
                "> **v3.3.1 zero-workflow (recommended):** As of `v3.0.0`, init emits policy.yml.\n"
            ),
            "docs/graphify-setup.md": (
                "Graphify landed in v1.4.0, shipped in v1.4.1, extended in v1.5.0, and remain available in current v3.3.1.\n"
                "Install `graphifyy==0.9.58` (not in v1.4.2).\n"
            ),
            "docs/v2-zero-workflow-onboarding.md": "Verify the v3.3.1 tag and `code-mower==3.3.1` on PyPI.\n",
            "docs/public-release-checklist.md": (
                "v3.3.1 uses the exact install pin `code-mower==3.3.1`.\n"
                "Use [v3.3.1 qualification contract](v331-qualification.md) and [candidate runbook](v331-release-runbook.md).\n"
                "- The v3.3.1 source defines package-index entrypoint `code-mower==3.3.1`\n"
                "  (GitHub tag `v3.3.1`). Confirm that the tag and package version are published.\n"
                "- The v3.3.1 supervised-pilot source includes Python 3.12+ hardening.\n"
                "Historical [v3.3.0 qualification](v330-qualification.md) and [source inventory](v220-qualification.md#source-inventory).\n"
            ),
            "docs/quickstart.md": (
                "illustrative shape, not the v3.3.1 source pin).\n`3.3.1` is the supervised-pilot release line.\n"
                "See [the candidate runbook](v331-release-runbook.md).\n"
            ),
            "docs/upgrade-existing-repo.md": "## 2. Upgrade The Tool To v3.3.1\n",
            "docs/first-user-install-rehearsal.md": (
                "v3.3.1 sequence. For v3.3.1 build the merge-SHA candidate first, apply the\n"
                "[v3.3.1 qualification contract](v331-qualification.md) and [the current runbook](v331-release-runbook.md).\n"
            ),
            "docs/first-run-transcript.md": "Start here (v1.4.0):\nExpect `code-mower 1.4.0`.\n",
            "docs/early-adopter-v05.md": "Start here (v0.5.0):\nInstall `code-mower==0.5.0`.\n",
        }
        supporting = {"docs/early-adopter-invite-runbook.md", "docs/thin-onboarding.md", "docs/first-run-transcript.md", "docs/early-adopter-v05.md"}
        for rel, body in fixtures.items():
            (repo / rel).write_text(body, encoding="utf-8")
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [
            {"path": rel, "status": "supporting" if rel in supporting else "canonical"} for rel in fixtures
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
        expected_changed = ["README.md", *sorted(set(fixtures) - {"docs/first-run-transcript.md", "docs/early-adopter-v05.md"})]
        self.assertEqual(render_release.render(repo, check=False), expected_changed)
        self.assertEqual(render_release.render(repo, check=True), [])
        for rel in expected_changed[1:]:
            self.assertNotIn("3.3.1", (repo / rel).read_text(encoding="utf-8"), rel)
        self.assertIn("release_identity.py --tag vX.Y.Z", (repo / "docs/pypi-release.md").read_text(encoding="utf-8"))
        self.assertIn("As of `v3.0.0`", (repo / "docs/thin-onboarding.md").read_text(encoding="utf-8"))
        graphify_text = (repo / "docs/graphify-setup.md").read_text(encoding="utf-8")
        for preserved in ("v1.4.0", "v1.4.1", "v1.5.0", "v1.4.2", "graphifyy==0.9.58"):
            self.assertIn(preserved, graphify_text)
        checklist_text = (repo / "docs/public-release-checklist.md").read_text(encoding="utf-8")
        for expected in ("[v3.4.0 qualification contract](v340-qualification.md)", "[candidate runbook](v340-release-runbook.md)", "[v3.3.0 qualification](v330-qualification.md)", "[source inventory](v220-qualification.md#source-inventory)"):
            self.assertIn(expected, checklist_text)
        self.assertIn("code-mower 1.4.0", (repo / "docs/first-run-transcript.md").read_text(encoding="utf-8"))
        self.assertIn("code-mower==0.5.0", (repo / "docs/early-adopter-v05.md").read_text(encoding="utf-8"))

        # Frozen allowlisted doc is never mutated, and symlinked supporting doc fails closed.
        (repo / "docs/thin-onboarding.md").write_text("In `v3.3.1`, Code Mower's standard onboarding.\n", encoding="utf-8")
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [
            {"path": "docs/install.md", "status": "canonical"}, {"path": "docs/thin-onboarding.md", "status": "frozen"},
        ]}), encoding="utf-8")
        self.assertEqual(render_release.find_active_doc_version_drift(repo, "3.4.0"), [])
        (repo / "docs/thin-onboarding.md").unlink()
        (repo / "docs/thin-onboarding.md").symlink_to(repo / "docs/install.md")
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [{"path": "docs/thin-onboarding.md", "status": "supporting"}]}), encoding="utf-8")
        self.assertRaisesRegex(ValueError, "refusing symlinked path", render_release.find_active_doc_version_drift, repo, "3.4.0")

    def test_simulated_350_bump_syncs_readme_slack_and_preserves_historical_blocks(self) -> None:
        repo = self._make_repo("3.4.0")
        (repo / "README.md").write_text(
            f"{render_release.START}\nplaceholder\n{render_release.END}\n"
            "After v3.4.0 publication, use the\n"
            "[`v3.4.0` guide](https://github.com/codemower-ai/code-mower/blob/v3.4.0/docs/try-in-10-minutes.md).\n"
            "[v3.4.0 tree](https://github.com/codemower-ai/code-mower/tree/v3.4.0)\n"
            "### What's New In v3.4.0\n"
            "- Current highlights.\n"
            f"{render_release.HIST_START}\n"
            "### What's New In v3.3.1\n"
            "- Prior highlights.\n"
            "### What's New In v3.3.0\n"
            "- Older highlights.\n"
            f"{render_release.HIST_END}\n"
            "v3.4.0 retains the basic Slack control surface introduced in v1.5.0 for one\n"
            "| Area | v3.4.0 posture |\n"
            "Rich Slack UX are outside v3.4.0. The current priorities\n"
            "remain available in v3.4.0. It is separately installed.\n",
            encoding="utf-8",
        )
        (repo / "docs/slack-setup.md").write_text(
            "Slack in v1.5.0 and later is opt-in.\n"
            "Live operation requires `code-mower==3.4.0`.\n"
            "Metadata-only lifecycle summaries are included in v1.6.0.\n"
            "Board links and rich Slack UX remain outside v3.4.0.\n"
            "   ID; v3.4.0 still rejects organization-wide installation.\n"
            "   Mower app in that same workspace. The v3.4.0 hosted app requests only the bot\n",
            encoding="utf-8",
        )
        (repo / "docs/public-release-checklist.md").write_text(
            "v3.4.0 uses the exact install pin `code-mower==3.4.0`.\n"
            "Use [v3.4.0 qualification contract](v340-qualification.md) and [candidate runbook](v340-release-runbook.md).\n"
            "- The v3.4.0 source defines package-index entrypoint `code-mower==3.4.0`\n"
            "  (GitHub tag `v3.4.0`). Confirm that the tag and package version are published.\n"
            "- The v3.4.0 supervised-pilot source includes Python 3.12+ hardening.\n"
            "For example, published `v2.2.0` (`4820e59f`, PR `#1418`) verified ancestry from\n"
            "`v2.1.0` (`#1402`, `e7a92096`) in its [source inventory](v220-qualification.md#source-inventory).\n",
            encoding="utf-8",
        )
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [
            {"path": "docs/install.md", "status": "canonical"},
            {"path": "docs/pypi-release.md", "status": "canonical"},
            {"path": "docs/slack-setup.md", "status": "canonical"},
            {"path": "docs/public-release-checklist.md", "status": "canonical"},
        ]}), encoding="utf-8")
        for rel in ("docs/v340-release-notes.md", "docs/v340-qualification.md", "docs/v340-release-runbook.md"):
            (repo / rel).write_text("synthetic\n", encoding="utf-8")
        manifest = yaml.safe_load((repo / release_metadata.MANIFEST_PATH).read_text(encoding="utf-8"))
        manifest.update(documents={**manifest["documents"], "notes": "docs/v340-release-notes.md", "qualification": "docs/v340-qualification.md", "runbook": "docs/v340-release-runbook.md"})
        (repo / release_metadata.MANIFEST_PATH).write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        self.assertEqual(render_release.main(["--repo", str(repo), "--write"]), 0)
        self.assertEqual(render_release.main(["--repo", str(repo), "--check"]), 0)

        for rel in ("docs/v350-release-notes.md", "docs/v350-qualification.md", "docs/v350-release-runbook.md"):
            (repo / rel).write_text("synthetic\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "3.5.0"\n', encoding="utf-8")
        manifest.update(
            version="3.5.0", previous_version="3.4.0", tag="v3.5.0", package_spec="code-mower==3.5.0",
            documents={**manifest["documents"], "notes": "docs/v350-release-notes.md", "qualification": "docs/v350-qualification.md", "runbook": "docs/v350-release-runbook.md"},
        )
        (repo / release_metadata.MANIFEST_PATH).write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "active-doc version drift detected"):
            render_release.render(repo, check=True)
        self.assertEqual(render_release.main(["--repo", str(repo), "--write"]), 0)
        # --write must NOT silently relabel prior release highlights as the new release; --check still fails closed.
        readme = (repo / "README.md").read_text(encoding="utf-8")
        self.assertIn("### What's New In v3.4.0", readme)
        self.assertNotIn("### What's New In v3.5.0", readme)
        with self.assertRaisesRegex(ValueError, "stale readme-whats-new '3.4.0'"):
            render_release.render(repo, check=True)
        # Once the release author wraps v3.4.0 highlights in historical markers and adds v3.5.0, --check passes.
        (repo / "README.md").write_text(
            readme.replace(
                "### What's New In v3.4.0\n- Current highlights.\n" + render_release.HIST_START,
                "### What's New In v3.5.0\n- Next highlights.\n" + render_release.HIST_START + "\n### What's New In v3.4.0\n- Current highlights.",
            ),
            encoding="utf-8",
        )
        self.assertEqual(render_release.main(["--repo", str(repo), "--check"]), 0)

        readme = (repo / "README.md").read_text(encoding="utf-8")
        for expected in (
            "[`v3.5.0` guide](https://github.com/codemower-ai/code-mower/blob/v3.5.0/docs/try-in-10-minutes.md)",
            "[v3.5.0 tree](https://github.com/codemower-ai/code-mower/tree/v3.5.0)",
            "### What's New In v3.5.0",
            "### What's New In v3.4.0",
            "### What's New In v3.3.1",
            "### What's New In v3.3.0",
            "v3.5.0 retains the basic Slack control surface introduced in v1.5.0",
            "| Area | v3.5.0 posture |",
            "are outside v3.5.0.",
            "remain available in v3.5.0.",
        ):
            self.assertIn(expected, readme)

        slack = (repo / "docs/slack-setup.md").read_text(encoding="utf-8")
        for expected in (
            "v1.5.0",
            "v1.6.0",
            "`code-mower==3.5.0`",
            "remain outside v3.5.0.",
            "v3.5.0 still rejects organization-wide installation.",
            "The v3.5.0 hosted app requests only the bot",
        ):
            self.assertIn(expected, slack)
        self.assertNotIn("3.4.0", slack)

        checklist = (repo / "docs/public-release-checklist.md").read_text(encoding="utf-8")
        for expected in (
            "v3.5.0 uses the exact install pin `code-mower==3.5.0`.",
            "[v3.5.0 qualification contract](v350-qualification.md)",
            "[candidate runbook](v350-release-runbook.md)",
            "The v3.5.0 source defines package-index entrypoint `code-mower==3.5.0`",
            "(GitHub tag `v3.5.0`).",
            "The v3.5.0 supervised-pilot source includes Python 3.12+ hardening.",
            "published `v2.2.0`",
            "`v2.1.0`",
            "[source inventory](v220-qualification.md#source-inventory)",
        ):
            self.assertIn(expected, checklist)
        self.assertNotIn("3.4.0", checklist)

        # --check and --write are mutually exclusive.
        with self.assertRaises(SystemExit) as cm:
            render_release.main(["--repo", str(repo), "--check", "--write"])
        self.assertNotEqual(cm.exception.code, 0)

    def test_security_md_and_v2_onboarding_active_pins_sync_and_preserve_history(self) -> None:
        repo = self._make_repo("4.2.0")
        (repo / "SECURITY.md").write_text(
            "# Security Policy\n\n"
            "Security fixes target the latest published 4.x release (v4.2.0) and `main`.\n"
            "- Hosted Slack is opt-in. `v4.2.0` retains the basic Slack control surface\n"
            "  introduced in `v1.5.0`, limited to one private workspace.\n"
            "python scripts/fresh_clone_rehearsal.py --python python3.12 --json\n",
            encoding="utf-8",
        )
        (repo / "docs/v2-zero-workflow-onboarding.md").write_text(
            "# Code Mower v2.0 Zero-Workflow Onboarding & Policy Guide\n\n"
            "Verify the v4.2.0 tag and `code-mower==4.2.0` on PyPI.\n"
            "check runs only; v4.0 dropped legacy comments. In `v4.1.0`, wildcards landed.\n"
            "As of `v3.0.0`, `code-mower init` emits `.code-mower/policy.yml`.\n"
            "copied Code Mower workflows before\n"
            "upgrading an enforced Cloud Gate instance to `v4.2.0` (`v4.0+` Cloud Gate drops\n"
            "v1 `code-mower.yml` parsing).\n"
            "  max_budget_usd: \"5.00\"\n"
            "since `v4.1.0`, Cloud Gate reads `.code-mower/policy.yml` exclusively.\n"
            "code-mower upgrade --fleet --worker-host <worker-host> --version 4.2.0\n"
            "code-mower upgrade --fleet --worker-host <worker-host> --version 4.2.0 --apply\n",
            encoding="utf-8",
        )
        (repo / "docs/docs-manifest.yml").write_text(yaml.safe_dump({"documents": [
            {"path": "docs/install.md", "status": "canonical"},
            {"path": "docs/pypi-release.md", "status": "canonical"},
            {"path": "docs/v2-zero-workflow-onboarding.md", "status": "canonical"},
        ]}), encoding="utf-8")
        self.assertEqual(render_release.render(repo, check=True), [])

        for rel in ("docs/v421-release-notes.md", "docs/v421-qualification.md", "docs/v421-release-runbook.md"):
            (repo / rel).write_text("synthetic\n", encoding="utf-8")
        (repo / "pyproject.toml").write_text('[project]\nname = "code-mower"\nversion = "4.2.1"\n', encoding="utf-8")
        manifest = yaml.safe_load((repo / release_metadata.MANIFEST_PATH).read_text(encoding="utf-8"))
        manifest.update(
            version="4.2.1", previous_version="4.2.0", tag="v4.2.1", package_spec="code-mower==4.2.1",
            documents={**manifest["documents"], "notes": "docs/v421-release-notes.md", "qualification": "docs/v421-qualification.md", "runbook": "docs/v421-release-runbook.md"},
        )
        (repo / release_metadata.MANIFEST_PATH).write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

        hits = render_release.find_active_doc_version_drift(repo, "4.2.1")
        for needle in (
            "SECURITY.md:3: stale security-supported-version '4.x (v4.2.0)'",
            "SECURITY.md:4: stale security-slack-surface '4.2.0'",
            "docs/v2-zero-workflow-onboarding.md:3: stale package-spec '4.2.0'",
            "docs/v2-zero-workflow-onboarding.md:3: stale verify-tag-and-spec '4.2.0'",
            "docs/v2-zero-workflow-onboarding.md:7: stale cloud-gate-upgrade-target '4.2.0'",
            "docs/v2-zero-workflow-onboarding.md:11: stale cli-version-flag '4.2.0'",
            "docs/v2-zero-workflow-onboarding.md:12: stale cli-version-flag '4.2.0'",
        ):
            self.assertTrue(any(needle in h for h in hits), f"missing {needle!r} in {hits}")

        with self.assertRaisesRegex(ValueError, "active-doc version drift detected"):
            render_release.render(repo, check=True)
        changed = render_release.render(repo, check=False)
        self.assertEqual(
            changed,
            ["README.md", "SECURITY.md", "docs/install.md", "docs/pypi-release.md", "docs/v2-zero-workflow-onboarding.md"],
        )
        self.assertEqual((render_release.render(repo, check=False), render_release.render(repo, check=True)), ([], []))

        sec_text = (repo / "SECURITY.md").read_text(encoding="utf-8")
        self.assertNotIn("4.2.0", sec_text)
        for expected in (
            "latest published 4.x release (v4.2.1) and `main`.",
            "`v4.2.1` retains the basic Slack control surface",
            "introduced in `v1.5.0`",
            "python3.12",
        ):
            self.assertIn(expected, sec_text)

        v2_text = (repo / "docs/v2-zero-workflow-onboarding.md").read_text(encoding="utf-8")
        self.assertNotIn("4.2.0", v2_text)
        for expected in (
            "# Code Mower v2.0 Zero-Workflow",
            "Verify the v4.2.1 tag and `code-mower==4.2.1`",
            "v4.0 dropped",
            "In `v4.1.0`",
            "As of `v3.0.0`",
            "upgrading an enforced Cloud Gate instance to `v4.2.1` (`v4.0+`",
            'max_budget_usd: "5.00"',
            "since `v4.1.0`",
            "--version 4.2.1\n",
            "--version 4.2.1 --apply\n",
        ):
            self.assertIn(expected, v2_text)

        # allow_root_docs allowlists only README.md and SECURITY.md, and symlinked SECURITY.md fails closed.
        resolved_repo = repo.resolve()
        self.assertEqual(
            render_release._resolve_doc_path(resolved_repo, Path("SECURITY.md"), allow_root_docs=True),
            resolved_repo / "SECURITY.md",
        )
        for forbidden_root in ("CONTRIBUTING.md", "pyproject.toml"):
            self.assertRaisesRegex(
                ValueError, "must be a docs/\\*\\.md file",
                render_release._resolve_doc_path, resolved_repo, Path(forbidden_root), allow_root_docs=True,
            )
        (repo / "SECURITY.md").unlink()
        (repo / "SECURITY.md").symlink_to(repo / "README.md")
        self.assertRaisesRegex(ValueError, "refusing symlinked path", render_release.render, repo, check=True)

    def test_real_repo_security_and_v2_onboarding_leave_zero_stale_pins_on_bump(self) -> None:
        current = release_metadata.load_release_metadata(ROOT).version
        bumped = "99.9.9"
        for rel in ("SECURITY.md", "docs/v2-zero-workflow-onboarding.md"):
            orig = (ROOT / rel).read_text(encoding="utf-8")
            rewritten, findings = render_release._scan_and_rewrite_doc(orig, rel, bumped)
            self.assertTrue(findings, f"expected active pins to be detected in {rel}")
            self.assertNotIn(current, rewritten, f"unrewritten {current!r} remained in {rel}")
            self.assertIn(bumped, rewritten)
            if rel == "SECURITY.md":
                self.assertIn("latest published 99.x release (current release line: v99.9.9) and `main`.", rewritten)
