from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

from code_mower import claude_audit_pr, codex_audit_pr, reviewer_spend
from code_mower.cloud_client import validate_cloud_event


def test_reviewer_spend_append_preserves_profiles_and_exports_event() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "reviewer-spend.json"
        path.write_text(
            json.dumps({"profiles": {"codex-audit": {"cost_usd": 0.25}}}),
            encoding="utf-8",
        )
        run = reviewer_spend.build_spend_run(
            lane="codex-audit",
            repo="owner/repo",
            pr_number=42,
            head_sha="abc123",
            model="gpt-5",
            wall_seconds=12.3456,
            verdict="PASS",
            usage={"input_tokens": 100, "output_tokens": "25", "cost_usd": "0.03"},
            created_at="2026-08-16T12:00:00Z",
        )

        payload = reviewer_spend.append_spend_run(path, run)

        assert payload["profiles"]["codex-audit"]["cost_usd"] == 0.25
        assert payload["runs"][0]["lane"] == "codex-audit"
        assert payload["runs"][0]["wall_seconds"] == 12.346
        assert payload["runs"][0]["input_tokens"] == 100
        assert payload["runs"][0]["output_tokens"] == 25
        text = path.read_text(encoding="utf-8")
        assert "stdout" not in text
        assert "diff" not in text
        events = reviewer_spend.spend_runs_to_events(
            payload,
            repo_slug="owner/repo",
            team_id="team",
            install_id="install",
            source="unit-test",
        )
        assert events[0]["event_type"] == "reviewer_run"
        assert events[0]["metrics"]["wall_seconds"] == 12.346
        assert events[0]["metrics"]["cost_usd"] == 0.03
        assert events[0]["tool"]["model"] == "gpt-5"
        assert events[0]["dimensions"]["pr_number"] == "42"


def test_reviewer_spend_append_waits_for_lock() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "reviewer-spend.json"
        lock_path = path.with_name(f".{path.name}.lock")
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        result: list[dict[str, object]] = []

        def append() -> None:
            result.append(
                reviewer_spend.append_spend_run(
                    path,
                    reviewer_spend.build_spend_run(
                        lane="claude-audit",
                        repo="owner/repo",
                        pr_number=42,
                        head_sha="abc123",
                        model="sonnet",
                        wall_seconds=1.0,
                        verdict="PASS",
                    ),
                )
            )

        thread = threading.Thread(target=append)
        thread.start()
        time.sleep(0.15)
        assert thread.is_alive()

        os.close(fd)
        lock_path.unlink()
        thread.join(timeout=2)

        assert not thread.is_alive()
        assert len(result[0]["runs"]) == 1


def test_usage_metrics_extracts_known_numbers_from_cli_json_only() -> None:
    metrics = reviewer_spend.extract_usage_metrics(
        json.dumps(
            {
                "result": "ok",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 2,
                },
                "total_cost_usd": 0.0123,
            }
        ),
        'noise\n{"usage": {"totalTokens": 7}, "costUSD": "$0.02"}\ndone',
        "Findings: none; total_tokens: 999",
    )

    assert metrics == {
        "cache_read_input_tokens": 2,
        "cost_usd": 0.02,
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 7,
    }


def test_codex_audit_main_appends_spend_metadata() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        spend = root / "reviewer-spend.json"
        result = codex_audit_pr.AuditResult(
            repo="owner/repo",
            pr_number=42,
            head_sha_start="abc123",
            head_sha_end="abc123",
            verdict="PASS",
            trailer="<!-- CODEX_AUDIT_STATE: codex-audit-done -->",
            comment_body="ok",
            codex_stdout="",
            codex_stderr=json.dumps({"usage": {"total_tokens": 123}}),
        )

        with (
            mock.patch.object(codex_audit_pr, "_resolve_github_token", return_value="token"),
            mock.patch.object(codex_audit_pr, "audit_pr", return_value=result),
        ):
            code = codex_audit_pr.main(
                [
                    "--repo",
                    "owner/repo",
                    "--pr",
                    "42",
                    "--repo-paths",
                    f"owner/repo:{root}",
                    "--spend-path",
                    str(spend),
                    "--dry-run",
                ]
            )

        payload = reviewer_spend.load_spend_file(spend)
        assert code == 0
        assert payload["runs"][0]["lane"] == "codex-audit"
        assert payload["runs"][0]["total_tokens"] == 123


