"""Shared constants and helper base class for release hygiene test modules."""

from __future__ import annotations

import json
import hashlib
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from contextlib import nullcontext
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from code_mower import audit_labeler_lib
from code_mower import migration as code_mower_migration
from code_mower import migration_install as code_mower_migration_install
from code_mower import package as code_mower_package
from code_mower import release_metadata
from code_mower import release_readiness
from code_mower import provider_runners

CHECKOUT_V6_PIN = "actions/checkout@df4cb1c069e1874edd31b4311f1884172cec0e10"
CHECKOUT_V7_0_1_PIN = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"

CURRENT_RELEASE = release_metadata.load_release_metadata(ROOT)
CURRENT_VERSION = CURRENT_RELEASE.version
CURRENT_TAG = CURRENT_RELEASE.tag
CURRENT_SPEC = CURRENT_RELEASE.package_spec
CURRENT_WHEEL_NAME = CURRENT_RELEASE.distribution_names[0]

CLOUD_ENDPOINT = "https://cloud.example.invalid"
BOARD_GATE_PROVENANCE = {
    "available": True,
    "head_sha": "b" * 40,
    "clean": True,
    "dirty_entry_count": 0,
}


def _reported_manifest_identity(manifest_bytes: bytes) -> dict:
    """Mirror the producer-owned manifest identity for runbook gate fixtures."""

    manifest = json.loads(manifest_bytes.decode("utf-8"))
    rows = manifest.get("events")
    rows = rows if isinstance(rows, list) else []
    event_ids: list[str] = []
    event_type_counts: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        event_ids.append(str(row.get("event_id") or ""))
        event_type = str(row.get("event_type") or "")
        event_type_counts[event_type] = event_type_counts.get(event_type, 0) + 1
    return {
        "schema": "code_mower.cloudUploadIdentity.v1",
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "event_count": len(event_ids),
        "event_ids": event_ids,
        "event_type_counts": dict(sorted(event_type_counts.items())),
    }


