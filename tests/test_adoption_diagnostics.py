from __future__ import annotations

import json
import os
import subprocess
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest import TestCase

from code_mower import controller, lane_status, productivity_report, reviewer_spend
from code_mower import config as code_mower_config
from code_mower import init as code_mower_init


NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)

VALID_CONFIG_YAML = """
version: 1
project:
  name: demo
  state_dir: .code-mower
repositories:
  - slug: owner/repo
    default_branch: main
owner_surface:
  ready_label: tier:R
builder_identity:
  labels:
    builder:codex: codex
lanes:
  codex:
    type: audit
    driver: local_cli
    provider: codex
    merge_authority: true
    labels:
      needs: needs-codex-audit
      done: codex-audit-done
      blocked: codex-audit-blocked
""".lstrip()


def _append_snapshot(snapshot: dict[str, object], *, path: Path, now: datetime) -> None:
    event = {
        "schema": "code_mower.boardEvent.v1",
        "type": "status_snapshot",
        "created_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "repo": str(snapshot.get("repo") or ""),
        "snapshot_schema": str(snapshot.get("schema") or ""),
        "board_schema": "",
        "summary": {"next_action": str(snapshot.get("next_action") or "inspect")},
        "snapshot": snapshot,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, sort_keys=True) + "\n")


def _gh_json_empty(args: list[str]) -> object:
    if args[:2] in (["pr", "list"], ["run", "list"], ["issue", "list"]):
        return []
    raise AssertionError(args)


def _command_runner_quiet(_args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 1, "", "")


def _starter_config() -> dict[str, object]:
    path = code_mower_init._resolve_config_path("code-mower.example.yml")
    loaded = code_mower_config.load_config(path)
    return dict(loaded)


class InitConfigSourceTests(TestCase):
    def test_default_config_selection_behavior_is_unchanged(self) -> None:
        resolved = code_mower_init._resolve_config_path("code-mower.example.yml")
        self.assertEqual(resolved.name, "code-mower.example.yml")
        self.assertTrue(resolved.is_file())

    def test_resolution_context_keeps_supplied_same_named_file_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "code-mower.example.yml").write_text(
                VALID_CONFIG_YAML, encoding="utf-8"
            )
            original_cwd = Path.cwd()
            try:
                os.chdir(tmp)
                resolved = code_mower_init._resolve_config_path("code-mower.example.yml")
            finally:
                os.chdir(original_cwd)

        # The user-supplied file resolves to itself, not the packaged
        # fallback, so main must classify it as an explicit repository config.
        self.assertEqual(resolved, Path("code-mower.example.yml"))


class ControllerConfigFailureTests(TestCase):
    def test_missing_config_names_request_and_points_to_init_and_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "missing-code-mower.yml")
            err = StringIO()
            with redirect_stderr(err):
                code = controller.main(
                    ["run", "--repo", "owner/repo", "--config", missing],
                    gh_json_runner=_gh_json_empty,  # type: ignore[call-arg]
                    command_runner=_command_runner_quiet,  # type: ignore[call-arg]
                )

        self.assertEqual(code, 1)
        output = err.getvalue()
        self.assertIn("missing-code-mower.yml", output)
        self.assertIn("was not found", output)
        self.assertIn("code-mower init --preset team --apply", output)
        self.assertIn("docs/upgrade-existing-repo.md", output)
        self.assertNotIn("Traceback", output)

    def test_invalid_config_names_request_and_points_to_init_and_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "code-mower.yml"
            bad.write_text("{not valid", encoding="utf-8")
            err = StringIO()
            with redirect_stderr(err):
                code = controller.main(
                    ["run", "--repo", "owner/repo", "--config", str(bad)],
                    gh_json_runner=_gh_json_empty,  # type: ignore[call-arg]
                    command_runner=_command_runner_quiet,  # type: ignore[call-arg]
                )

        self.assertEqual(code, 1)
        output = err.getvalue()
        self.assertIn("code-mower.yml", output)
        self.assertIn("invalid", output)
        self.assertIn("code-mower init --preset team --apply", output)
        self.assertIn("docs/upgrade-existing-repo.md", output)
        self.assertNotIn("Traceback", output)

    def test_uploadable_event_carries_no_local_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "code-mower.yml"
            config_path.write_text(VALID_CONFIG_YAML, encoding="utf-8")
            event_path = root / "controller-event.json"
            out = StringIO()
            with redirect_stdout(out):
                code = controller.main(
                    [
                        "run",
                        "--repo",
                        "owner/repo",
                        "--config",
                        str(config_path),
                        "--event-file",
                        str(event_path),
                        "--json",
                    ],
                    gh_json_runner=_gh_json_empty,  # type: ignore[call-arg]
                    command_runner=_command_runner_quiet,  # type: ignore[call-arg]
                )

            self.assertEqual(code, 0)
            event = json.loads(event_path.read_text(encoding="utf-8"))
            serialized = json.dumps(event)
            self.assertNotIn(str(root), serialized)
            self.assertNotIn("cwd", serialized.lower())