def test_claude_audit_main_appends_spend_metadata() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        spend = root / "reviewer-spend.json"
        result = claude_audit_pr.ClaudeAuditResult(
            repo="owner/repo",
            pr_number=42,
            head_sha_start="abc123",
            head_sha_end="abc123",
            verdict="PASS",
            trailer="<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
            comment_body="ok",
            claude_stdout="",
            claude_stderr=json.dumps({"usage": {"total_tokens": 456}}),
        )

        with (
            mock.patch.object(claude_audit_pr, "_resolve_github_token", return_value="token"),
            mock.patch.object(claude_audit_pr, "audit_pr", return_value=result),
        ):
            code = claude_audit_pr.main(
                [
                    "--repo",
                    "owner/repo",
                    "--pr",
                    "42",
                    "--repo-paths",
                    f"owner/repo:{root}",
                    "--spend-path",
                    str(spend),
                    "--dry-run",
                ]
            )

        payload = reviewer_spend.load_spend_file(spend)
        assert code == 0
        assert payload["runs"][0]["lane"] == "claude-audit"
        assert payload["runs"][0]["total_tokens"] == 456


def test_claude_audit_main_respects_no_spend_capture() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        spend = root / "reviewer-spend.json"
        result = claude_audit_pr.ClaudeAuditResult(
            repo="owner/repo",
            pr_number=42,
            head_sha_start="abc123",
            head_sha_end="abc123",
            verdict="PASS",
            trailer="<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
            comment_body="ok",
            claude_stdout=json.dumps({"usage": {"input_tokens": 10}}),
        )

        with (
            mock.patch.object(claude_audit_pr, "_resolve_github_token", return_value="token"),
            mock.patch.object(claude_audit_pr, "audit_pr", return_value=result),
        ):
            code = claude_audit_pr.main(
                [
                    "--repo",
                    "owner/repo",
                    "--pr",
                    "42",
                    "--repo-paths",
                    f"owner/repo:{root}",
                    "--spend-path",
                    str(spend),
                    "--no-spend-capture",
                    "--dry-run",
                ]
            )

        assert code == 0
        assert not spend.exists()


def test_spend_runs_to_events_preserves_missing_run_id() -> None:
    payload = {
        "runs": [
            {
                "lane": "claude-audit",
                "repo": "owner/repo",
                "pr_number": 42,
                "head_sha": "abc123",
                "model": "sonnet",
                "wall_seconds": 1.0,
                "verdict": "PASS",
                "cost_usd": 0.05,
            }
        ]
    }
    events = reviewer_spend.spend_runs_to_events(
        payload,
        repo_slug="owner/repo",
        team_id="team",
        install_id="install",
        source="unit-test",
    )

    assert len(events) == 1
    assert events[0]["event_id"]
    assert events[0]["dimensions"]["spend_run_id"] == ""
    assert events[0]["metrics"]["cost_usd"] == 0.05
    validate_cloud_event(events[0])


def test_spend_runs_to_events_missing_run_ids_get_unique_event_ids() -> None:
    run = {
        "lane": "claude-audit",
        "repo": "owner/repo",
        "pr_number": 42,
        "head_sha": "abc123",
        "model": "sonnet",
        "wall_seconds": 1.0,
        "verdict": "PASS",
        "cost_usd": 0.05,
    }
    payload = {"runs": [run, dict(run)]}
    events = reviewer_spend.spend_runs_to_events(
        payload,
        repo_slug="owner/repo",
    )

    assert len(events) == 2
    assert all(event["event_id"] for event in events)
    assert len({event["event_id"] for event in events}) == 2
    assert all(event["dimensions"]["spend_run_id"] == "" for event in events)
    for event in events:
        validate_cloud_event(event)


