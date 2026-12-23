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
