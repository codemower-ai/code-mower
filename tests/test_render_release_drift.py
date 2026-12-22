"""Unit tests for active-doc version drift detection in scripts/render_release.py."""
from __future__ import annotations
import importlib.util, tempfile, unittest  # noqa: E401
from pathlib import Path
import yaml
from code_mower import release_metadata
ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("render_release_drift_mod", ROOT / "scripts/render_release.py")
assert _SPEC and _SPEC.loader
render_release = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(render_release)
class RenderReleaseActiveDocDriftTests(unittest.TestCase):
    def _make_repo(self, version: str = "2.3.0") -> Path:
        td = tempfile.TemporaryDirectory(); self.addCleanup(td.cleanup); repo = Path(td.name)  # noqa: E702
        (repo / "pyproject.toml").write_text(f'[project]\nname = "code-mower"\nversion = "{version}"\n', encoding="utf-8")
        docs = {"notes": "docs/v230-release-notes.md", "qualification": "docs/v230-qualification.md", "runbook": "docs/v230-release-runbook.md", "installation": "docs/install.md", "publication": "docs/pypi-release.md"}
        for rel in docs.values(): (repo / rel).parent.mkdir(parents=True, exist_ok=True); (repo / rel).write_text("synthetic\n", encoding="utf-8")  # noqa: E701, E702
        marker = f"{render_release.START}\nplaceholder\n{render_release.END}\n"
        for rel in ("README.md", "docs/install.md", "docs/pypi-release.md"): (repo / rel).write_text(marker, encoding="utf-8")  # noqa: E701
        manifest = {"schema": release_metadata.SCHEMA, "version": version, "previous_version": "2.2.0", "previous_wheel_sha256": "a" * 64, "tag": f"v{version}", "package_spec": f"code-mower=={version}", "stage": "stable", "python": {"minimum": "3.12", "tested": ["3.12"]}, "documents": docs, "required_modules": ["release_metadata.py"], "required_docs": list(docs.values()), "rehearsal_schema": "code_mower.release_rehearsal.v1"}
        (repo / release_metadata.MANIFEST_PATH).write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        render_release.render(repo, check=False)
        return repo
    def test_current_repo_passes_active_doc_drift_check(self) -> None: self.assertEqual(render_release.render(ROOT, check=True), [])  # noqa: E701
    def test_stale_current_surface_claims_are_flagged(self) -> None:
        repo = self._make_repo("2.3.0")
        (repo / "README.md").write_text((repo / "README.md").read_text(encoding="utf-8") + "\nSee [`v2.2.0` guide](https://github.com/codemower-ai/code-mower/blob/v2.3.0/docs/quickstart.md) and [v2.2.0](https://github.com/codemower-ai/code-mower/releases/tag/v2.3.0).\n", encoding="utf-8")
        (repo / "docs/guide.md").write_text("## Current v2.2.0 Client Surface\n### What's New In v2.2.0\n## Upgrade to v2.2.0\nAvailable since `code-mower==1.4.0` and present in the current `code-mower==2.2.0`.\n## Migration from legacy v2.1.0 to v2.2.0\nInstall `code-mower==2.2.0` or `code_mower == 2.2.0` or `Code-Mower===2.2.0` or run `code-mower upgrade --fleet --version=2.3.0.post1` or `code-mower fleet upgrade --target-ref v2.2.0`.\ncode-mower worker self-update \\\n  --version 2.2.0\n## v2.2.0 and v2.1.0 Client Guide (since v1.5.0)\nMust print code-mower 2.2.0, `--reusable-ref \"v2.2.0\"`, `--reusable-ref='v2.2.0'`, `code-mower upgrade --pin v2.2.0`, `code-mower upgrade --to-version 2.2.0`, `CODE_MOWER_STANDALONE_REF=\"v2.2.0\"`, `RELEASE_VERSION=2.2.0`, and `release_identity.py --tag v2.2.0`.\nConfirm `v2.2.0` is published before using the `v2.2.0` pin; Live `v2.2.0` deployment posture.\nInstall from PyPI: `code-mower==2.3.0.post1` or `code-mower==2.3.0rc1`.\nUsers upgraded since the 2.0 release, install `code-mower==2.2.0`.\nRun on your host (for example, macOS) to install `code-mower==2.2.0`.\n- For example, `code-mower==2.2.0`\n- Install `code-mower==2.2.0`\n### Historical Notes\npip install code-mower==1.4.2\n### Current Setup\npip install code-mower==2.2.0\nCODE_MOWER_IMAGE=code-mower-runtime:v2.3.0-rc1\nStart here (v2.2.0):\nhttps://github.com/codemower-ai/code-mower/blob/v2.2.0/docs/quickstart.md\nRemains available in current `v2.2.0` and current **v2.2.0**.\n## Stable Release Procedure\nThe following v1.4.2 publication commands are historical evidence, not the v2.2.0 sequence.\nApply the [v2.2.0 qualification contract](v220-qualification.md).\n\nInstall `code-mower==1.4.2`.\n### Current Instructions\nInstall `code-mower==2.2.0`.\n#### Historical Sub-example\nInstall `code-mower==1.4.2`.\n#### Active Follow-up\nInstall `code-mower==2.2.0`.\n### Legacy Details\nInstall `code-mower==1.4.2`.\n## Active Note\nWe are building on the platform; see [v2.2.0](https://github.com/codemower-ai/code-mower/releases/tag/v2.2.0).\n## Install Guide\nWe retain prior logs as historical evidence.\n\nInstall `code-mower==2.2.0`.\n", encoding="utf-8")
        for rel, body in (("docs/v2-zero-workflow-onboarding.md", "Verify `code-mower==2.2.0`.\n"), ("docs/verification.md", "Install `code-mower==2.2.0`.\n"), ("docs/operator-contract-v1.md", "Install `code-mower==2.2.0`.\n"), ("docs/note-then-active.md", "# Setup\nHistorical: v1.4.0 used old runners.\n\n## Install\nInstall `code-mower==2.2.0`.\n")): (repo / rel).write_text(body, encoding="utf-8")  # noqa: E701
        hits = render_release.find_active_doc_version_drift(repo, "2.3.0")
        self.assertEqual((len(hits), any("stale cli-version '2.2.0'" in h for h in hits), any("stale release-var '2.2.0'" in h for h in hits), any("stale upgrade-version '2.3.0.post1'" in h for h in hits), any("note-then-active.md" in h for h in hits), any("1.4.2" in h for h in hits)), (49, True, True, True, True, False))
        with self.assertRaisesRegex(ValueError, "active-doc version drift detected"): render_release.render(repo, check=True)  # noqa: E701
    def test_excluded_paths_and_historical_mentions_are_allowed(self) -> None:
        repo = self._make_repo("2.3.0")
        for rel in ("docs/archive/old.md", "docs/v220-release-notes.md", "docs/release-history.md"): (repo / rel).parent.mkdir(parents=True, exist_ok=True); (repo / rel).write_text("Install `code-mower==2.2.0`.\n## Current v2.2.0\n", encoding="utf-8")  # noqa: E701, E702
        (repo / "docs/guide.md").write_text("## Python v3.12.0\n## Node v20.0.0\n## Codex v0.166.0\n## Upgrade Codex v0.166.0\n## Current Python v3.12.0 Setup\nAvailable since `code-mower==1.4.0` and present in `code-mower==2.3.0`.\nThe current published baseline is\n[v2.2.0](https://github.com/codemower-ai/code-mower/releases/tag/v2.2.0).\nLegacy flag (deprecated in [v2.2.0](https://github.com/codemower-ai/code-mower/releases/tag/v2.2.0), introduced in `v1.5.0`).\nFor example, `code-mower==2.2.0`.\ne.g. `code-mower==2.2.0` or MCP SDK 2.2.0 or `foo-code-mower==2.2.0` or `other-tool --version 2.2.0` or `other-tool --target-ref v2.2.0` or `gh workflow run x.yml --ref v2.2.0` or `docker build --tag v2.2.0` or `other-tool --pin v2.2.0`.\n## v1.4.2 Historical Runbook\n### Child Step\npip install code-mower==1.4.2\n", encoding="utf-8")
        self.assertEqual((render_release.find_active_doc_version_drift(repo, "2.3.0", previous_version="2.2.0"), render_release.render(repo, check=True)), ([], []))
if __name__ == "__main__": unittest.main()  # noqa: E701