def test_spend_runs_to_events_missing_lane_counts_as_unknown_attempt() -> None:
    payload = {
        "runs": [
            {
                "repo": "owner/repo",
                "pr_number": 42,
                "head_sha": "abc123",
                "verdict": "PASS",
                "wall_seconds": 1.0,
                "cost_usd": 0.05,
            }
        ]
    }
    events = reviewer_spend.spend_runs_to_events(
        payload,
        repo_slug="owner/repo",
        team_id="team",
        install_id="install",
        source="unit-test",
        preserve_unattributable=True,
    )

    assert len(events) == 1
    assert events[0]["lens"] == reviewer_spend.UNATTRIBUTED_EVIDENCE_LANE
    assert events[0]["dimensions"]["pr_number"] == "42"
    assert "cost_usd" not in events[0]["metrics"]
    assert events[0]["metrics"]["wall_seconds"] == 1.0
    validate_cloud_event(events[0])


def test_spend_runs_to_events_non_mapping_run_is_not_silently_skipped() -> None:
    payload = {
        "runs": [
            "not-a-mapping",
            {
                "lane": "claude-audit",
                "repo": "owner/repo",
                "pr_number": 42,
                "head_sha": "abc123",
                "verdict": "PASS",
                "wall_seconds": 1.0,
            },
        ]
    }
    events = reviewer_spend.spend_runs_to_events(
        payload,
        repo_slug="owner/repo",
        preserve_unattributable=True,
    )

    assert len(events) == 2
    assert events[0]["lens"] == reviewer_spend.UNATTRIBUTED_EVIDENCE_LANE
    assert events[0]["dimensions"]["pr_number"] == ""
    assert events[1]["lens"] == "claude-audit"
    assert events[1]["dimensions"]["pr_number"] == "42"
    validate_cloud_event(events[0])
    validate_cloud_event(events[1])


def test_spend_runs_to_events_default_keeps_shared_semantics() -> None:
    # Shared callers (dogfood, catch-up, repo-sync, reviewer-runs) keep the
    # historical behavior: malformed rows are skipped, lane-less rows are
    # dropped, and cost is reported as recorded.
    payload = {
        "runs": [
            "not-a-mapping",
            {
                "repo": "owner/repo",
                "pr_number": 42,
                "verdict": "PASS",
                "wall_seconds": 1.0,
                "cost_usd": 0.05,
            },
            {
                "lane": "claude-audit",
                "repo": "owner/repo",
                "head_sha": "abc123",
                "verdict": "PASS",
                "wall_seconds": 2.0,
                "cost_usd": 0.07,
            },
        ]
    }
    events = reviewer_spend.spend_runs_to_events(
        payload,
        repo_slug="owner/repo",
        team_id="team",
        install_id="install",
        source="unit-test",
    )

    assert len(events) == 1
    assert events[0]["lens"] == "claude-audit"
    assert events[0]["dimensions"]["pr_number"] == ""
    assert events[0]["metrics"]["cost_usd"] == 0.07
    validate_cloud_event(events[0])


def test_spend_runs_to_events_opt_in_preserves_unattributable_without_cost() -> None:
    payload = {
        "runs": [
            {
                "lane": "claude-audit",
                "repo": "owner/repo",
                "head_sha": "abc123",
                "verdict": "PASS",
                "wall_seconds": 2.0,
                "cost_usd": 0.07,
            }
        ]
    }
    events = reviewer_spend.spend_runs_to_events(
        payload,
        repo_slug="owner/repo",
        preserve_unattributable=True,
    )

    assert len(events) == 1
    assert events[0]["lens"] == "claude-audit"
    assert events[0]["dimensions"]["pr_number"] == ""
    assert "cost_usd" not in events[0]["metrics"]
    validate_cloud_event(events[0])


def test_spend_runs_to_events_strict_requires_runs_array() -> None:
    for payload in ({}, {"runs": None}):
        try:
            reviewer_spend.spend_runs_to_events(
                payload, preserve_unattributable=True
            )
        except ValueError as exc:
            assert "reviewer spend runs must be an array" in str(exc)
        else:
            raise AssertionError("Expected ValueError")


def test_spend_runs_to_events_strict_empty_runs_is_valid() -> None:
    events = reviewer_spend.spend_runs_to_events(
        {"runs": []}, preserve_unattributable=True
    )
    assert events == []


def test_spend_runs_to_events_legacy_allows_missing_or_null_runs() -> None:
    assert reviewer_spend.spend_runs_to_events({}) == []
    assert reviewer_spend.spend_runs_to_events({"runs": None}) == []
    assert reviewer_spend.spend_runs_to_events({"runs": []}) == []


