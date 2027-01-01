"""Candidate identity, artifact tampering and pre-tag qualification regressions."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from packaging.version import Version
import yaml

from code_mower import __version__, release_metadata, release_readiness

ROOT = Path(__file__).resolve().parents[1]
CURRENT_RELEASE = release_metadata.load_release_metadata(ROOT)
CURRENT_VERSION = CURRENT_RELEASE.version
CURRENT_TAG = CURRENT_RELEASE.tag
CURRENT_NOTES = CURRENT_RELEASE.documents["notes"]
CURRENT_QUALIFICATION = CURRENT_RELEASE.documents["qualification"]
CURRENT_RUNBOOK = CURRENT_RELEASE.documents["runbook"]
CURRENT_QUALIFICATION_DOC_NAME = Path(CURRENT_QUALIFICATION).relative_to("docs").as_posix()
_PARSED_CURRENT = Version(CURRENT_VERSION)
NEXT_SYNTHETIC_VERSION = f"{_PARSED_CURRENT.major}.{_PARSED_CURRENT.minor + 1}.0"
NEXT_SYNTHETIC_TAG = f"v{NEXT_SYNTHETIC_VERSION}"
NEXT_SYNTHETIC_SPEC = f"code-mower=={NEXT_SYNTHETIC_VERSION}"
NEXT_SYNTHETIC_MISMATCH_VERSION = f"{_PARSED_CURRENT.major}.{_PARSED_CURRENT.minor + 1}.1"
spec = importlib.util.spec_from_file_location("release_candidate", ROOT / "scripts/release_candidate.py")
candidate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(candidate)
spec = importlib.util.spec_from_file_location("rehearse_release", ROOT / "scripts/rehearse_release.py")
rehearsal = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"release_candidate": candidate}):
    spec.loader.exec_module(rehearsal)
spec = importlib.util.spec_from_file_location("render_release", ROOT / "scripts/render_release.py")
release_renderer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_renderer)
SHA = "a" * 40


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dist = Path(self.temp.name)
        with zipfile.ZipFile(self.dist / candidate.NAMES[0], "w") as archive:
            archive.writestr(f"code_mower-{CURRENT_VERSION}.dist-info/METADATA",
                             f"Name: code-mower\nVersion: {CURRENT_VERSION}\nRequires-Dist: PyYAML>=6.0\nRequires-Dist: packaging>=23.2\n")
            for module in candidate.MODULES:
                archive.writestr("code_mower/" + module, b"synthetic")
            for doc in candidate.DOCS:
                archive.writestr(f"code_mower-{CURRENT_VERSION}.data/data/share/code-mower/docs/" + doc, b"synthetic")
        with tarfile.open(self.dist / candidate.NAMES[1], "w:gz") as archive:
            for path in (["src/code_mower/" + m for m in candidate.MODULES] +
                         ["docs/" + d for d in candidate.DOCS]):
                info = tarfile.TarInfo(f"code_mower-{CURRENT_VERSION}/" + path)
                info.size = 9
                archive.addfile(info, io.BytesIO(b"synthetic"))
        self.manifest = {"schema": candidate.SCHEMA, "version": CURRENT_VERSION, "source_sha": SHA,
                         "kind": "candidate", "release_pr": 42,
                         "artifacts": {name: candidate.digest(self.dist / name) for name in candidate.NAMES},
                         "inventory": candidate.inspect(self.dist)}
        self.write_manifest()

    def write_manifest(self):
        (self.dist / "candidate.json").write_text(json.dumps(self.manifest))

    def test_exact_pair_passes_but_wrong_source_and_rehearsal_cannot_publish(self):
        candidate.verify(self.dist, SHA, candidate=True)
        with self.assertRaisesRegex(ValueError, "SHA mismatch"):
            candidate.verify(self.dist, "b" * 40, candidate=True)
        self.manifest["kind"] = "rehearsal"
        self.write_manifest()
        candidate.verify(self.dist, SHA)
        with self.assertRaisesRegex(ValueError, "pre-merge"):
            candidate.verify(self.dist, SHA, candidate=True)

    def test_digest_change_or_extra_distribution_refused(self):
        with (self.dist / candidate.NAMES[0]).open("ab") as stream:
            stream.write(b"tampered")
        with self.assertRaisesRegex(ValueError, "digest"):
            candidate.verify(self.dist, SHA)
        (self.dist / "unexpected.whl").write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "unexpected distribution"):
            candidate.verify(self.dist, SHA)

    def test_inventories_must_match_even_if_digests_are_updated(self):
        with zipfile.ZipFile(self.dist / candidate.NAMES[0], "a") as archive:
            archive.writestr("code_mower/extra.py", b"extra")
        self.manifest["artifacts"][candidate.NAMES[0]] = candidate.digest(self.dist / candidate.NAMES[0])
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, "inventory"):
            candidate.verify(self.dist, SHA)

    def test_private_inventory_refused(self):
        with zipfile.ZipFile(self.dist / candidate.NAMES[0], "a") as archive:
            archive.writestr("code_mower/.code-mower/private.json", b"synthetic")
        with self.assertRaisesRegex(ValueError, "private archive"):
            candidate.inspect(self.dist)

    def test_mixed_extra_marker_cannot_hide_a_default_dependency(self):
        wheel = self.dist / candidate.NAMES[0]
        with zipfile.ZipFile(wheel) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        files[f"code_mower-{CURRENT_VERSION}.dist-info/METADATA"] += (
            b'Requires-Dist: slack-sdk; python_version >= "3.12" or extra == "coworker"\n'
        )
        with zipfile.ZipFile(wheel, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        with self.assertRaisesRegex(ValueError, "base dependencies"):
            candidate.inspect(self.dist)

    def test_dirty_or_wrong_checkout_does_not_build(self):
        for outputs in (("b" * 40,), (SHA, " M README.md")):
            with self.subTest(outputs=outputs), patch.object(candidate, "run", side_effect=outputs), \
                    patch.object(candidate.subprocess, "run") as build:
                with self.assertRaises(ValueError):
                    candidate.build(ROOT, self.dist / "new", SHA, None)
                build.assert_not_called()


class RehearsalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dist = Path(self.temp.name)
        # A future version uses the manifest's wheel identity, not the current release key.
        self.wheel = f"code_mower-{NEXT_SYNTHETIC_VERSION}-py3-none-any.whl"
        self.manifest = {"source_sha": SHA, "artifacts": {self.wheel: "b" * 64}}
        self.evidence = {"schema": candidate.REHEARSAL_SCHEMA, "status": "pass",
                         "source_sha": SHA, "artifact_sha256": "b" * 64,
                         "checks": list(candidate.REHEARSAL_CHECKS)}

    def verify(self):
        (self.dist / "rehearsal.json").write_text(json.dumps(self.evidence))
        return candidate.verify_rehearsal(self.dist, self.manifest)

    def test_wheel_identity_is_derived_from_manifest_for_later_versions(self):
        self.assertEqual(self.verify(), self.evidence)

    def test_missing_or_ambiguous_wheel_has_clear_identity_error(self):
        for artifacts in ({}, {self.wheel: "b" * 64, "another.whl": "c" * 64}):
            with self.subTest(artifacts=artifacts):
                self.manifest["artifacts"] = artifacts
                with self.assertRaisesRegex(ValueError, "identity requires exactly one wheel"):
                    self.verify()

    def test_every_named_check_is_required_even_with_overall_pass(self):
        self.assertEqual(len(candidate.GRAPHIFY_CHECKS), 3)
        for name in candidate.REHEARSAL_CHECKS:
            with self.subTest(name=name):
                self.evidence["checks"] = [c for c in candidate.REHEARSAL_CHECKS if c != name]
                with self.assertRaisesRegex(ValueError, "missing required rehearsal checks"):
                    self.verify()

    def test_wrong_identity_or_failure_cannot_qualify(self):
        for field, value, error in (
            ("schema", "unknown", "identity"), ("status", "fail", "status"),
            ("source_sha", "c" * 40, "source SHA"), ("artifact_sha256", "c" * 64, "digest"),
            ("checks", None, "checks"), ("checks", [{"not": "a check"}], "checks"),
        ):
            with self.subTest(field=field), patch.dict(self.evidence, {field: value}):
                with self.assertRaisesRegex(ValueError, error):
                    self.verify()


class CanaryCandidateEquivalenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.prior = self.root / "prior"
        self.final = self.root / "final"
        self.prior_sha = "a" * 40
        self.final_sha = "b" * 40
        self._write_candidate(self.prior, self.prior_sha, 100)
        self._write_candidate(
            self.final, self.final_sha, 101,
            changes={
                "code_mower/audit_publication.py": b"final audit publication",
                f"code_mower-{CURRENT_VERSION}.data/data/share/code-mower/docs/{CURRENT_QUALIFICATION_DOC_NAME}":
                    b"final qualification",
                f"code_mower-{CURRENT_VERSION}.dist-info/METADATA": self._metadata(b"final description"),
                f"code_mower-{CURRENT_VERSION}.dist-info/RECORD": b"final record",
            },
        )

    @staticmethod
    def _metadata(description=b"prior description"):
        return (f"Name: code-mower\nVersion: {CURRENT_VERSION}\nSummary: stable\n"
                "Requires-Dist: PyYAML>=6.0\nRequires-Dist: packaging>=23.2\n\n").encode("utf-8") + description

    def _wheel_files(self):
        files = {
            f"code_mower-{CURRENT_VERSION}.dist-info/METADATA": self._metadata(),
            f"code_mower-{CURRENT_VERSION}.dist-info/RECORD": b"prior record",
            f"code_mower-{CURRENT_VERSION}.dist-info/entry_points.txt":
                b"[console_scripts]\ncode-mower=code_mower.cli:main\n",
            "code_mower/audit_publication.py": b"prior audit publication",
            "code_mower/release_readiness.py": b"prior release readiness",
            "code_mower/campaign_adapters.py": b"paid canary surface",
            "code_mower/templates/workflows/local-audit-publication.yml.j2": b"prior template",
            "code_mower/templates/workflows/trailer-comment-labeler.yml.j2": b"prior template",
        }
        files.update({"code_mower/" + module: b"stable required module"
                      for module in candidate.MODULES})
        files.update({f"code_mower-{CURRENT_VERSION}.data/data/share/code-mower/docs/" + doc:
                      b"stable documentation" for doc in candidate.DOCS})
        return files

    def _write_candidate(self, path, sha, release_pr, changes=None):
        path.mkdir()
        files = self._wheel_files()
        files.update(changes or {})
        with zipfile.ZipFile(path / candidate.NAMES[0], "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
        with tarfile.open(path / candidate.NAMES[1], "w:gz") as archive:
            for member in (["src/code_mower/" + name for name in candidate.MODULES] +
                           ["docs/" + name for name in candidate.DOCS]):
                info = tarfile.TarInfo(f"code_mower-{CURRENT_VERSION}/" + member)
                info.size = len(b"synthetic")
                archive.addfile(info, io.BytesIO(b"synthetic"))
        manifest = {
            "schema": candidate.SCHEMA,
            "version": candidate.VERSION,
            "source_sha": sha,
            "kind": "candidate",
            "release_pr": release_pr,
            "artifacts": {name: candidate.digest(path / name) for name in candidate.NAMES},
            "inventory": candidate.inspect(path),
        }
        (path / "candidate.json").write_text(json.dumps(manifest))

    def compare(self):
        with patch.object(candidate, "run", return_value="") as ancestry:
            result = candidate.compare_canary_surface(
                self.prior, self.final, self.prior_sha, self.final_sha, ROOT)
        ancestry.assert_called_once_with(
            "git", "merge-base", "--is-ancestor", self.prior_sha, self.final_sha, cwd=ROOT)
        return result

    def test_closed_non_canary_delta_passes_with_explicit_attestation(self):
        result = self.compare()
        self.assertEqual(result["schema"], candidate.CANARY_EQUIVALENCE_SCHEMA)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["prior_release_pr"], 100)
        self.assertEqual(result["final_release_pr"], 101)
        self.assertTrue(result["metadata_headers_unchanged"])
        self.assertTrue(result["required_canary_members_unchanged"])
        self.assertEqual(result["changed_wheel_members"], sorted({
            "code_mower/audit_publication.py",
            f"code_mower-{CURRENT_VERSION}.data/data/share/code-mower/docs/{CURRENT_QUALIFICATION_DOC_NAME}",
            f"code_mower-{CURRENT_VERSION}.dist-info/METADATA",
            f"code_mower-{CURRENT_VERSION}.dist-info/RECORD",
        }))
        self.assertEqual(set(result["changed_wheel_member_sha256"]),
                         set(result["changed_wheel_members"]))
        for digests in result["changed_wheel_member_sha256"].values():
            self.assertRegex(digests["prior"], r"^[0-9a-f]{64}$")
            self.assertRegex(digests["final"], r"^[0-9a-f]{64}$")
            self.assertNotEqual(digests["prior"], digests["final"])

    def test_operational_member_or_inventory_change_fails_closed(self):
        for name, content, error in (
            ("code_mower/campaign_adapters.py", b"changed provider path", "paid-canary surface"),
            ("code_mower/new_dynamic_loader.py", b"new member", "member inventory"),
        ):
            with self.subTest(name=name):
                final = self.root / ("bad-" + name.rsplit("/", 1)[-1])
                self._write_candidate(final, self.final_sha, 101, changes={name: content})
                with patch.object(candidate, "run", return_value=""), \
                        self.assertRaisesRegex(ValueError, error):
                    candidate.compare_canary_surface(
                        self.prior, final, self.prior_sha, self.final_sha, ROOT)

    def test_metadata_header_change_fails_closed(self):
        final = self.root / "bad-metadata"
        metadata = self._metadata(b"final description").replace(b"Summary: stable", b"Summary: changed")
        self._write_candidate(final, self.final_sha, 101, changes={
            f"code_mower-{CURRENT_VERSION}.dist-info/METADATA": metadata,
            f"code_mower-{CURRENT_VERSION}.dist-info/RECORD": b"final record",
        })
        with patch.object(candidate, "run", return_value=""), \
                self.assertRaisesRegex(ValueError, "metadata headers"):
            candidate.compare_canary_surface(
                self.prior, final, self.prior_sha, self.final_sha, ROOT)


class WorkflowBindingTests(unittest.TestCase):
    def setUp(self):
        self.candidate_steps = yaml.safe_load((ROOT / ".github/workflows/release-candidate.yml").read_text())["jobs"]["candidate"]["steps"]
        steps = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]["build-distributions"]["steps"]
        self.publish = next(step["run"] for step in steps if "gh run download" in step.get("run", ""))

    def test_candidate_exact_workflow_sha_and_first_attempt_before_checkout(self):
        validation, *following = self.candidate_steps
        self.assertIn("actions/checkout@", following[0]["uses"])
        self.assertNotIn("uses", validation)
        environment = {"GITHUB_REF": "refs/heads/main", "SOURCE_SHA": SHA,
                       "GITHUB_SHA": SHA, "GITHUB_RUN_ATTEMPT": "1", "RELEASE_PR": "1033"}
        for overrides, passed in (
            ({}, True), ({"GITHUB_SHA": "b" * 40}, False),
            ({"GITHUB_RUN_ATTEMPT": "2"}, False), ({"GITHUB_RUN_ATTEMPT": ""}, False),
            ({"GITHUB_REF": "refs/heads/other"}, False), ({"SOURCE_SHA": "main"}, False),
            ({"RELEASE_PR": "0"}, False),
        ):
            with self.subTest(overrides=overrides):
                result = subprocess.run(["/bin/bash", "-c", validation["run"]],
                                        env={**environment, **overrides}, capture_output=True)
                self.assertEqual(result.returncode == 0, passed)

    def test_publication_rejects_wrong_run_identity_before_downloading(self):
        before_download = self.publish.split("gh run download", 1)[0]
        code, = re.findall(r"<<'PY'\n(.*?)\nPY", before_download, re.S)
        run = {"path": ".github/workflows/release-candidate.yml", "event": "workflow_dispatch",
               "head_branch": "main", "head_sha": SHA, "run_attempt": 1,
               "status": "completed", "conclusion": "success",
               "repository": {"full_name": "codemower-ai/code-mower"}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "run.json"
            def validate():
                path.write_text(json.dumps(run))
                with patch.object(sys, "argv", ["-", str(path)]), patch.dict(os.environ, SOURCE_SHA=SHA):
                    exec(compile(code, "release.yml run identity", "exec"), {})
            validate()
            for field, bad in (("path", "other.yml"), ("event", "push"), ("head_branch", "other"),
                               ("head_sha", "b" * 40), ("run_attempt", 2), ("run_attempt", "1"),
                               ("run_attempt", True),
                               ("status", "in_progress"), ("conclusion", "failure"),
                               ("repository", {"full_name": "someone/fork"})):
                with self.subTest(field=field, bad=bad), patch.dict(run, {field: bad}):
                    with self.assertRaises(AssertionError):
                        validate()
            for field in ("head_sha", "run_attempt"):
                value = run.pop(field)
                with self.subTest(missing=field), self.assertRaises(KeyError):
                    validate()
                run[field] = value

    def test_publication_requires_verified_artifacts_and_named_rehearsal_before_copy(self):
        steps = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]["build-distributions"]["steps"]
        names = [step.get("name", "") for step in steps]
        dependency_step = steps[names.index("Install candidate verification dependencies")]
        verify_step = names.index("Retrieve and verify the qualified candidate without rebuilding")
        self.assertLess(names.index("Install candidate verification dependencies"), verify_step)
        self.assertIn("python -m pip install", dependency_step["run"])
        self.assertIn("PyYAML>=6.0", dependency_step["run"])
        self.assertIn("packaging>=23.2", dependency_step["run"])
        self.assertNotIn(CURRENT_RELEASE.distribution_names[0], self.publish)
        self.assertNotIn("python -m build", self.publish)
        verification = self.publish.index("python scripts/release_candidate.py verify")
        self.assertIn("--require-candidate", self.publish[verification:])
        evidence = self.publish.index("verify_rehearsal(Path('candidate'), candidate)")
        self.assertLess(verification, evidence)
        self.assertLess(evidence, self.publish.index("cp candidate/*.whl"))

    def test_ci_exercises_the_installed_wheel_without_claiming_a_candidate(self):
        jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
        job = jobs["release_rehearsal"]
        self.assertEqual(job["steps"][0]["with"]["ref"], "${{ env.SOURCE_SHA }}")
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("python scripts/release_candidate.py build", commands)
        self.assertIn('python scripts/rehearse_release.py --dist "$RUNNER_TEMP/rehearsal-dist"', commands)
        self.assertNotIn("--release-pr", commands)
        self.assertIn("release_rehearsal", jobs["package"]["needs"])
        package_step = jobs["package"]["steps"][0]
        self.assertEqual(package_step["env"]["REHEARSAL_RESULT"], "${{ needs.release_rehearsal.result }}")
        self.assertIn('test "$REHEARSAL_RESULT" = "success"', package_step["run"])

    def test_release_workflow_never_reads_mutable_candidate_variable_and_keeps_publish_disabled_by_default(self):
        raw = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertNotIn("CODE_MOWER_CANDIDATE_RUN_ID", raw)
        parsed = yaml.safe_load(raw)
        triggers = parsed.get("on", parsed.get(True))
        candidate_input = triggers["workflow_dispatch"]["inputs"]["candidate_run_id"]
        self.assertIs(candidate_input["required"], True)
        self.assertEqual(candidate_input["type"], "string")
        self.assertEqual(
            parsed["jobs"]["publish-testpypi"]["if"],
            "${{ (github.event_name == 'workflow_dispatch' && inputs.publish_testpypi == true) "
            "|| (github.event_name == 'release' && vars.CODE_MOWER_TESTPYPI_PUBLISH == 'true') }}",
        )
        self.assertEqual(
            parsed["jobs"]["publish-pypi"]["if"],
            "${{ (github.event_name == 'workflow_dispatch' && inputs.publish_pypi == true) "
            "|| (github.event_name == 'release' && vars.CODE_MOWER_PYPI_PUBLISH == 'true') }}",
        )
        runbook = (ROOT / "docs/pypi-release.md").read_text(encoding="utf-8")
        self.assertIn("## Release-Event Candidate Binding", runbook)
        self.assertIn("scripts/release_candidate.py resolve-run", runbook)
        self.assertIn("GitHub Release creation cannot race", runbook)
        self.assertEqual(
            release_readiness._incomplete_documented_dispatches(
                raw,
                {
                    CURRENT_RUNBOOK: (
                        f'gh workflow run release.yml --repo "$REPO" --ref {CURRENT_TAG} '
                        '-f expected_sha="$RELEASE_SHA" -f publish_pypi=false'
                    )
                },
            ),
            [f"{CURRENT_RUNBOOK} dispatch 1 omits -f candidate_run_id="],
        )

    @staticmethod
    def _build_verified_candidate_fixture(dist: Path, sha: str, release_pr: int = 42) -> None:
        dist.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(dist / candidate.NAMES[0], "w") as archive:
            archive.writestr(
                f"code_mower-{candidate.VERSION}.dist-info/METADATA",
                f"Name: code-mower\nVersion: {candidate.VERSION}\n"
                "Requires-Dist: PyYAML>=6.0\nRequires-Dist: packaging>=23.2\n",
            )
            for module in candidate.MODULES:
                archive.writestr("code_mower/" + module, b"synthetic")
            for doc in candidate.DOCS:
                archive.writestr(
                    f"code_mower-{candidate.VERSION}.data/data/share/code-mower/docs/" + doc,
                    b"synthetic",
                )
        with tarfile.open(dist / candidate.NAMES[1], "w:gz") as archive:
            for path in (
                ["src/code_mower/" + m for m in candidate.MODULES]
                + ["docs/" + d for d in candidate.DOCS]
            ):
                info = tarfile.TarInfo(f"code_mower-{candidate.VERSION}/" + path)
                info.size = 9
                archive.addfile(info, io.BytesIO(b"synthetic"))
        artifacts = {name: candidate.digest(dist / name) for name in candidate.NAMES}
        manifest = {
            "schema": candidate.SCHEMA,
            "version": candidate.VERSION,
            "source_sha": sha,
            "kind": "candidate",
            "release_pr": release_pr,
            "artifacts": artifacts,
            "inventory": candidate.inspect(dist),
        }
        (dist / "candidate.json").write_text(json.dumps(manifest), encoding="utf-8")
        rehearsal_evidence = {
            "schema": candidate.REHEARSAL_SCHEMA,
            "status": "pass",
            "source_sha": sha,
            "artifact_sha256": artifacts[candidate.NAMES[0]],
            "checks": list(candidate.REHEARSAL_CHECKS),
        }
        (dist / "rehearsal.json").write_text(json.dumps(rehearsal_evidence), encoding="utf-8")

    @staticmethod
    def _make_run(run_id: int, head_sha: str, **overrides) -> dict:
        entry = {
            "id": run_id,
            "path": ".github/workflows/release-candidate.yml",
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": head_sha,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "repository": {"full_name": "codemower-ai/code-mower"},
        }
        entry.update(overrides)
        return entry

    def _run_publish_step(
        self,
        *,
        event_name: str,
        source_sha: str,
        input_candidate_run_id: str,
        runs_pages: list[dict],
        runs_by_id: dict[int, dict],
        candidate_fixtures: dict[int, Path],
        release_pr_sha: str,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path, list[list[str]]]:
        temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp_dir, True)
        workspace = temp_dir / "workspace"
        workspace.mkdir()
        (workspace / "scripts").symlink_to(ROOT / "scripts")
        runner_temp = temp_dir / "runner_temp"
        runner_temp.mkdir()
        bin_dir = temp_dir / "bin"
        bin_dir.mkdir()
        state_file = temp_dir / "gh_state.json"
        log_file = temp_dir / "gh_calls.jsonl"
        state_file.write_text(
            json.dumps(
                {
                    "runs_pages": runs_pages,
                    "runs_by_id": {str(k): v for k, v in runs_by_id.items()},
                    "candidate_fixtures": {str(k): str(v) for k, v in candidate_fixtures.items()},
                    "release_pr_sha": release_pr_sha,
                    "source_sha": source_sha,
                }
            ),
            encoding="utf-8",
        )
        python_shim = bin_dir / "python"
        python_shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        python_shim.chmod(python_shim.stat().st_mode | stat.S_IXUSR)

        gh_stub = bin_dir / "gh"
        gh_stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, shutil, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "state = json.loads(Path(os.environ['GH_STUB_STATE']).read_text(encoding='utf-8'))\n"
            "with Path(os.environ['GH_STUB_LOG']).open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "if args[:3] == ['api', '--paginate', '--slurp']:\n"
            "    endpoint = args[3]\n"
            "    expected = (\n"
            "        'repos/codemower-ai/code-mower/actions/workflows/release-candidate.yml/runs'\n"
            "        f'?head_sha={state[\"source_sha\"]}&event=workflow_dispatch&branch=main&status=success&per_page=100'\n"
            "    )\n"
            "    if endpoint != expected:\n"
            "        sys.exit(f'unexpected runs endpoint: {endpoint}')\n"
            "    print(json.dumps(state['runs_pages']))\n"
            "elif args[:1] == ['api'] and len(args) == 2:\n"
            "    prefix = 'repos/codemower-ai/code-mower/actions/runs/'\n"
            "    if not args[1].startswith(prefix):\n"
            "        sys.exit(f'unexpected api endpoint: {args[1]}')\n"
            "    run_id = args[1][len(prefix):]\n"
            "    if run_id not in state['runs_by_id']:\n"
            "        sys.exit(f'unknown run id: {run_id}')\n"
            "    print(json.dumps(state['runs_by_id'][run_id]))\n"
            "elif args[:2] == ['run', 'download']:\n"
            "    run_id = args[2]\n"
            "    target = Path(args[args.index('--dir') + 1])\n"
            "    src = Path(state['candidate_fixtures'][run_id])\n"
            "    target.mkdir(parents=True, exist_ok=True)\n"
            "    for item in src.iterdir():\n"
            "        shutil.copy2(item, target / item.name)\n"
            "elif args[:2] == ['pr', 'view']:\n"
            "    print(json.dumps({'state': 'MERGED', 'mergeCommit': {'oid': state['release_pr_sha']}}))\n"
            "else:\n"
            "    sys.exit(f'unexpected gh invocation: {args}')\n",
            encoding="utf-8",
        )
        gh_stub.chmod(gh_stub.stat().st_mode | stat.S_IXUSR)

        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "PYTHONPATH": str(ROOT),
            "GITHUB_REPOSITORY": "codemower-ai/code-mower",
            "RUNNER_TEMP": str(runner_temp),
            "GH_TOKEN": "synthetic-token",
            "EVENT_NAME": event_name,
            "INPUT_CANDIDATE_RUN_ID": input_candidate_run_id,
            "SOURCE_SHA": source_sha,
            "GH_STUB_STATE": str(state_file),
            "GH_STUB_LOG": str(log_file),
        }
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            ["/bin/bash", "-c", self.publish],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
        )
        calls = (
            [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
            if log_file.exists()
            else []
        )
        return result, workspace, calls

    def test_release_event_consumes_exact_candidate_without_stale_variable_or_timing_window(self):
        prior_sha = "1" * 40
        target_sha = "2" * 40
        stale_run = self._make_run(35679417608, prior_sha)
        failed_run = self._make_run(40229873296, target_sha, conclusion="failure")
        rerun_attempt2 = self._make_run(40229873295, target_sha, run_attempt=2)
        target_run = self._make_run(40229873297, target_sha)

        fixture_root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, fixture_root, True)
        target_fixture = fixture_root / "target"
        self._build_verified_candidate_fixture(target_fixture, target_sha, release_pr=1122)

        # 1. Release event succeeds with exact release-specific candidate even when a stale
        #    prior-release candidate exists in API results and in a stale env variable.
        result, workspace, calls = self._run_publish_step(
            event_name="release",
            source_sha=target_sha,
            input_candidate_run_id="",
            runs_pages=[
                {"total_count": 4, "workflow_runs": [stale_run, failed_run, rerun_attempt2]},
                {"total_count": 4, "workflow_runs": [target_run]},
            ],
            runs_by_id={35679417608: stale_run, 40229873297: target_run},
            candidate_fixtures={40229873297: target_fixture},
            release_pr_sha=target_sha,
            extra_env={"CODE_MOWER_CANDIDATE_RUN_ID": "35679417608"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            sorted(p.name for p in (workspace / "dist").iterdir()),
            sorted(candidate.NAMES),
        )
        for name in candidate.NAMES:
            self.assertEqual(
                candidate.digest(workspace / "dist" / name),
                candidate.digest(target_fixture / name),
            )
        download_calls = [c for c in calls if c[:2] == ["run", "download"]]
        self.assertEqual(len(download_calls), 1)
        self.assertEqual(download_calls[0][2], "40229873297")
        self.assertFalse(any("35679417608" in arg for call in calls for arg in call))

        # 2. Release event with ONLY a stale prior-release candidate fails closed before download.
        result_stale, workspace_stale, calls_stale = self._run_publish_step(
            event_name="release",
            source_sha=target_sha,
            input_candidate_run_id="",
            runs_pages=[{"total_count": 3, "workflow_runs": [stale_run, failed_run, rerun_attempt2]}],
            runs_by_id={35679417608: stale_run},
            candidate_fixtures={},
            release_pr_sha=target_sha,
        )
        self.assertNotEqual(result_stale.returncode, 0)
        self.assertIn("no eligible attempt-1 immutable candidate run", result_stale.stderr)
        self.assertFalse((workspace_stale / "dist").exists())
        self.assertEqual([c for c in calls_stale if c[:2] == ["run", "download"]], [])

        # 3. Release event with ambiguous multiple attempt-1 candidates for the same SHA fails closed.
        duplicate_target_run = self._make_run(40229873299, target_sha)
        result_ambig, workspace_ambig, calls_ambig = self._run_publish_step(
            event_name="release",
            source_sha=target_sha,
            input_candidate_run_id="",
            runs_pages=[{"total_count": 2, "workflow_runs": [target_run, duplicate_target_run]}],
            runs_by_id={40229873297: target_run, 40229873299: duplicate_target_run},
            candidate_fixtures={40229873297: target_fixture},
            release_pr_sha=target_sha,
        )
        self.assertNotEqual(result_ambig.returncode, 0)
        self.assertIn("ambiguous immutable candidate runs", result_ambig.stderr)
        self.assertFalse((workspace_ambig / "dist").exists())
        self.assertEqual([c for c in calls_ambig if c[:2] == ["run", "download"]], [])

        # 3b. Release event with truncated/incomplete API pagination (total_count > returned runs)
        #     fails closed before download even though page 1 contains one valid candidate.
        result_trunc, workspace_trunc, calls_trunc = self._run_publish_step(
            event_name="release",
            source_sha=target_sha,
            input_candidate_run_id="",
            runs_pages=[{"total_count": 2, "workflow_runs": [target_run]}],
            runs_by_id={40229873297: target_run},
            candidate_fixtures={40229873297: target_fixture},
            release_pr_sha=target_sha,
        )
        self.assertNotEqual(result_trunc.returncode, 0)
        self.assertIn("incomplete or inconsistent workflow runs response", result_trunc.stderr)
        self.assertFalse((workspace_trunc / "dist").exists())
        self.assertEqual([c for c in calls_trunc if c[:2] == ["run", "download"]], [])

        # 4. Manual workflow_dispatch rejects a stale candidate_run_id before download.
        result_dispatch_stale, _, calls_dispatch_stale = self._run_publish_step(
            event_name="workflow_dispatch",
            source_sha=target_sha,
            input_candidate_run_id="35679417608",
            runs_pages=[],
            runs_by_id={35679417608: stale_run},
            candidate_fixtures={},
            release_pr_sha=target_sha,
        )
        self.assertNotEqual(result_dispatch_stale.returncode, 0)
        self.assertEqual([c for c in calls_dispatch_stale if c[:2] == ["run", "download"]], [])

        # 5. Manual workflow_dispatch without candidate_run_id fails closed before any gh call.
        result_dispatch_empty, _, calls_dispatch_empty = self._run_publish_step(
            event_name="workflow_dispatch",
            source_sha=target_sha,
            input_candidate_run_id="",
            runs_pages=[{"total_count": 1, "workflow_runs": [target_run]}],
            runs_by_id={40229873297: target_run},
            candidate_fixtures={40229873297: target_fixture},
            release_pr_sha=target_sha,
        )
        self.assertNotEqual(result_dispatch_empty.returncode, 0)
        self.assertEqual(calls_dispatch_empty, [])

        # 6. Manual workflow_dispatch with explicit valid candidate_run_id consumes it directly.
        result_dispatch_ok, workspace_dispatch_ok, calls_dispatch_ok = self._run_publish_step(
            event_name="workflow_dispatch",
            source_sha=target_sha,
            input_candidate_run_id="40229873297",
            runs_pages=[],
            runs_by_id={40229873297: target_run},
            candidate_fixtures={40229873297: target_fixture},
            release_pr_sha=target_sha,
        )
        self.assertEqual(result_dispatch_ok.returncode, 0, result_dispatch_ok.stderr)
        self.assertEqual(
            sorted(p.name for p in (workspace_dispatch_ok / "dist").iterdir()),
            sorted(candidate.NAMES),
        )
        self.assertEqual([c for c in calls_dispatch_ok if c[:2] == ["api", "--paginate"]], [])

    def test_create_github_release_next_action_verifies_unique_matching_candidate_before_release_create(self):
        payload = release_readiness.render_release_readiness(ROOT)
        action = next(a for a in payload["next_actions"] if a["id"] == "create-github-release")
        command = action["command"]
        target_sha = "3" * 40
        other_sha = "4" * 40
        target_run = self._make_run(40229873297, target_sha)
        duplicate_run = self._make_run(40229873299, target_sha)
        stale_run = self._make_run(35679417608, other_sha)

        fixture_root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, fixture_root, True)
        good_dir = fixture_root / "good-candidate"
        wrong_sha_dir = fixture_root / "wrong-sha-candidate"
        self._build_verified_candidate_fixture(good_dir, target_sha, release_pr=1122)
        self._build_verified_candidate_fixture(wrong_sha_dir, other_sha, release_pr=1100)
        notes_file = fixture_root / "notes.md"
        notes_file.write_text("# Release Notes\n", encoding="utf-8")

        def run_release_create(
            *,
            candidate_dir: Path,
            candidate_run_id: str,
            release_sha: str,
            runs_pages: list[dict],
            api_exit_code: int = 0,
            tag_commit_sha: str | None = None,
            tag_api_exit_code: int = 0,
        ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
            temp_dir = Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, temp_dir, True)
            workspace = temp_dir / "workspace"
            workspace.mkdir()
            (workspace / "scripts").symlink_to(ROOT / "scripts")
            bin_dir = temp_dir / "bin"
            bin_dir.mkdir()
            state_file = temp_dir / "gh_state.json"
            log_file = temp_dir / "gh_calls.jsonl"
            state_file.write_text(
                json.dumps(
                    {
                        "runs_pages": runs_pages,
                        "release_sha": release_sha,
                        "api_exit_code": api_exit_code,
                        "tag_commit_sha": release_sha if tag_commit_sha is None else tag_commit_sha,
                        "tag_api_exit_code": tag_api_exit_code,
                        "release_tag": payload["release_tag"],
                    }
                ),
                encoding="utf-8",
            )
            python_shim = bin_dir / "python"
            python_shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            python_shim.chmod(python_shim.stat().st_mode | stat.S_IXUSR)

            gh_stub = bin_dir / "gh"
            gh_stub.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "state = json.loads(Path(os.environ['GH_STUB_STATE']).read_text(encoding='utf-8'))\n"
                "with Path(os.environ['GH_STUB_LOG']).open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps(args) + '\\n')\n"
                "if args[:3] == ['api', '--paginate', '--slurp']:\n"
                "    print(json.dumps(state['runs_pages']))\n"
                "    sys.exit(state['api_exit_code'])\n"
                "elif args[:1] == ['api'] and args[1] == f\"repos/codemower-ai/code-mower/commits/refs/tags/{state['release_tag']}\":\n"
                "    print(state['tag_commit_sha'])\n"
                "    sys.exit(state['tag_api_exit_code'])\n"
                "elif args[:2] == ['variable', 'set']:\n"
                "    pass\n"
                "elif args[:2] == ['variable', 'get']:\n"
                "    print('false')\n"
                "elif args[:2] == ['release', 'view']:\n"
                "    sys.exit(1)\n"
                "elif args[:2] == ['release', 'create']:\n"
                "    pass\n"
                "else:\n"
                "    sys.exit(f'unexpected gh invocation: {args}')\n",
                encoding="utf-8",
            )
            gh_stub.chmod(gh_stub.stat().st_mode | stat.S_IXUSR)
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "PYTHONPATH": str(ROOT),
                "CANDIDATE_DIR": str(candidate_dir),
                "CANDIDATE_RUN_ID": candidate_run_id,
                "RELEASE_SHA": release_sha,
                "GITHUB_RELEASE_NOTES": str(notes_file),
                "GH_STUB_STATE": str(state_file),
                "GH_STUB_LOG": str(log_file),
            }
            res = subprocess.run(
                ["/bin/bash", "-c", command],
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
            )
            calls = (
                [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
                if log_file.exists()
                else []
            )
            return res, calls

        # 1. Unique matching attempt-1 candidate succeeds and reaches gh release create.
        ok, ok_calls = run_release_create(
            candidate_dir=good_dir,
            candidate_run_id="40229873297",
            release_sha=target_sha,
            runs_pages=[{"total_count": 2, "workflow_runs": [stale_run, target_run]}],
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(len([c for c in ok_calls if c[:2] == ["release", "create"]]), 1)

        # 2. Ambiguous multiple attempt-1 candidates fail closed before gh release create.
        ambig, ambig_calls = run_release_create(
            candidate_dir=good_dir,
            candidate_run_id="40229873297",
            release_sha=target_sha,
            runs_pages=[{"total_count": 2, "workflow_runs": [target_run, duplicate_run]}],
        )
        self.assertNotEqual(ambig.returncode, 0)
        self.assertEqual([c for c in ambig_calls if c[:2] == ["release", "create"]], [])

        # 3. Resolved candidate run ID mismatch fails closed before gh release create.
        mismatch, mismatch_calls = run_release_create(
            candidate_dir=good_dir,
            candidate_run_id="35679417608",
            release_sha=target_sha,
            runs_pages=[{"total_count": 2, "workflow_runs": [stale_run, target_run]}],
        )
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertEqual([c for c in mismatch_calls if c[:2] == ["release", "create"]], [])

        # 4. Candidate directory from a different SHA fails closed before any gh call.
        bad_dir, bad_dir_calls = run_release_create(
            candidate_dir=wrong_sha_dir,
            candidate_run_id="40229873297",
            release_sha=target_sha,
            runs_pages=[{"total_count": 1, "workflow_runs": [target_run]}],
        )
        self.assertNotEqual(bad_dir.returncode, 0)
        self.assertEqual(bad_dir_calls, [])

        # 5. Incomplete API pagination (valid page-1 JSON but non-zero gh api exit)
        #    must fail closed before gh release create even without pipefail.
        partial_api, partial_calls = run_release_create(
            candidate_dir=good_dir,
            candidate_run_id="40229873297",
            release_sha=target_sha,
            runs_pages=[{"total_count": 1, "workflow_runs": [target_run]}],
            api_exit_code=1,
        )
        self.assertNotEqual(partial_api.returncode, 0)
        self.assertEqual([c for c in partial_calls if c[:2] == ["release", "create"]], [])

        # 6. Remote release tag pointing to another commit SHA fails closed before gh release create.
        tag_mismatch, tag_mismatch_calls = run_release_create(
            candidate_dir=good_dir,
            candidate_run_id="40229873297",
            release_sha=target_sha,
            runs_pages=[{"total_count": 1, "workflow_runs": [target_run]}],
            tag_commit_sha=other_sha,
        )
        self.assertNotEqual(tag_mismatch.returncode, 0)
        self.assertEqual([c for c in tag_mismatch_calls if c[:2] == ["release", "create"]], [])

        # 7. Missing/unresolvable remote release tag fails closed before gh release create.
        tag_err, tag_err_calls = run_release_create(
            candidate_dir=good_dir,
            candidate_run_id="40229873297",
            release_sha=target_sha,
            runs_pages=[{"total_count": 1, "workflow_runs": [target_run]}],
            tag_commit_sha=target_sha,
            tag_api_exit_code=1,
        )
        self.assertNotEqual(tag_err.returncode, 0)
        self.assertEqual([c for c in tag_err_calls if c[:2] == ["release", "create"]], [])

        # 8. Truncated first-page-only JSON (exit 0 but total_count > distinct runs)
        #    fails closed before gh release create.
        trunc_json, trunc_calls = run_release_create(
            candidate_dir=good_dir,
            candidate_run_id="40229873297",
            release_sha=target_sha,
            runs_pages=[{"total_count": 2, "workflow_runs": [target_run]}],
        )
        self.assertNotEqual(trunc_json.returncode, 0)
        self.assertEqual([c for c in trunc_calls if c[:2] == ["release", "create"]], [])


class CandidateRunResolutionTests(unittest.TestCase):
    @staticmethod
    def _run(run_id: int, head_sha: str = SHA, **overrides) -> dict:
        row = {
            "id": run_id,
            "path": ".github/workflows/release-candidate.yml",
            "event": "workflow_dispatch",
            "head_branch": "main",
            "head_sha": head_sha,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "repository": {"full_name": "codemower-ai/code-mower"},
        }
        row.update(overrides)
        return row

    def test_selects_unique_attempt_1_candidate_ignoring_stale_and_invalid_runs(self):
        prior_sha = "b" * 40
        pages = [
            {
                "total_count": 10,
                "workflow_runs": [
                    self._run(101, head_sha=prior_sha),
                    self._run(102, run_attempt=2),
                    self._run(103, run_attempt=True),
                    self._run(104, conclusion="failure"),
                    self._run(105, status="in_progress"),
                    self._run(106, head_branch="release-branch"),
                    self._run(107, event="push"),
                    self._run(108, path=".github/workflows/other.yml"),
                    self._run(109, repository={"full_name": "someone/fork"}),
                    self._run(True),
                ],
            },
            {
                "total_count": 10,
                "workflow_runs": [
                    self._run(202, head_sha=SHA),
                    # Identical duplicate across page boundary deduplicates cleanly.
                    self._run(202, head_sha=SHA),
                ],
            },
        ]
        resolved = candidate.resolve_candidate_run(pages, SHA)
        self.assertEqual(resolved["candidate_run_id"], 202)
        self.assertEqual(resolved["source_sha"], SHA)
        self.assertEqual(resolved["run_attempt"], 1)

    def test_rejects_stale_only_ambiguous_conflicting_duplicate_and_bad_sha(self):
        with self.assertRaisesRegex(ValueError, "no eligible attempt-1"):
            candidate.resolve_candidate_run(
                {"total_count": 1, "workflow_runs": [self._run(101, head_sha="b" * 40)]},
                SHA,
            )
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            candidate.resolve_candidate_run(
                {"total_count": 2, "workflow_runs": [self._run(201), self._run(202)]},
                SHA,
            )
        with self.assertRaisesRegex(ValueError, "conflicting duplicate"):
            candidate.resolve_candidate_run(
                [
                    {"total_count": 1, "workflow_runs": [self._run(201, run_attempt=1)]},
                    {"total_count": 1, "workflow_runs": [self._run(201, run_attempt=2)]},
                ],
                SHA,
            )
        with self.assertRaisesRegex(ValueError, "full source SHA"):
            candidate.resolve_candidate_run(
                {"total_count": 1, "workflow_runs": [self._run(201)]},
                "not-a-sha",
            )

    def test_rejects_incomplete_or_missing_total_count_responses(self):
        # First page of a larger result set (valid JSON, omitted page 2).
        with self.assertRaisesRegex(ValueError, "incomplete or inconsistent"):
            candidate.resolve_candidate_run(
                {"total_count": 2, "workflow_runs": [self._run(202)]},
                SHA,
            )
        # Duplicate run ID cannot satisfy total_count > distinct run IDs.
        with self.assertRaisesRegex(ValueError, "incomplete or inconsistent"):
            candidate.resolve_candidate_run(
                {"total_count": 2, "workflow_runs": [self._run(202), self._run(202)]},
                SHA,
            )
        # Non-int/boolean run ID cannot satisfy total_count.
        with self.assertRaisesRegex(ValueError, "incomplete or inconsistent"):
            candidate.resolve_candidate_run(
                {"total_count": 2, "workflow_runs": [self._run(202), self._run(True)]},
                SHA,
            )
        # Multi-page shift where a later page reports a larger total_count than distinct IDs.
        with self.assertRaisesRegex(ValueError, "incomplete or inconsistent"):
            candidate.resolve_candidate_run(
                [
                    {"total_count": 1, "workflow_runs": [self._run(202)]},
                    {"total_count": 2, "workflow_runs": [self._run(202)]},
                ],
                SHA,
            )
        # Inconsistent total_count smaller than returned distinct IDs.
        with self.assertRaisesRegex(ValueError, "incomplete or inconsistent"):
            candidate.resolve_candidate_run(
                {"total_count": 0, "workflow_runs": [self._run(202)]},
                SHA,
            )
        # Missing or non-integer total_count fails closed.
        for bad_page in (
            {"workflow_runs": [self._run(202)]},
            {"total_count": None, "workflow_runs": [self._run(202)]},
            {"total_count": True, "workflow_runs": [self._run(202)]},
            {"total_count": "1", "workflow_runs": [self._run(202)]},
            {"total_count": -1, "workflow_runs": [self._run(202)]},
        ):
            with self.subTest(bad_page=bad_page), self.assertRaisesRegex(
                ValueError, "missing integer total_count"
            ):
                candidate.resolve_candidate_run(bad_page, SHA)
        # Empty page list fails closed.
        with self.assertRaisesRegex(ValueError, "contains no pages"):
            candidate.resolve_candidate_run([], SHA)

    def test_cli_resolve_run_prints_id_only_and_fails_closed_on_stale_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_path = Path(tmp) / "runs.json"
            runs_path.write_text(
                json.dumps(
                    [
                        {
                            "total_count": 2,
                            "workflow_runs": [self._run(101, head_sha="b" * 40), self._run(202)],
                        }
                    ]
                ),
                encoding="utf-8",
            )
            ok = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/release_candidate.py"),
                    "resolve-run",
                    "--runs",
                    str(runs_path),
                    "--source-sha",
                    SHA,
                    "--id-only",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(ok.stdout.strip(), "202")

            ok_stdin = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/release_candidate.py"),
                    "resolve-run",
                    "--runs",
                    "-",
                    "--source-sha",
                    SHA,
                    "--id-only",
                ],
                input=runs_path.read_text(encoding="utf-8"),
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok_stdin.returncode, 0, ok_stdin.stderr)
            self.assertEqual(ok_stdin.stdout.strip(), "202")

            runs_path.write_text(
                json.dumps([{"total_count": 1, "workflow_runs": [self._run(101, head_sha="b" * 40)]}]),
                encoding="utf-8",
            )
            bad = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/release_candidate.py"),
                    "resolve-run",
                    "--runs",
                    str(runs_path),
                    "--source-sha",
                    SHA,
                    "--id-only",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("Candidate refused", bad.stderr)


class OfflineGuardTests(unittest.TestCase):
    def test_graph_exception_only_allows_transport_disabled_fixture_git_reads(self):
        repository = "/synthetic/repository"
        environment = {"GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
                       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        prefix = ["git", "-C", repository, "--no-optional-locks"]
        for event, args, allowed in (
            ("subprocess.Popen", ["git", prefix + ["rev-parse", "HEAD"], None, environment], True),
            ("subprocess.Popen", ["git", prefix + ["fetch"], None, environment], False),
            ("subprocess.Popen", ["git", prefix + ["config", "x", "y"], None, environment], False),
            ("subprocess.Popen", ["git", prefix + ["cat-file", "--batch"], None, {}], False),
            ("subprocess.Popen", ["git", ["git", "-C", "/other", "rev-parse"], None, environment], False),
            ("subprocess.Popen", ["sh", ["sh", "-c", "true"], None, environment], False),
            ("socket.__new__", [], False), ("os.system", ["true"], False),
            ("os.posix_spawn", ["/bin/sh", [], {}], False),
        ):
            with self.subTest(event=event, args=args):
                # Audit events alone exercise the guard without launching any child.
                code = rehearsal.installed_code(f"sys.audit({event!r}, *{args!r})", repository)
                result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True)
                self.assertEqual(result.returncode == 0, allowed)


class VersionNeutralReleaseMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        documents = {
            "notes": CURRENT_NOTES,
            "qualification": CURRENT_QUALIFICATION,
            "runbook": CURRENT_RUNBOOK,
            "installation": "docs/install.md",
            "publication": "docs/pypi-release.md",
        }
        required_docs = [*documents.values(), "docs/slack-setup.md"]
        for relative in required_docs:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic\n")
        marker_region = (
            f"{release_renderer.START}\nstale\n{release_renderer.END}\n"
        )
        (self.root / "README.md").write_text(marker_region)
        (self.root / "docs/install.md").write_text(marker_region)
        (self.root / "docs/pypi-release.md").write_text(marker_region)
        self.manifest = {
            "schema": release_metadata.SCHEMA,
            "version": NEXT_SYNTHETIC_VERSION,
            "previous_version": CURRENT_VERSION,
            "previous_wheel_sha256": "a" * 64,
            "tag": NEXT_SYNTHETIC_TAG,
            "package_spec": NEXT_SYNTHETIC_SPEC,
            "stage": "candidate",
            "python": {"minimum": "3.13", "tested": ["3.13", "3.14"]},
            "documents": documents,
            "required_modules": ["release_metadata.py"],
            "required_docs": required_docs,
            "rehearsal_schema": "code_mower.release_rehearsal.v1",
        }
        (self.root / release_metadata.MANIFEST_PATH).write_text(
            yaml.safe_dump(self.manifest, sort_keys=False)
        )

    def test_future_release_identity_and_artifact_names_come_from_manifest(self):
        metadata = release_metadata.load_release_metadata(self.root)
        self.assertEqual(metadata.tag, NEXT_SYNTHETIC_TAG)
        self.assertEqual(metadata.package_spec, NEXT_SYNTHETIC_SPEC)
        self.assertEqual(
            metadata.distribution_names,
            (
                f"code_mower-{NEXT_SYNTHETIC_VERSION}-py3-none-any.whl",
                f"code_mower-{NEXT_SYNTHETIC_VERSION}.tar.gz",
            ),
        )

    def test_renderer_updates_regions_and_check_detects_drift(self):
        changed = release_renderer.render(self.root, check=False)
        self.assertEqual(changed, ["README.md", "docs/install.md", "docs/pypi-release.md"])
        self.assertEqual(release_renderer.render(self.root, check=True), [])
        readme = (self.root / "README.md").read_text()
        self.assertIn(f"Code Mower `{NEXT_SYNTHETIC_TAG}`", readme)
        self.assertIn("Python 3.13 or newer", readme)
        (self.root / "README.md").write_text(
            readme.replace(NEXT_SYNTHETIC_TAG, f"v{NEXT_SYNTHETIC_MISMATCH_VERSION}")
        )
        with self.assertRaisesRegex(ValueError, "README.md"):
            release_renderer.render(self.root, check=True)

    def test_mismatched_tag_or_package_spec_is_rejected(self):
        for field, value in (
            ("tag", f"v{NEXT_SYNTHETIC_MISMATCH_VERSION}"),
            ("package_spec", f"code-mower=={NEXT_SYNTHETIC_MISMATCH_VERSION}"),
        ):
            broken = dict(self.manifest, **{field: value})
            (self.root / release_metadata.MANIFEST_PATH).write_text(
                yaml.safe_dump(broken, sort_keys=False)
            )
            with self.subTest(field=field), self.assertRaisesRegex(
                release_metadata.ReleaseMetadataError, "must match version"
            ):
                release_metadata.load_release_metadata(self.root)


_INVENTORY_HEADER = "| PR | Commit | Change |\n| --- | --- | --- |\n"
_INVENTORY_ROW_RE = re.compile(r"^\| #(\d+) \| `([0-9a-f]{40})` \| ([^|\n]*[^|\s][^|\n]*) \|$")


def _parse_qualification_inventory(qualification: str) -> list[tuple[int, str]]:
    """Fail-closed parser for the strict Source inventory table in qualification docs."""
    start_parts = qualification.split("\n## Source inventory\n")
    if len(start_parts) != 2:
        raise ValueError("qualification doc must contain exactly one '## Source inventory' section")
    end_parts = start_parts[1].split("\n## Required observations\n")
    if len(end_parts) != 2:
        raise ValueError("qualification doc must contain exactly one '## Required observations' section after inventory")
    header_parts = end_parts[0].split(_INVENTORY_HEADER)
    if len(header_parts) != 2:
        raise ValueError("Source inventory must contain exactly one '| PR | Commit | Change |' table header")
    intro, body = header_parts
    counts = re.findall(r"\bthese\s+(\d+)\s+commits?\b", intro)
    if len(counts) != 1 or int(counts[0]) <= 0:
        raise ValueError("Source inventory intro must declare a single positive commit count")
    expected_count = int(counts[0])
    raw_rows = body.rstrip("\n").splitlines()
    if not raw_rows:
        raise ValueError("Source inventory table has no rows")
    rows: list[tuple[int, str]] = []
    seen_prs: set[int] = set()
    seen_shas: set[str] = set()
    for line in raw_rows:
        match = _INVENTORY_ROW_RE.fullmatch(line)
        if not match:
            raise ValueError(f"malformed Source inventory row: {line!r}")
        pr_num, sha = int(match.group(1)), match.group(2)
        if pr_num in seen_prs or sha in seen_shas:
            raise ValueError(f"duplicate Source inventory entry: #{pr_num} {sha}")
        seen_prs.add(pr_num)
        seen_shas.add(sha)
        rows.append((pr_num, sha))
    if len(rows) != expected_count:
        raise ValueError(f"Source inventory declared {expected_count} commits but listed {len(rows)}")
    return rows


class ReleaseContractTests(unittest.TestCase):
    def test_identity_and_readiness(self):
        self.assertEqual(__version__, CURRENT_VERSION)
        metadata = release_metadata.load_release_metadata(ROOT)
        self.assertEqual(metadata.version, __version__)
        self.assertEqual(metadata.stage, "stable")
        self.assertLess(Version(metadata.previous_version), Version(metadata.version))
        self.assertRegex(metadata.previous_wheel_sha256, r"^[0-9a-f]{64}$")
        self.assertIn(
            f"## {metadata.previous_version}",
            (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"),
        )
        self.assertTrue({
            CURRENT_NOTES, CURRENT_QUALIFICATION,
            CURRENT_RUNBOOK, "docs/v2-zero-workflow-onboarding.md",
        }.issubset(metadata.required_docs))
        self.assertTrue(
            {
                "audit_labeler_lib.py",
                "builder_lineage.py",
                "doctor_checks/github_branch.py",
                "doctor_checks/share_safe.py",
                "doctor_checks/container.py",
                "preflight.py",
                "delta_envelope.py",
                "delta_prompt.py",
                "p2_cap.py",
                "p2_graduation.py",
                "p2_gate_bridge.py",
                "companion.py",
                "policy_profiles.py",
                "policy_spec.py",
                "audit_retry.py",
                "antigravity_cli_audit_pr.py",
                "role_eligibility.py",
                "provider_capabilities.py",
                "seeded_corpus_p0p1.py",
                "seeded_corpus_controls.py",
                "fleet_heartbeat.py",
                "worker.py",
                "worker_service.py",
                "stats.py",
                "github_app/state_store.py",
                "github_app/worker_api.py",
                "onboarding_v2.py",
                "auto_approve.py",
                "integration_plugins.py",
                "shadow_graduation.py",
                "smoke.py",
                "doctor_checks/policy_v2.py",
                "github_app/audit_dispatch.py",
                "github_app/owner_and_fix_ops.py",
                "decisions.py",
                "mcp_server.py",
                "reviewer_spend.py",
                "claude_cli_environment.py",
                "provider_runners/process.py",
                "container_entrypoint.py",
                "github_app/cli.py",
                "github_app/dispatcher.py",
                "github_app/reconciler.py",
                "acp/client.py",
                "acp/validation.py",
                "acp/telemetry.py",
                "cloud_client/operations.py",
                "control_surface_summary.py",
                "control_surface_session_summary.schema.json",
                "control_surface_session_summary.fixture-manifest.json",
            }.issubset(metadata.required_modules)
        )
        self.assertNotIn("policy_sync.py", metadata.required_modules)
        self.assertNotIn("board.py", metadata.required_modules)
        self.assertNotIn("board_service.py", metadata.required_modules)
        self.assertFalse((ROOT / "src/code_mower/policy_sync.py").exists())
        self.assertEqual(release_renderer.render(ROOT, check=True), [])
        self.assertEqual(release_readiness.render_release_readiness(ROOT)["status"], "pass")

    def test_removing_exact_candidate_qualification_or_moving_tag_first_blocks(self):
        text = (ROOT / CURRENT_RUNBOOK).read_text()
        for bad in (
            text.replace("## 3. Qualify the exact candidate", "## Removed qualification"),
            text.replace(f'git tag -a {CURRENT_TAG} "$RELEASE_SHA"', "tag removed"),
            text.replace("aggregate campaign ACU", "unspecified budget"),
            text.replace(
                "capability-gated lifecycle-summary",
                "unspecified capability qualification",
            ),
        ):
            with self.subTest(text=bad[:10]), patch.object(release_readiness, "_read_text_if_exists", return_value=bad):
                order, assertions = release_readiness._candidate_runbook_checks(ROOT)
                self.assertTrue(order or assertions)

    def test_minor_release_contract_keeps_scope_and_observations_explicit(self):
        runbook = (ROOT / CURRENT_RUNBOOK).read_text(encoding="utf-8")
        qualification = (ROOT / CURRENT_QUALIFICATION).read_text(encoding="utf-8")
        notes = (ROOT / CURRENT_NOTES).read_text(encoding="utf-8")
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        for marker in (
            "fresh install without uv or pipx",
            f"upgrade from v{CURRENT_RELEASE.previous_version}",
            "remote observer",
            "safe init",
            "basic Slack lifecycle",
            "bounded private Slack telemetry canary",
            "metadata-only",
            "24 hours",
            "two independent installation",
            "scripts/release_candidate.py resolve-run",
            "tests/lineage_consumer_fixtures.py",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, runbook)
        self.assertNotIn("CODE_MOWER_CANDIDATE_RUN_ID", runbook)
        self.assertIn(f"v{CURRENT_RELEASE.previous_version}", qualification)
        self.assertRegex(changelog, rf"(?m)^## {re.escape(CURRENT_VERSION)}\b")
        entry = re.split(rf"(?m)^## {re.escape(CURRENT_VERSION)}\b", changelog, maxsplit=1)[1].split("\n## ", 1)[0]
        inventory = _parse_qualification_inventory(qualification)
        inventory_prs = {pr for pr, _ in inventory}
        wheel_digest_re = rf"(?i)\bwheel\b[^`\n]*`{re.escape(CURRENT_RELEASE.previous_wheel_sha256)}`"
        for document in (qualification, notes, runbook):
            self.assertRegex(document, wheel_digest_re)
        for label, document in (("changelog", entry), ("notes", notes), ("runbook", runbook)):
            with self.subTest(document=label):
                refs = {int(n) for n in re.findall(r"#(\d+)", document)}
                self.assertTrue(inventory_prs.issubset(refs))

    def test_qualification_inventory_parser_fails_closed(self):
        valid = (
            "# vx.y.z qualification\n\n"
            "## Source inventory\n\n"
            "Require v0.1.0 (#1, `" + "0" * 40 + "`) and these 2\ncommits in the release ancestry.\n\n"
            "| PR | Commit | Change |\n"
            "| --- | --- | --- |\n"
            f"| #10 | `{'a' * 40}` | First change |\n"
            f"| #11 | `{'b' * 40}` | Second change |\n\n"
            "## Required observations\n"
        )
        self.assertEqual(_parse_qualification_inventory(valid), [(10, "a" * 40), (11, "b" * 40)])
        for label, bad, pattern in (
            ("missing_section", valid.replace("## Source inventory", "## Other"), "Source inventory"),
            ("empty_table", valid.replace(f"| #10 | `{'a' * 40}` | First change |\n| #11 | `{'b' * 40}` | Second change |\n", ""), "no rows"),
            ("malformed_sha", valid.replace("a" * 40, "a" * 7), "malformed"),
            ("empty_change", valid.replace("First change", "   "), "malformed"),
            ("extra_column", valid.replace("First change", "First | extra"), "malformed"),
            ("count_mismatch", valid.replace("these 2", "these 3"), "declared 3"),
            ("duplicate_pr", valid.replace("| #11 |", "| #10 |"), "duplicate"),
            ("duplicate_sha", valid.replace("b" * 40, "a" * 40), "duplicate"),
        ):
            with self.subTest(case=label), self.assertRaisesRegex(ValueError, pattern):
                _parse_qualification_inventory(bad)

    def test_v230_historical_release_record_stays_intact(self):
        """Immutable published v2.3.0 release docs remain reconciled across future releases."""
        runbook = (ROOT / "docs/v230-release-runbook.md").read_text(encoding="utf-8")
        qualification = (ROOT / "docs/v230-qualification.md").read_text(encoding="utf-8")
        notes = (ROOT / "docs/v230-release-notes.md").read_text(encoding="utf-8")
        entry = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("## 2.3.0", 1)[1].split("\n## ", 1)[0]
        self.assertIn("upgrade from v2.2.0", runbook)
        self.assertIn("v2.2.0 (#1418", qualification)
        expected = {
            1408, 1421, 1422, 1423, 1424, 1425, 1426, 1427,
            1428, 1429, 1430, 1432, 1433, 1434, 1435, 1436, 1437,
        }
        inventory = re.findall(r"^\| #(\d+) \| `([0-9a-f]{40})` \|", qualification, re.M)
        self.assertEqual(len(inventory), 17)
        self.assertEqual(len({sha for _, sha in inventory}), 17)
        self.assertEqual({int(pr) for pr, _ in inventory}, expected)
        for document in (qualification, notes, runbook):
            for identity in (
                "4820e59f0f52025ab45f8cb1622d8156dcbed0a9",
                "25f67a89acfbf5bdd2a950eb5575c27b771dfd1061d5f3991304481b2b9c967c",
                "9f5901bf93550684b07b153c3de8ecb7d059bce052ac8fd9d263d17e6cab5b47",
            ):
                self.assertIn(identity, document)
        allowed_issues = {1284, 1420}
        for document in (entry, notes):
            refs = {int(n) for n in re.findall(r"#(\d+)", document) if int(n) not in {1418}}
            self.assertEqual(refs - allowed_issues, expected)
            self.assertTrue(allowed_issues.issubset(refs))
        runbook_refs = {
            int(n) for n in re.findall(r"#(\d+)", runbook)
            if int(n) not in {978, 1063, 1104, 1418}
        }
        self.assertEqual(runbook_refs - allowed_issues, expected)
        self.assertTrue(allowed_issues.issubset(runbook_refs))
        for tok in (
            "github_app/auth.py", "github_app/reconciler.py", "github_app/webhook.py",
            "policy_spec.py", ".code-mower/policy.yml", "POST /policy-sync",
            "CODE_MOWER_POLICY_SYNC_TOKEN", "auto_merge", "CODE_MOWER_GITHUB_APP_INSTALLATION_IDS",
            "--allow-worker-clone-tokens", "CODE_MOWER_GITHUB_APP_ALLOW_WORKER_CLONE_TOKENS",
            "POST /worker/claim", "code-mower worker pair", "publication.include_structured_findings",
            "worker_service.py", "UV_NO_CACHE=1", "p2_gate_bridge.py", "doctor_fleet.py",
            "audit_labeler_lib.py", "scripts/classify_ci_scope.py",
            "code-mower calibration bench", "tests/lineage_consumer_fixtures.py",
            "scripts/release_candidate.py resolve-run", "compatible with v2.2.0",
        ):
            with self.subTest(tok=tok):
                self.assertIn(tok, qualification)

    def test_later_versions_do_not_revert_to_building_at_publication(self):
        with patch.object(release_readiness, "_python_package_version", return_value=CURRENT_VERSION):
            payload = release_readiness.render_release_readiness(ROOT)
        checks = {c["id"]: c for c in payload["checks"]}
        for name in ("distribution-build-and-verify", "post-merge-release-runbook-ordered",
                     "post-merge-release-runbook-asserted", "release-workflow-next-actions-dispatchable"):
            with self.subTest(check=name):
                self.assertEqual(checks[name]["status"], "pass")
        ordered = checks["post-merge-release-runbook-ordered"]["detail"]
        asserted = checks["post-merge-release-runbook-asserted"]["detail"]
        self.assertEqual(ordered["release_tag"], CURRENT_TAG)
        self.assertIn(CURRENT_RUNBOOK, ordered["required_commands"][0])
        self.assertNotIn(f"gh release create {CURRENT_TAG}", ordered["required_commands"])
        self.assertEqual(asserted["required_assertions"],
                         ["merge SHA and retained artifact binding; explicit owner gates"])
        self.assertEqual(payload["next_actions"][0]["id"], "immutable-candidate-first")
        self.assertIn("gh workflow run release-candidate.yml", payload["next_actions"][0]["command"])
        dispatches = [a for a in payload["next_actions"] if "gh workflow run release.yml" in a["command"]]
        self.assertEqual(len(dispatches), 3)
        for action in dispatches:
            self.assertIn(f"--ref {CURRENT_TAG}", action["command"])
            self.assertIn('-f candidate_run_id="$CANDIDATE_RUN_ID"', action["command"])

    def test_later_versions_still_reject_missing_candidate_runbook_gates(self):
        original = release_readiness._read_text_if_exists
        runbook_path = ROOT / CURRENT_RUNBOOK
        for marker, check_id, detail in (
            ("## 3. Qualify the exact candidate", "post-merge-release-runbook-ordered", "missing_or_out_of_order"),
            ("aggregate campaign ACU", "post-merge-release-runbook-asserted", "missing_assertions"),
        ):
            def read(path, marker=marker):
                text = original(path)
                return text.replace(marker, "") if path == runbook_path else text
            with self.subTest(marker=marker), \
                    patch.object(release_readiness, "_python_package_version", return_value=CURRENT_VERSION), \
                    patch.object(release_readiness, "_read_text_if_exists", side_effect=read):
                checks = release_readiness.render_release_readiness(ROOT)["checks"]
            check = next(c for c in checks if c["id"] == check_id)
            self.assertEqual(check["status"], "fail")
            self.assertIn(marker, check["detail"][detail])

    def test_readiness_rejects_missing_candidate_workflow_or_integrity_gates(self):
        original = release_readiness._read_text_if_exists
        candidate_path = ROOT / ".github/workflows/release-candidate.yml"
        publication_path = ROOT / ".github/workflows/release.yml"
        for path, marker in (
            (candidate_path, None),
            (candidate_path, '[[ "$GITHUB_SHA" == "$SOURCE_SHA" ]]'),
            (candidate_path, '[[ "$GITHUB_RUN_ATTEMPT" == 1 ]]'),
            (publication_path, "python scripts/release_candidate.py resolve-run"),
            (publication_path, "assert run['head_sha'] == os.environ['SOURCE_SHA']"),
            (publication_path, "assert run['run_attempt'] == 1"),
            (publication_path, "verify_rehearsal(Path('candidate'), candidate)"),
        ):
            def read(selected, path=path, marker=marker):
                text = original(selected)
                return (text.replace(marker, "") if marker else "") if selected == path else text
            with self.subTest(marker=marker), patch.object(release_readiness, "_read_text_if_exists", side_effect=read):
                checks = release_readiness.render_release_readiness(ROOT)["checks"]
            check = next(c for c in checks if c["id"] == "distribution-build-and-verify")
            self.assertEqual(check["status"], "fail")

        def inject_mutable_var(selected):
            text = original(selected)
            return (
                text.replace(
                    "INPUT_CANDIDATE_RUN_ID: ${{ inputs.candidate_run_id }}",
                    "CANDIDATE_RUN_ID: ${{ inputs.candidate_run_id || vars.CODE_MOWER_CANDIDATE_RUN_ID }}",
                )
                if selected == publication_path
                else text
            )

        with patch.object(release_readiness, "_read_text_if_exists", side_effect=inject_mutable_var):
            checks = release_readiness.render_release_readiness(ROOT)["checks"]
        check = next(c for c in checks if c["id"] == "distribution-build-and-verify")
        self.assertEqual(check["status"], "fail")

        def make_candidate_input_optional(selected):
            text = original(selected)
            return (
                text.replace(
                    "      candidate_run_id:\n"
                    "        description: Exact attempt-1 immutable-candidate workflow run ID to publish without rebuilding.\n"
                    "        required: true\n",
                    "      candidate_run_id:\n"
                    "        description: Exact attempt-1 immutable-candidate workflow run ID to publish without rebuilding.\n"
                    "        required: false\n",
                )
                if selected == publication_path
                else text
            )

        with patch.object(
            release_readiness, "_read_text_if_exists", side_effect=make_candidate_input_optional
        ):
            checks = release_readiness.render_release_readiness(ROOT)["checks"]
        check = next(c for c in checks if c["id"] == "distribution-build-and-verify")
        self.assertEqual(check["status"], "fail")

    def test_post_v161_runbooks_require_resolve_run_and_forbid_retired_candidate_variable(self):
        base_text = (ROOT / "docs/v161-release-runbook.md").read_text(encoding="utf-8")
        v162_metadata = release_metadata.ReleaseMetadata(
            version="1.6.2",
            previous_version="1.6.1",
            previous_wheel_sha256="a" * 64,
            tag="v1.6.2",
            package_spec="code-mower==1.6.2",
            stage="stable",
            python_minimum="3.12",
            python_tested=("3.12", "3.13", "3.14"),
            documents={"runbook": "docs/v162-release-runbook.md"},
            required_modules=(),
            required_docs=(),
            rehearsal_schema="code_mower.release_rehearsal.v1",
        )
        upgraded = (
            base_text.replace("v1.6.1", "v1.6.2")
            .replace("upgrade from v1.6.0", "upgrade from v1.6.1")
            .replace("CODE_MOWER_CANDIDATE_RUN_ID", "scripts/release_candidate.py resolve-run")
        )
        with patch.object(release_metadata, "load_release_metadata", return_value=v162_metadata):
            with patch.object(release_readiness, "_read_text_if_exists", return_value=upgraded):
                order, missing = release_readiness._candidate_runbook_checks(ROOT)
            self.assertEqual((order, missing), ([], []))

            missing_resolve = upgraded.replace("scripts/release_candidate.py resolve-run", "")
            with patch.object(release_readiness, "_read_text_if_exists", return_value=missing_resolve):
                _, missing = release_readiness._candidate_runbook_checks(ROOT)
            self.assertIn("scripts/release_candidate.py resolve-run", missing)

            with_retired_var = upgraded + "\nCODE_MOWER_CANDIDATE_RUN_ID\n"
            with patch.object(release_readiness, "_read_text_if_exists", return_value=with_retired_var):
                _, missing = release_readiness._candidate_runbook_checks(ROOT)
            self.assertIn("must not reference retired CODE_MOWER_CANDIDATE_RUN_ID", missing)

    def test_historical_v14_records_are_unchanged(self):
        # Recorded from the parent release-prep baseline. No Git history needed in sdist tests.
        expected = json.loads((ROOT / "tests/fixtures/release_identity/v14-evidence-sha256.json").read_text())
        for name, digest in expected.items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((ROOT / name).read_bytes()).hexdigest(), digest)