class _ReleaseHygieneBase(unittest.TestCase):
    """Shared helper methods for release hygiene tests (no test_* methods)."""

    def _dispatch_sha_gate_check(self, mutate: Callable[[str], str]) -> dict:
        workflow_path = ROOT / ".github" / "workflows" / "release.yml"
        original = release_readiness._read_text_if_exists

        def read(path: Path) -> str:
            text = original(path)
            return mutate(text) if path == workflow_path else text

        with mock.patch.object(release_readiness, "_read_text_if_exists", read):
            payload = release_readiness.render_release_readiness(ROOT)
        checks = {check["id"]: check for check in payload["checks"]}
        return checks["release-dispatch-sha-gate"]

    def _run_gate_template_decision(
        self,
        *,
        lanes: list[dict[str, str]],
        labels: set[str],
        comments: list[dict[str, object]] | None = None,
        events: list[dict[str, object]] | None = None,
        event_pages: list[list[dict[str, object]]] | None = None,
        head_sha: str = "a" * 40,
        pr_head_sha: str | None = None,
        pr_number: int = 7,
        actions_runs: dict[str, dict[str, object]] | None = None,
        audit_runs: list[dict[str, object]] | None = None,
        commit_pull_requests: dict[str, list[dict[str, object]]] | None = None,
        author_exclusion: dict[str, object] | None = None,
        owner_login: str = "owner",
        env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        template = (
            ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2"
        ).read_text(encoding="utf-8")
        script = template.split(
            'python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n',
            1,
        )[1].split("\n          PY", 1)[0]
        script = textwrap.dedent(script)

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump([{"name": label} for label in sorted(labels)], handle)
            labels_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump([comments or []], handle)
            comments_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump(event_pages if event_pages is not None else [events or []], handle)
            events_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            if __package__:
                from .lineage_consumer_fixtures import complete_pr
            else:
                from lineage_consumer_fixtures import complete_pr
            json.dump(complete_pr(number=pr_number, head=pr_head_sha or head_sha, labels=labels), handle)
            pr_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump(audit_runs or [], handle)
            audit_runs_path = handle.name
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump([], handle)
            commits_path = handle.name

        stdout = StringIO()
        action_patch = nullcontext()
        if actions_runs is not None:
            def fake_github_request(
                method: str,
                path: str,
                *,
                tokens: object,
                body: object = None,
                allow_missing: bool = False,
            ) -> object:
                del body, allow_missing, tokens
                if method != "GET":
                    raise AssertionError(f"unexpected GitHub method: {method}")
                run_prefix = "/repos/owner/repo/actions/runs/"
                if path.startswith(run_prefix):
                    run_id = path.removeprefix(run_prefix)
                    return actions_runs.get(run_id) or {}
                commit_prefix = "/repos/owner/repo/commits/"
                if path.startswith(commit_prefix) and path.endswith("/pulls?per_page=100"):
                    head = path.removeprefix(commit_prefix).removesuffix("/pulls?per_page=100")
                    return (commit_pull_requests or {}).get(head) or []
                raise AssertionError(f"unexpected gh api endpoint: {path}")

            action_patch = ExitStack()
            action_patch.enter_context(
                mock.patch.object(
                    audit_labeler_lib,
                    "github_request_with_fallback",
                    fake_github_request,
                )
            )
            try:
                from tools import audit_labeler_lib as tools_audit_labeler_lib
            except ImportError:
                tools_audit_labeler_lib = None
            if tools_audit_labeler_lib is not None:
                action_patch.enter_context(
                    mock.patch.object(
                        tools_audit_labeler_lib,
                        "github_request_with_fallback",
                        fake_github_request,
                    )
                )
        try:
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "CODE_MOWER_GATE_LANES_JSON": json.dumps(lanes),
                        "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps(
                            {key: value for key, value in (author_exclusion or {"enabled": False}).items() if key != "trailers"}
                        ),
                        "CODE_MOWER_OWNER_LABEL": "needs-owner",
                        "CODE_MOWER_OWNER_SITTING_LABEL": "owner-sitting",
                        "CODE_MOWER_OWNER_LOGIN": owner_login,
                        "CODE_MOWER_GATE_OVERRIDE_LABEL": "gate:override",
                        "CODE_MOWER_DECISION_AUTHORITIES": owner_login,
                        "GITHUB_REPOSITORY": "owner/repo",
                        "GH_TOKEN": "test-token",
                        "HEAD_SHA": head_sha,
                        "PR_NUMBER": str(pr_number),
                        "COMMITS_FILE": commits_path,
                        **(env or {}),
                    },
                ),
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "gate-decision",
                        labels_path,
                        comments_path,
                        events_path,
                        pr_path,
                        audit_runs_path,
                    ],
                ),
                action_patch,
                redirect_stdout(stdout),
            ):
                try:
                    exec(compile(script, "code-mower-gate.yml.j2", "exec"), {})
                except SystemExit as exc:
                    if exc.code not in (0, None):
                        raise
        finally:
            Path(labels_path).unlink(missing_ok=True)
            Path(comments_path).unlink(missing_ok=True)
            Path(events_path).unlink(missing_ok=True)
            Path(pr_path).unlink(missing_ok=True)
            Path(audit_runs_path).unlink(missing_ok=True)
            Path(commits_path).unlink(missing_ok=True)

        result: dict[str, str] = {}
        for line in stdout.getvalue().splitlines():
            key, value = line.split("=", 1)
            result[key] = shlex.split(value)[0]
        return result

    def _bound_actions_body(self, body: str, *, comment_id: int = 1234) -> str:
        return provider_runners.bind_actions_run_comment_id(body, comment_id)

    def _run_mocked_pip_install(
        self,
        returncodes: list[int | str],
        *,
        steps: list[dict[str, object]],
        retry_delay_seconds: float = 0,
    ) -> mock.Mock:
        command = [
            "/tmp/venv/bin/python",
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "code-mower==1.4.2",
        ]

        def fake_run_step(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            result = returncodes.pop(0)
            if result == "timeout":
                raise subprocess.TimeoutExpired(
                    command,
                    180,
                    output="waiting for index",
                    stderr="index timeout",
                )
            returncode = int(result)
            step = {
                "command": list(command),
                "cwd": "/tmp",
                "returncode": returncode,
                "stdout_preview": "",
                "stderr_preview": "No matching distribution found",
            }
            steps.append(step)
            if returncode:
                raise code_mower_migration.RehearsalError("pip lag", steps)
            return subprocess.CompletedProcess(command, 0, "", "")

        with (
            mock.patch.object(
                code_mower_migration_install,
                "_run_rehearsal_step",
                side_effect=fake_run_step,
            ),
            mock.patch("code_mower.migration_install.time.sleep") as sleep,
        ):
            code_mower_migration_install._run_pip_install_with_retries(
                command,
                cwd=Path("/tmp"),
                env=None,
                steps=steps,
                timeout=180,
                attempts=2,
                retry_delay_seconds=retry_delay_seconds,
                package_index=True,
            )
        return sleep

    def _package_index_docs_check(
        self, mutate: Callable[[dict[str, str]], None]
    ) -> dict:
        docs = release_readiness._release_docs(ROOT)
        mutate(docs)
        with mock.patch.object(release_readiness, "_release_docs", return_value=docs):
            payload = release_readiness.render_release_readiness(ROOT)
        checks = {check["id"]: check for check in payload["checks"]}
        return checks["package-index-rehearsal-docs"]

    def _manifest_drift_check(self, mutate: Callable[[dict], None]) -> dict:
        committed = json.loads(
            (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8")
        )
        generated = code_mower_package.normalized_package_manifest(committed)
        mutate(committed)
        with mock.patch.object(
            release_readiness, "_committed_manifest", return_value=committed
        ), mock.patch.object(
            release_readiness.package_module,
            "generate_committed_package_manifest",
            return_value=generated,
        ):
            payload = release_readiness.render_release_readiness(ROOT)
        checks = {check["id"]: check for check in payload["checks"]}
        return checks["committed-package-manifest-matches-generated"]

    def _duplicated_manifest_text(self, replace: str, duplicate: str) -> str:
        text = (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8")
        self.assertIn(replace, text)
        return text.replace(replace, duplicate, 1)

    def _historical_release_readiness(self, docs: dict[str, str] | None = None) -> dict:
        # A historical checkout has no candidate workflow or publication consumer.
        # Changing only its version would still select the current workflow contract.
        docs = release_readiness._release_docs(ROOT) if docs is None else docs
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pyproject.toml").write_text('[project]\nversion = "1.4.2"\n')
            for relative_path, text in docs.items():
                path = repo / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            return release_readiness.render_release_readiness(repo)

    def _runbook_section(self) -> str:
        return release_readiness._document_section(
            (ROOT / "docs" / "pypi-release.md").read_text(encoding="utf-8"),
            f"## v1.4.2 {release_readiness.POST_MERGE_RUNBOOK_HEADING}",
        )

    def _asserted_runbook_check(self, mutate: Callable[[str], str]) -> dict:
        docs = release_readiness._release_docs(ROOT)
        docs["docs/pypi-release.md"] = mutate(docs["docs/pypi-release.md"])
        payload = self._historical_release_readiness(docs)
        checks = {check["id"]: check for check in payload["checks"]}
        return checks["post-merge-release-runbook-asserted"]

    def _run_release_run_gate(self, run: dict, head_branch: str) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet("BUILD_JOBS")
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            stub = scratch / "gh"
            stub.write_text(
                "#!/bin/sh\n"
                f"cat {shlex.quote(str(scratch / 'run.json'))}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            (scratch / "run.json").write_text(json.dumps(run), encoding="utf-8")
            script = scratch / "assert_release_run.py"
            script.write_text(snippet, encoding="utf-8")
            return subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "codemower-ai/code-mower",
                    "4242",
                    "workflow_dispatch",
                    "c0ffee",
                    head_branch,
                    "success",
                    "skipped",
                ],
                capture_output=True,
                text=True,
                env={**os.environ, "PATH": f"{scratch}{os.pathsep}{os.environ['PATH']}"},
            )

    def _release_run_payload(self, head_branch: str) -> dict:
        return {
            "databaseId": 4242,
            "workflowName": "Code Mower Release",
            "headSha": "c0ffee",
            "headBranch": head_branch,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "url": "https://example.invalid/run/4242",
            "jobs": [
                {"name": "release-identity", "conclusion": "success"},
                {"name": "build-distributions", "conclusion": "success"},
                {"name": "verify-distributions", "conclusion": "success"},
                {"name": "publish-testpypi", "conclusion": "success"},
                {"name": "publish-pypi", "conclusion": "skipped"},
            ],
        }

    def _run_release_assets_gate(
        self, mutate: Callable[[Path], None] | None = None
    ) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet('EXPECTED_TITLE = "Code Mower v1.4.2"')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "checkout"
            (checkout / "docs").mkdir(parents=True)
            (checkout / "docs" / "v142-release-notes.md").write_text(
                "Code Mower v1.4.2 release notes\n", encoding="utf-8"
            )

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(checkout), *args],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init")
            git("config", "user.email", "release@example.invalid")
            git("config", "user.name", "Release Bot")
            # This temporary repository must not inherit an operator's global
            # signing settings, which would make tag and commit creation
            # prompt or fail here without saying anything about the runbook.
            git("config", "tag.gpgSign", "false")
            git("config", "commit.gpgSign", "false")
            git("add", "docs/v142-release-notes.md")
            git("commit", "-m", "notes")
            git("tag", "v1.4.2")
            release_sha = git("rev-parse", "HEAD")
            dist = root / "dist"
            dist.mkdir()
            verified_map = {}
            for name in (
                "code_mower-1.4.2-py3-none-any.whl",
                "code_mower-1.4.2.tar.gz",
            ):
                artifact = dist / name
                artifact.write_bytes(name.encode("utf-8"))
                verified_map[name] = hashlib.sha256(
                    artifact.read_bytes()
                ).hexdigest()
            verified_path = root / "pypi-verified-artifacts.json"
            verified_path.write_text(json.dumps(verified_map), encoding="utf-8")
            stub_dir = root / "bin"
            stub_dir.mkdir()
            stub = stub_dir / "gh"
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f'printf \'{{"object": {{"type": "commit", "sha": "{release_sha}"}}}}\'\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)
            if mutate is not None:
                mutate(checkout)
            script = root / "assert_release_assets.py"
            script.write_text(snippet, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(script), "pre-create"],
                cwd=checkout,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
                    "REPO": "codemower-ai/code-mower",
                    "RELEASE_SHA": release_sha,
                    "PYPI_VERIFIED_MAP": str(verified_path),
                    "PROD_DIST_DIR": str(dist),
                    "RELEASE_CHECKOUT": str(checkout),
                },
            )

    def _advance_checkout_head(self, checkout: Path) -> None:
        (checkout / "docs" / "later.md").write_text("later\n", encoding="utf-8")
        for args in (
            ("add", "docs/later.md"),
            ("commit", "-m", "later"),
        ):
            subprocess.run(
                ["git", "-C", str(checkout), *args],
                check=True,
                capture_output=True,
                text=True,
            )

    def _runbook_python_snippet(self, marker: str) -> str:
        snippets = [
            snippet
            for snippet in re.findall(
                r"<<'PY'\n(.*?)\nPY\n", self._runbook_section(), flags=re.DOTALL
            )
            if marker in snippet
        ]
        self.assertEqual(len(snippets), 1, f"expected one snippet with {marker!r}")
        return snippets[0]

    def _run_runbook_snippet(
        self, snippet: str, env: dict[str, str]
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True,
            text=True,
            env={**os.environ, **env},
        )

    def _campaign_watch_payload(self) -> dict:
        return {
            "schema": "code_mower.releaseCampaignWatch.v1",
            "mode": "release-campaign-watch",
            "campaign_id": "campaign-v1.4.2",
            "release_tag": "v1.4.2",
            "package_identity": "code-mower",
            "qualification_context": "cold_install",
            "status": "complete",
            "stop_reason": "complete",
            "providers": [
                {
                    "provider": name,
                    "posture": "required",
                    "state": "complete",
                    "error": None,
                }
                for name in ("claude", "codex")
            ],
        }

    def _campaign_lane_payload(self, provider: str) -> dict:
        lane = {
            "provider": provider,
            "posture": "required",
            "state": "complete",
            "dispatch_mode": "applied",
            "error": None,
            "adoption_result": {
                "schema": "code_mower.adoptionResult.v1",
                "provider": provider,
                "release_tag": "v1.4.2",
                "package_identity": "code-mower",
                "normalized_version": "1.4.2",
                "qualification_context": "cold_install",
                "outcome": "pass",
            },
        }
        if provider == "devin":
            lane["driver"] = "hosted_bridge"
            lane["transport_verified"] = True
            lane["dispatch_ref"] = {"transport_kind": "devin_api_v3"}
        return lane

    def _campaign_status_payload(self) -> dict:
        return {
            "schema": "code_mower.releaseCampaign.v1",
            "campaign_id": "campaign-v1.4.2",
            "release_tag": "v1.4.2",
            "package_identity": "code-mower",
            "package_spec": "code-mower==1.4.2",
            "normalized_version": "1.4.2",
            "qualification_context": "cold_install",
            "package_source": "pypi",
            "repo_slug": "codemower-ai/code-mower",
            "status": "complete",
            "dry_run": False,
            "provider_posture_configured": True,
            "providers": [
                self._campaign_lane_payload(name)
                for name in ("claude", "codex")
            ],
        }

    def _run_campaign_gate(
        self, watch: dict, status: dict
    ) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet("exact_provider_rows")
        with tempfile.TemporaryDirectory() as tmp:
            campaign_dir = Path(tmp)
            (campaign_dir / "watch.json").write_text(
                json.dumps(watch), encoding="utf-8"
            )
            (campaign_dir / "status.json").write_text(
                json.dumps(status), encoding="utf-8"
            )
            return self._run_runbook_snippet(
                snippet, {"CAMPAIGN_DIR": str(campaign_dir)}
            )

    def _board_doctor_report(
        self, repo: str, *, owner_queue: str = "pass", status: str | None = None
    ) -> dict:
        checks = [
            {"id": check_id, "status": "pass"}
            for check_id in (
                "repo.path",
                "github.remote",
                "gate.health",
                "store.events",
                "agent.adapters",
                "spend.timeline",
            )
        ]
        checks.append({"id": "owner.queue", "status": owner_queue})
        return {
            "schema": "code_mower.boardDoctor.v1",
            "repo": repo,
            "status": status or owner_queue,
            "checks": checks,
        }

    def _run_board_doctor_gate(
        self, reports: dict[str, dict]
    ) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet("exact_doctor_checks")
        with tempfile.TemporaryDirectory() as tmp:
            doctor_dir = Path(tmp)
            for port, report in reports.items():
                (doctor_dir / f"{port}.json").write_text(
                    json.dumps(report), encoding="utf-8"
                )
            return self._run_runbook_snippet(
                snippet,
                {
                    "BOARD_DOCTOR_DIR": str(doctor_dir),
                    "BOARD_5332_REPO": "codemower-ai/code-mower",
                    "BOARD_5333_REPO": "private-owner/second",
                },
            )

    def _board_doctor_reports(self, **overrides: dict) -> dict[str, dict]:
        reports = {
            "5332": self._board_doctor_report("codemower-ai/code-mower"),
            "5333": self._board_doctor_report("private-owner/second"),
        }
        reports.update(overrides)
        return reports

    def _cloud_doctor_report(self, checks: list[dict] | None = None, **overrides) -> dict:
        report = {
            "mode": "cloud-doctor",
            "status": "pass",
            "failures": 0,
            "warnings": 1,
            "checks": checks
            if checks is not None
            else [
                {"name": "endpoint", "status": "pass"},
                {"name": "service", "status": "pass"},
                {"name": "token", "status": "pass"},
                {"name": "bundle", "status": "warn"},
            ],
        }
        report.update(overrides)
        return report

    def _run_cloud_doctor_gate(self, report: dict) -> subprocess.CompletedProcess:
        snippet = self._runbook_python_snippet("PASSING_CLOUD_CHECKS")
        with tempfile.TemporaryDirectory() as tmp:
            cloud_dir = Path(tmp)
            (cloud_dir / "doctor.json").write_text(
                json.dumps(report), encoding="utf-8"
            )
            return self._run_runbook_snippet(snippet, {"CLOUD_DIR": str(cloud_dir)})

    def _board_snapshot_fixtures(self) -> tuple[dict, dict, dict, dict]:
        snapshot = {
            "mode": "cloud-board-snapshot",
            "status": "dry_run",
            "repo_slug": "codemower-ai/code-mower",
            "event_count": 1,
            "export": {"event_types": {"board_snapshot": 1}, "included_reports": 0},
            "git": dict(BOARD_GATE_PROVENANCE),
            "upload": {"endpoint": CLOUD_ENDPOINT},
            "doctor": {
                "mode": "cloud-doctor",
                "status": "pass",
                "failures": 0,
                "endpoint": CLOUD_ENDPOINT,
                "checks": [
                    {"name": "endpoint", "status": "pass"},
                    {"name": "service", "status": "skip"},
                    {"name": "token", "status": "pass"},
                    {"name": "bundle", "status": "pass"},
                    {"name": "model-provenance", "status": "pass"},
                ],
            },
        }
        manifest = {
            "schema": "code_mower.cloudBenchmarkBundle.v1",
            "repo_slug": "codemower-ai/code-mower",
            "included_reports": 0,
            "events": [
                {
                    "schema": "code_mower.benchmarkEvent.v1",
                    "event_id": "evt-board-1",
                    "event_type": "board_snapshot",
                    "repo_slug": "codemower-ai/code-mower",
                    "dimensions": {
                        "snapshot_schema": "code_mower.cloudBoardSnapshot.v1",
                        "source_git": dict(BOARD_GATE_PROVENANCE),
                    },
                }
            ],
        }
        preview = {
            "mode": "cloud-upload-dry-run",
            "would_upload": False,
            "requires_yes": True,
            "upload_mode": "metadata_only",
            "report_count": 0,
            "event_count": 1,
            "endpoint": CLOUD_ENDPOINT,
        }
        applied = {
            "mode": "cloud-upload",
            "status": 200,
            "endpoint": CLOUD_ENDPOINT,
        }
        return snapshot, manifest, preview, applied

    def _run_board_snapshot_gate(
        self,
        snapshot: dict,
        manifest: dict,
        preview: dict,
        applied: dict,
        *,
        phase: str = "preflight",
        snapshot_identity: dict | None = None,
        preview_identity: dict | None = None,
        preview_swap: dict | None = None,
        pre_apply_swap: dict | None = None,
        during_apply_swap: dict | None = None,
    ) -> subprocess.CompletedProcess:
        marker = (
            "board snapshot preview is not an acceptable payload"
            if phase == "preflight"
            else "board snapshot upload is not a verified"
        )
        snippet = self._runbook_python_snippet(marker)
        with tempfile.TemporaryDirectory() as tmp:
            cloud_dir = Path(tmp) / "cloud"
            bundle_dir = Path(tmp) / "bundle"
            cloud_dir.mkdir()
            bundle_dir.mkdir()
            (cloud_dir / "doctor.json").write_text(
                json.dumps({"endpoint": CLOUD_ENDPOINT}), encoding="utf-8"
            )
            (cloud_dir / "board-snapshot.json").write_text(
                json.dumps(snapshot), encoding="utf-8"
            )
            (cloud_dir / "board-preview.json").write_text(
                json.dumps(preview), encoding="utf-8"
            )
            (cloud_dir / "board-applied.json").write_text(
                json.dumps(applied), encoding="utf-8"
            )
            manifest_path = bundle_dir / "code-mower-cloud-bundle.json"

            def write_digest(name: str) -> str:
                digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
                (cloud_dir / name).write_text(
                    f"{digest}  {manifest_path}\n", encoding="utf-8"
                )
                return digest

            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            reported = _reported_manifest_identity(manifest_path.read_bytes())
            snapshot = {**snapshot, "manifest": snapshot_identity or reported}
            preview = {**preview, "manifest": preview_identity or reported}
            (cloud_dir / "board-snapshot.json").write_text(
                json.dumps(snapshot), encoding="utf-8"
            )
            (cloud_dir / "board-preview.json").write_text(
                json.dumps(preview), encoding="utf-8"
            )
            write_digest("board-bundle-before-preview.sha256")
            if preview_swap is not None:
                manifest_path.write_text(json.dumps(preview_swap), encoding="utf-8")
            previewed = write_digest("board-bundle-after-preview.sha256")
            (cloud_dir / "board-preflight.json").write_text(
                json.dumps(
                    {
                        "board_preview": "accepted",
                        "previewed_digest": previewed,
                        "previewed_identity": preview_identity or reported,
                    }
                ),
                encoding="utf-8",
            )
            (cloud_dir / "board-applied.json").write_text(
                json.dumps({**applied, "manifest": preview_identity or reported}),
                encoding="utf-8",
            )
            if pre_apply_swap is not None:
                manifest_path.write_text(json.dumps(pre_apply_swap), encoding="utf-8")
            write_digest("board-bundle-before-apply.sha256")
            if during_apply_swap is not None:
                manifest_path.write_text(
                    json.dumps(during_apply_swap), encoding="utf-8"
                )
            write_digest("board-bundle-after-apply.sha256")
            return self._run_runbook_snippet(
                snippet,
                {
                    "CLOUD_DIR": str(cloud_dir),
                    "BOARD_SNAPSHOT_DIR": str(bundle_dir),
                    "RELEASE_SHA": BOARD_GATE_PROVENANCE["head_sha"],
                },
            )