def test_extract_reviewer_cost_from_envelopes_and_missing_cost_never_zero() -> None:
    claude_env = {
        "total_cost_usd": 0.0412,
        "usage": {"input_tokens": 1200, "output_tokens": 300, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 100},
        "modelUsage": {"claude-sonnet": {"costUSD": 0.01}},
        "structured_output": {"verdict": "pass", "summary": "ok", "cost_usd": 99.0, "findings": []},
    }
    assert reviewer_spend.extract_reviewer_cost_from_envelope(claude_env) == {
        "reviewer_usd": 0.0412, "input_tokens": 1200, "output_tokens": 300, "cached_input_tokens": 500, "total_tokens": 2100,
    }
    codex_jsonl = '\n'.join([
        json.dumps({"type": "thread.started", "thread_id": "t1"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "cost_usd": 99.0, "usage": {"input_tokens": 99999}}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 900, "cached_input_tokens": 400, "output_tokens": 150}}),
    ])
    assert reviewer_spend.extract_reviewer_cost_from_envelope(codex_jsonl) == {
        "reviewer_usd": None, "input_tokens": 900, "output_tokens": 150, "cached_input_tokens": 400, "total_tokens": 1050,
    }
    multi_model_claude = {"modelUsage": {"claude-haiku": {"inputTokens": 100, "outputTokens": 20, "costUSD": 0.01}, "claude-opus": {"inputTokens": 500, "outputTokens": 100, "costUSD": 0.04}}}
    assert reviewer_spend.extract_reviewer_cost_from_envelope(multi_model_claude) == {
        "reviewer_usd": 0.05, "input_tokens": 600, "output_tokens": 120, "cached_input_tokens": None, "total_tokens": 720,
    }
    partial_model_claude = {"modelUsage": {"claude-haiku": {"costUSD": 0.01}, "claude-opus": {"inputTokens": 500}}}
    assert reviewer_spend.extract_reviewer_cost_from_envelope(partial_model_claude) == {"reviewer_usd": None, "input_tokens": None, "output_tokens": None, "cached_input_tokens": None, "total_tokens": None}
    assert reviewer_spend.extract_reviewer_cost_from_envelope({"modelUsage": {"m1": {"costUSD": 0.0000004}, "m2": {"costUSD": 0.0000004}}})["reviewer_usd"] == 0.000001
    assert reviewer_spend.extract_reviewer_cost_from_envelope({"total_cost_usd": 0.03, "modelUsage": {"m1": {"costUSD": 0.01}, "m2": None}})["reviewer_usd"] == 0.03
    partial_cache = {"modelUsage": {"m1": {"inputTokens": 100, "outputTokens": 20, "cacheReadInputTokens": 500}, "m2": {"inputTokens": 200, "outputTokens": 30}}}
    assert reviewer_spend.extract_reviewer_cost_from_envelope(partial_cache) == {"reviewer_usd": None, "input_tokens": 300, "output_tokens": 50, "cached_input_tokens": None, "total_tokens": None}
    assert reviewer_spend.extract_reviewer_cost_from_envelope({"stats": {"models": {"m1": {"tokens": {"prompt": 100, "candidates": 20, "total": 170}}, "m2": {"tokens": {"prompt": 200, "candidates": 30}}}}})["total_tokens"] is None
    assert reviewer_spend.extract_reviewer_cost_from_envelope({"cost_usd": 0.0})["reviewer_usd"] == 0.0
    agy_env = {
        "status": "SUCCESS",
        "stats": {"models": {"gemini-4-neon-high": {"tokens": {"prompt": 1000, "candidates": 250, "cached": 600, "total": 1250}, "cost_usd": 0.015}}},
        "structured_output": {"verdict": "pass", "findings": []},
    }
    assert reviewer_spend.extract_reviewer_cost_from_envelope(json.dumps(agy_env)) == {
        "reviewer_usd": 0.015, "input_tokens": 1000, "output_tokens": 250, "cached_input_tokens": 600, "total_tokens": 1250,
    }
    assert reviewer_spend.extract_reviewer_cost_from_envelope({"cost_usd": -1.0, "usage": {"input_tokens": True, "output_tokens": float("nan")}}) == {
        "reviewer_usd": None, "input_tokens": None, "output_tokens": None, "cached_input_tokens": None, "total_tokens": None,
    }