class ProductivityEvidenceTests(TestCase):
    def test_empty_evidence_stays_successful_but_reports_insufficient(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = productivity_report.build_report(repo="owner/repo", repo_path=tmp, now=NOW)
            out = StringIO()
            with redirect_stdout(out):
                code = productivity_report.main(
                    ["report", "--repo", "owner/repo", "--repo-path", tmp]
                )
            text = productivity_report.render_text(report)

        self.assertEqual(code, 0)
        # Existing consumers keep working: status and next_action are unchanged.
        self.assertEqual(report["status"], "warn")
        self.assertIn("next_action", report)
        evidence = report["evidence"]
        self.assertFalse(evidence["ready"])
        self.assertEqual(evidence["coverage"], "empty")
        self.assertEqual(evidence["missing"], ["board history", "reviewer spend", "cloud events"])
        self.assertIn("insufficient evidence", evidence["detail"])
        self.assertIn("code-mower stats", evidence["detail"])
        self.assertNotIn("code-mower board", evidence["detail"])
        self.assertIn("Evidence:", text)
        self.assertIn("insufficient evidence", text)

    def test_partial_evidence_names_only_what_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spend_path = root / "reviewer-spend.json"
            spend_path.write_text(
                json.dumps(
                    {
                        "schema": reviewer_spend.SPEND_SCHEMA,
                        "runs": [
                            {
                                "created_at": NOW.isoformat().replace("+00:00", "Z"),
                                "lane": "codex-audit",
                                "repo": "owner/repo",
                                "pr_number": 42,
                                "head_sha": "abcdef0123456789",
                                "verdict": "PASS",
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            report = productivity_report.build_report(
                repo="owner/repo", repo_path=root, spend_path=spend_path, now=NOW
            )

        evidence = report["evidence"]
        self.assertTrue(evidence["ready"])
        self.assertEqual(evidence["coverage"], "partial")
        self.assertTrue(evidence["reviewer_spend"])
        self.assertFalse(evidence["board_history"])
        self.assertEqual(evidence["missing"], ["board history", "cloud events"])
        self.assertNotIn("code-mower board", evidence["detail"])
        self.assertNotIn("reviewer-spend.json", evidence["detail"])

    def test_empty_spend_rows_and_other_repo_cloud_events_do_not_establish_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spend_path = root / "reviewer-spend.json"
            spend_path.write_text(
                json.dumps({"schema": reviewer_spend.SPEND_SCHEMA, "runs": [{"repo": "owner/repo"}]}) + "\n",
                encoding="utf-8",
            )
            cloud_path = root / "other-repo-events.json"
            cloud_path.write_text(
                json.dumps({
                    "productivity_summary_events": [{
                        "schema": "code_mower.benchmarkEvent.v1",
                        "event_id": "other-repo-evt",
                        "event_type": "productivity_summary",
                        "created_at": NOW.isoformat().replace("+00:00", "Z"),
                        "repo_slug": "other/repo",
                        "team_id": "team",
                        "install_id": "install",
                        "source": "fixture",
                        "provider": "code-mower",
                        "lens": "productivity",
                        "status": "observed",
                        "tool": {
                            "role": "reporter", "tool_name": "code-mower", "tool_version": "1.0.1",
                            "provider": "code-mower", "model": "", "model_source": "not_applicable",
                            "version_source": "package_version", "integration": "cli",
                            "runtime_environment": "local",
                        },
                        "metrics": {"reviewer_run_count": 3},
                        "dimensions": {
                            "productivity_schema": "code_mower.productivityMetrics.v1",
                            "repo_slug": "other/repo",
                            "window_start": "2026-09-03T10:00:00Z",
                            "window_end": "2026-09-03T12:00:00Z",
                            "window_granularity": "release",
                            "aggregation_subject": "repo",
                            "aggregation_key": "other/repo",
                            "release": "v1.0.0",
                        },
                    }]
                }) + "\n",
                encoding="utf-8",
            )
            report = productivity_report.build_report(
                repo="owner/repo",
                repo_path=root,
                spend_path=spend_path,
                cloud_event_paths=[cloud_path],
                now=NOW,
            )

        evidence = report["evidence"]
        self.assertFalse(evidence["ready"])
        self.assertFalse(evidence["reviewer_spend"])
        self.assertFalse(evidence["cloud_events"])
        self.assertEqual(evidence["coverage"], "empty")
        self.assertEqual(report["status"], "warn")
        self.assertEqual(report["source"]["cloud_productivity"]["event_count"], 0)
        self.assertIn("code-mower stats", report["next_action"])

    def test_local_board_history_alone_is_ready_without_cloud_or_spend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store_path = root / "events.jsonl"
            _append_snapshot(
                {
                    "schema": lane_status.LANE_STATUS_SCHEMA,
                    "repo": "owner/repo",
                    "generated_at": NOW.isoformat().replace("+00:00", "Z"),
                    "remote": {"available": False},
                    "local_boards": {"available": False, "boards": [], "message": ""},
                    "local_processes": {"available": False, "processes": [], "message": ""},
                    "next_action": "inspect",
                    "next_detail": "",
                },
                path=store_path,
                now=NOW,
            )
            report = productivity_report.build_report(
                repo="owner/repo", repo_path=root, store_path=store_path, now=NOW
            )

        evidence = report["evidence"]
        self.assertTrue(evidence["ready"])
        self.assertEqual(evidence["coverage"], "partial")
        self.assertTrue(evidence["board_history"])
        self.assertFalse(evidence["reviewer_spend"])
        self.assertFalse(evidence["cloud_events"])
        self.assertEqual(evidence["missing"], ["reviewer spend", "cloud events"])
        # Optional completeness enhancements keep concrete recording guidance.
        self.assertIn("local board history is present", evidence["detail"])
        self.assertIn("optional enhancements", evidence["detail"])
        self.assertIn("optionally capture reviewer spend rows", evidence["detail"])
        self.assertIn("optionally add productivity_summary event files", evidence["detail"])
        self.assertNotIn("upload", evidence["detail"])
        self.assertNotIn("insufficient evidence", evidence["detail"])

    def test_next_action_frames_spend_and_cloud_as_optional(self) -> None:
        spend_action = productivity_report._next_action(
            repo="owner/repo",
            current_status=None,
            board_metrics={"snapshot_count": 1},
            spend={"run_count": 0},
            cloud={"event_count": 0},
        )
        cloud_action = productivity_report._next_action(
            repo="owner/repo",
            current_status=None,
            board_metrics={"snapshot_count": 1},
            spend={"run_count": 2},
            cloud={"event_count": 0},
        )

        for action in (spend_action, cloud_action):
            self.assertIn("optionally", action)
            self.assertNotIn("upload", action)

    def test_full_evidence_is_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store_path = root / "events.jsonl"
            spend_path = root / "reviewer-spend.json"
            _append_snapshot(
                {
                    "schema": lane_status.LANE_STATUS_SCHEMA,
                    "repo": "owner/repo",
                    "generated_at": NOW.isoformat().replace("+00:00", "Z"),
                    "remote": {"available": False},
                    "local_boards": {"available": False, "boards": [], "message": ""},
                    "local_processes": {"available": False, "processes": [], "message": ""},
                    "next_action": "inspect",
                    "next_detail": "",
                },
                path=store_path,
                now=NOW,
            )
            spend_path.write_text(
                json.dumps(
                    {
                        "schema": reviewer_spend.SPEND_SCHEMA,
                        "runs": [
                            {
                                "created_at": NOW.isoformat().replace("+00:00", "Z"),
                                "lane": "codex-audit",
                                "repo": "owner/repo",
                                "pr_number": 42,
                                "head_sha": "abcdef0123456789",
                                "verdict": "PASS",
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            cloud_path = root / "productivity-events.json"
            cloud_path.write_text(
                json.dumps(
                    {
                        "productivity_summary_events": [
                            {
                                "schema": "code_mower.benchmarkEvent.v1",
                                "event_id": "adoption-diagnostics-full",
                                "event_type": "productivity_summary",
                                "created_at": NOW.isoformat().replace("+00:00", "Z"),
                                "repo_slug": "owner/repo",
                                "team_id": "team",
                                "install_id": "install",
                                "source": "fixture",
                                "provider": "code-mower",
                                "lens": "productivity",
                                "status": "observed",
                                "tool": {
                                    "role": "reporter",
                                    "tool_name": "code-mower",
                                    "tool_version": "1.0.1",
                                    "provider": "code-mower",
                                    "model": "",
                                    "model_source": "not_applicable",
                                    "version_source": "package_version",
                                    "integration": "cli",
                                    "runtime_environment": "local",
                                },
                                "metrics": {"reviewer_run_count": 1},
                                "dimensions": {
                                    "productivity_schema": "code_mower.productivityMetrics.v1",
                                    "repo_slug": "owner/repo",
                                    "window_start": "2026-09-03T10:00:00Z",
                                    "window_end": "2026-09-03T12:00:00Z",
                                    "window_granularity": "release",
                                    "aggregation_subject": "repo",
                                    "aggregation_key": "owner/repo",
                                    "release": "v1.0.0",
                                    "pilot_posture": "supervised",
                                    "event_source": "local-report",
                                },
                            }
                        ]
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            report = productivity_report.build_report(
                repo="owner/repo",
                repo_path=root,
                store_path=store_path,
                spend_path=spend_path,
                cloud_event_paths=[cloud_path],
                now=NOW,
            )
            board_form = productivity_report.board_payload(
                repo="owner/repo",
                repo_path=root,
                store_path=store_path,
                spend_path=spend_path,
            )

        self.assertTrue(report["evidence"]["ready"])
        self.assertEqual(report["evidence"]["coverage"], "complete")
        self.assertEqual(report["evidence"]["missing"], [])
        # The compact Board form has no cloud-event inputs, so it stays
        # explicit about that gap while keeping local evidence fields.
        # Cloud is optional: local Board history plus reviewer spend is ready.
        self.assertIn("evidence", board_form)
        self.assertTrue(board_form["evidence"]["ready"])
        self.assertEqual(board_form["evidence"]["coverage"], "partial")
        self.assertTrue(board_form["evidence"]["board_history"])
        self.assertTrue(board_form["evidence"]["reviewer_spend"])
        self.assertFalse(board_form["evidence"]["cloud_events"])
        self.assertEqual(board_form["evidence"]["missing"], ["cloud events"])
        self.assertIn(
            "optionally add productivity_summary event files",
            board_form["evidence"]["detail"],
        )
        self.assertNotIn("upload", board_form["evidence"]["detail"])


class LaneStatusBoardCommandTests(TestCase):
    def test_unrelated_board_serve_command_is_rejected(self) -> None:
        self.assertTrue(
            lane_status.command_looks_like_code_mower_board("code-mower board serve --repo owner/repo")
        )
        self.assertFalse(
            lane_status.command_looks_like_code_mower_board("/usr/local/bin/board serve --port 5332")
        )
