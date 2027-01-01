"""Offline contract, cost-semantics, deduplication, and privacy tests for ACP #1116."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from code_mower import __version__, builder_lineage  # noqa: E402
from code_mower.acp.errors import (  # noqa: E402
    AcpAuthRequiredError,
    AcpCancelledError,
    AcpPermissionPausedError,
    AcpProtocolError,
    AcpTimeoutError,
    AcpTransportError,
)
from code_mower.acp.models import (  # noqa: E402
    AcpPromptResult,
    AcpUpdateEvent,
    NegotiatedCapabilities,
)
from code_mower.acp.telemetry import (  # noqa: E402
    AcpCostTracker,
    AcpTelemetryPrivacyError,
    AcpTelemetryProjector,
    assert_sanitized_telemetry_payload,
)
from code_mower.acp.validation import (  # noqa: E402
    ACP_BUILDER_RESULT_SCHEMA,
    ACP_REVIEW_RESULT_SCHEMA,
    AcpProvenance,
    build_acp_verdict_artifact_payload,
    extract_acp_provenance,
    validate_acp_builder_result,
    validate_acp_review_verdict,
)
from code_mower.cloud_client.bundle import CloudBundleError  # noqa: E402
from code_mower.cloud_client.events import validate_cloud_event  # noqa: E402
from code_mower.lane_delivery import (  # noqa: E402
    OWNER_ACTION_LABEL,
    TRANSITION_HEAD_ADVANCED,
    TRANSITION_NO_CHANGE,
    TRANSITION_OWNER_ACTION,
    TRANSITION_PR_OPENED,
    TRANSITION_UNKNOWN,
    TargetState,
)
from code_mower.provider_runners.verdict_artifacts import VERDICT_ARTIFACT_SCHEMA  # noqa: E402
from code_mower.remote_session import public_projection  # noqa: E402

_PRIMARY_ROUTES = {
    "approval_required": {"actor": "owner", "action": "respond_to_approval"},
    "cancelled": {"actor": "orchestrator", "action": "inspect_cancellation"},
    "provider_failed": {"actor": "orchestrator", "action": "inspect_failure"},
}
_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")
_MEASUREMENT_KEYS = frozenset(
    {"elapsed_seconds", "cost_usd", "quality_score", "productivity_count", "provenance_count"}
)
_RUN_KEYS = frozenset(
    {
        "id",
        "binding",
        "provider",
        "role",
        "phase",
        "basis",
        "reported_stage",
        "source_id",
        "event_at",
        "observed_at",
        "heartbeat_at",
        "lifecycle",
    }
)
_LIFECYCLE_PHASES = {
    "pending": {"dispatched"},
    "running": {"observed_running", "provider_progress"},
    "waiting_for_user": {"waiting_for_user"},
    "waiting_for_approval": {"waiting_for_approval"},
    "complete": {"implementation_complete"},
    "failed": {"failed"},
    "suspended": {"failed"},
    "terminated": {"cancelled"},
    "archived": {"implementation_complete", "cancelled"},
    "uncertain": {"dispatched"},
}


def _parse_iso_ts(value: object) -> datetime:
    assert isinstance(value, str) and 20 <= len(value) <= 40
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    return parsed


def _assert_board_observation_shape(observation: dict[str, object]) -> None:
    json.dumps(observation, ensure_ascii=True, allow_nan=False)
    assert observation["schema"] == "code_mower.boardObservation.v1"
    created_at = _parse_iso_ts(observation["created_at"])
    scope, work = observation["scope"], observation["work"]
    assert isinstance(scope, dict) and isinstance(work, dict)
    sources = {s["id"]: s for s in observation["sources"]}  # type: ignore[index]
    assert set(work["measurements"]) == _MEASUREMENT_KEYS
    for meas in work["measurements"].values():
        assert set(meas) == {"value", "coverage", "observed", "total"}
        if meas["coverage"] == "unavailable":
            assert meas == {"value": None, "coverage": "unavailable", "observed": 0, "total": None}
        else:
            assert meas["coverage"] in {"complete", "partial"}
            val, obs, tot = meas["value"], meas["observed"], meas["total"]
            assert type(val) in (int, float) and math.isfinite(val) and 0 <= val <= 1_000_000_000
            assert type(obs) is int and type(tot) is int and 1 <= obs <= tot <= 10_000
            assert (meas["coverage"] == "complete") == (obs == tot)
    for run in work["runs"]:
        assert set(run) == _RUN_KEYS
        assert _IDENTIFIER_RE.fullmatch(run["id"]) and _IDENTIFIER_RE.fullmatch(run["provider"])
        assert run["role"] in {"orchestrator", "builder", "reviewer"}
        assert run["source_id"] in sources
        assert run["binding"] == {
            "session_id": scope["session_id"],
            "work_id": work["id"],
            "repository": scope["repository"],
            "worktree_id": scope["worktree_id"],
        }
        obs_at = _parse_iso_ts(run["observed_at"])
        assert obs_at <= created_at and obs_at <= _parse_iso_ts(sources[run["source_id"]]["checked_at"])
        for ts_key in ("event_at", "heartbeat_at"):
            if run[ts_key] is not None:
                assert _parse_iso_ts(run[ts_key]) <= obs_at
        phase, basis = run["phase"], run["basis"]
        assert phase in {p for phases in _LIFECYCLE_PHASES.values() for p in phases} | {"assigned"}
        assert basis in {"configured", "requested", "observed", "provider_reported"}
        if phase in {"observed_running", "provider_progress", "waiting_for_user", "waiting_for_approval"}:
            assert run["heartbeat_at"] is not None
        if phase in {"provider_progress", "waiting_for_user", "waiting_for_approval"}:
            assert basis == "provider_reported"
        elif phase in {"dispatched", "observed_running"}:
            assert basis == "observed"
        assert run["reported_stage"] in {None, "planning", "implementing", "testing", "reviewing"}
        assert (phase == "provider_progress") == (run["reported_stage"] is not None)
        if run["lifecycle"] is not None:
            assert public_projection(dict(run["lifecycle"])) == run["lifecycle"]
            assert phase in _LIFECYCLE_PHASES[run["lifecycle"]["state"]]

REPO = "acme/widget"
JOB_ID = "job-acp-1116-01"
BASE_SHA = "1" * 40
NEW_SHA = "2" * 40
OTHER_SHA = "3" * 40


def _negotiated(agent_name: str = "devin-acp", version: str = "2.1.0") -> NegotiatedCapabilities:
    return NegotiatedCapabilities(
        protocol_version=1,
        agent_name=agent_name,
        agent_version=version,
        raw_capabilities={"promptCapabilities": {"embeddedContext": True}},
        supported_required=(),
        supported_optional=(),
        absent_optional=(),
        auth_methods=(),
        supports_session_close=True,
    )


def _prompt_result(
    *,
    role: str = "reviewer",
    stop_reason: str = "end_turn",
    output_text: str = "",
    updates: tuple[AcpUpdateEvent, ...] = (),
    dropped_updates: int = 0,
    permission_events: tuple[dict, ...] = (),
    updates_truncated: bool = False,
    dropped_retained_updates: int = 0,
    permission_events_truncated: bool = False,
    dropped_permission_events: int = 0,
    elapsed_s: float = 1.25,
    job_id: str = JOB_ID,
    expected_head_sha: str = BASE_SHA,
    agent_id: str = "devin",
    model_id: str = "devin-review-v2",
    adapter_version: str = __version__,
) -> AcpPromptResult:
    return AcpPromptResult(
        session_id="sess-private-raw-id-999",
        stop_reason=stop_reason,
        output_text=output_text,
        updates=updates,
        dropped_updates=dropped_updates,
        permission_events=permission_events,
        negotiated=_negotiated(agent_name=f"{agent_id}-cli"),
        binding_summary={
            "checkout_path": "/tmp/isolated-checkout",
            "role": role,
            "job_id": job_id,
            "expected_head_sha": expected_head_sha,
        },
        provenance={
            "transport": "acp_stdio",
            "protocol_version": 1,
            "agent_id": agent_id,
            "agent_name": f"{agent_id}-cli",
            "agent_version": "2.1.0",
            "model_id": model_id,
            "adapter_name": "code-mower-acp",
            "adapter_version": adapter_version,
        },
        stderr_excerpt="",
        stderr_truncated=False,
        elapsed_s=elapsed_s,
        updates_truncated=updates_truncated,
        dropped_retained_updates=dropped_retained_updates,
        permission_events_truncated=permission_events_truncated,
        dropped_permission_events=dropped_permission_events,
        verdict=None,
    )


def _valid_review_payload(
    *,
    verdict: str = "PASS",
    findings: list[dict] | None = None,
    head_sha: str = BASE_SHA,
    reviewed_head_sha: str | None = None,
    job_id: str = JOB_ID,
    repository: str = REPO,
    schema: str = ACP_REVIEW_RESULT_SCHEMA,
    status: str = "completed",
    summary: str = "Reviewed the changed diff lines and verified all invariants.",
    reviewed_files: list[str] | None = None,
) -> dict:
    return {
        "schema": schema,
        "job_id": job_id,
        "repository": repository,
        "head_sha": head_sha,
        "status": status,
        "verdict": verdict,
        "summary": summary,
        "findings": list(findings) if findings is not None else [],
        "evidence": {
            "reviewed_head_sha": reviewed_head_sha if reviewed_head_sha is not None else head_sha,
            "reviewed_files": (
                list(reviewed_files) if reviewed_files is not None else ["src/app.py"]
            ),
        },
    }


def _valid_builder_payload(
    *,
    expected_head_sha: str = BASE_SHA,
    commit_sha: str = NEW_SHA,
    job_id: str = JOB_ID,
    repository: str = REPO,
    schema: str = ACP_BUILDER_RESULT_SCHEMA,
    status: str = "completed",
    summary: str = "Implemented the requested change and verified unit tests.",
    declared_outcome: str | None = None,
) -> dict:
    body: dict = {
        "schema": schema,
        "job_id": job_id,
        "repository": repository,
        "expected_head_sha": expected_head_sha,
        "status": status,
        "summary": summary,
        "evidence": {
            "commit_sha": commit_sha,
            "changed_files": ["src/app.py"],
        },
    }
    if declared_outcome is not None:
        body["declared_outcome"] = declared_outcome
    return body


class AcpReviewValidationTests(unittest.TestCase):
    def test_accepts_valid_pass_and_blocked_review_verdicts_without_merge_authority(self) -> None:
        pass_payload = _valid_review_payload(verdict="PASS")
        prompt = _prompt_result(output_text=json.dumps(pass_payload))
        result = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt,
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        self.assertTrue(result.accepted)
        self.assertEqual(result.outcome, "PASS")
        self.assertEqual(result.gate_signal, "PASS")
        self.assertFalse(result.grants_merge_authority)
        self.assertFalse(result.publication_authorized)
        self.assertEqual(result.provenance.agent_product, "devin")
        self.assertEqual(result.provenance.model_id, "devin-review-v2")
        self.assertEqual(result.provenance.adapter_version, __version__)
        self.assertEqual(result.provenance.transport, "acp")

        finding = {
            "severity": "P1",
            "title": "Missing null guard on checkout token",
            "file": "src/app.py",
            "line": 42,
            "detail": "Token lookup returns None when the header is omitted.",
        }
        blocked_payload = _valid_review_payload(verdict="BLOCKED", findings=[finding])
        blocked = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(blocked_payload)),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        self.assertTrue(blocked.accepted)
        self.assertEqual(blocked.outcome, "BLOCKED")
        self.assertEqual(blocked.gate_signal, "BLOCKED")
        self.assertEqual(blocked.p1_count, 1)
        self.assertEqual(len(blocked.findings), 1)

    def test_end_turn_and_completed_tool_calls_never_produce_pass(self) -> None:
        tool_updates = (
            AcpUpdateEvent(
                sequence=1,
                session_id="sess-1",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "tc-1", "kind": "read", "status": "in_progress"},
            ),
            AcpUpdateEvent(
                sequence=2,
                session_id="sess-1",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "kind": "read", "status": "completed"},
            ),
        )
        for text in ("", "Looks great, PASS!", "All checks passed with zero issues."):
            with self.subTest(text=text):
                prompt = _prompt_result(stop_reason="end_turn", output_text=text, updates=tool_updates)
                res = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=prompt,
                )
                self.assertFalse(res.accepted)
                self.assertEqual(res.outcome, "incomplete")
                self.assertIsNone(res.gate_signal)
                self.assertEqual(res.reason, "missing_structured_result")

    def test_rejects_mismatched_identity_schema_status_and_evidence(self) -> None:
        cases = [
            ("wrong_schema", _valid_review_payload(schema="code_mower.unknown.v99"), "unsupported_schema"),
            ("wrong_job_id", _valid_review_payload(job_id="other-job"), "job_id_mismatch"),
            ("wrong_repo", _valid_review_payload(repository="other/repo"), "repository_mismatch"),
            ("wrong_head_sha", _valid_review_payload(head_sha=OTHER_SHA), "head_sha_mismatch"),
            (
                "wrong_evidence_sha",
                _valid_review_payload(reviewed_head_sha=OTHER_SHA),
                "evidence_head_sha_mismatch",
            ),
            ("empty_evidence_files", _valid_review_payload(reviewed_files=[]), "empty_reviewed_files_evidence"),
            ("incomplete_status", _valid_review_payload(status="incomplete"), "result_incomplete"),
            ("refused_status", _valid_review_payload(status="refused"), "refusal"),
            ("cancelled_status", _valid_review_payload(status="cancelled"), "cancelled"),
            ("blocked_without_blockers", _valid_review_payload(verdict="BLOCKED", findings=[]), "blocked_without_blocker_findings"),
            (
                "pass_with_blocker",
                _valid_review_payload(
                    verdict="PASS",
                    findings=[
                        {
                            "severity": "P0",
                            "title": "Critical auth bypass",
                            "file": "src/app.py",
                            "line": 10,
                            "detail": "Missing check.",
                        }
                    ],
                ),
                "verdict_findings_contradiction",
            ),
            (
                "fixture_shaped",
                _valid_review_payload(
                    verdict="BLOCKED",
                    summary="test",
                    findings=[
                        {
                            "severity": "P1",
                            "title": "test",
                            "file": "a.py",
                            "line": 1,
                            "detail": "placeholder detail",
                        }
                    ],
                    reviewed_files=["a.py"],
                ),
                "fixture_verdict_rejected",
            ),
        ]
        for name, payload, expected_reason in cases:
            with self.subTest(case=name):
                res = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=_prompt_result(output_text=json.dumps(payload)),
                )
                self.assertFalse(res.accepted)
                self.assertIsNone(res.gate_signal)
                self.assertEqual(res.reason, expected_reason)

    def test_rejects_malformed_json_duplicate_keys_and_dropped_updates(self) -> None:
        dup_json = '{"schema":"code_mower.acpReviewResult.v1","schema":"code_mower.acpReviewResult.v1"}'
        res_dup = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=dup_json),
        )
        self.assertFalse(res_dup.accepted)
        self.assertIsNone(res_dup.gate_signal)
        self.assertEqual(res_dup.reason, "malformed_result")

        res_dropped = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                output_text=json.dumps(_valid_review_payload()),
                dropped_updates=3,
            ),
        )
        self.assertFalse(res_dropped.accepted)
        self.assertEqual(res_dropped.outcome, "incomplete")
        self.assertIsNone(res_dropped.gate_signal)
        self.assertEqual(res_dropped.reason, "stream_updates_dropped")

        res_truncated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                output_text=json.dumps(_valid_review_payload()),
                updates_truncated=True,
                dropped_retained_updates=12,
            ),
        )
        self.assertFalse(res_truncated.accepted)
        self.assertEqual(res_truncated.outcome, "incomplete")
        self.assertIsNone(res_truncated.gate_signal)
        self.assertEqual(res_truncated.reason, "stream_updates_truncated")

        # Supplying an explicit `payload=` MUST NOT bypass stream-loss or truncation
        # fail-closed checks on either review verdicts or builder deliveries.
        for stream_kwargs, expected_reason in (
            ({"dropped_updates": 2}, "stream_updates_dropped"),
            ({"updates_truncated": True, "dropped_retained_updates": 5}, "stream_updates_truncated"),
        ):
            res_explicit_rev = validate_acp_review_verdict(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                prompt_result=_prompt_result(role="reviewer", **stream_kwargs),
                payload=_valid_review_payload(),
                observed_head_sha=BASE_SHA,
                changed_files=["src/app.py"],
                excluded_contributors=["codex"],
            )
            self.assertFalse(res_explicit_rev.accepted)
            self.assertEqual(res_explicit_rev.outcome, "incomplete")
            self.assertIsNone(res_explicit_rev.gate_signal)
            self.assertEqual(res_explicit_rev.reason, expected_reason)

            res_explicit_bld = validate_acp_builder_result(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                prompt_result=_prompt_result(role="builder", **stream_kwargs),
                payload=_valid_builder_payload(),
                observed_head_sha=NEW_SHA,
            )
            self.assertFalse(res_explicit_bld.accepted)
            self.assertFalse(res_explicit_bld.delivered)
            self.assertEqual(res_explicit_bld.outcome, "incomplete")
            self.assertIsNone(res_explicit_bld.gate_signal)
            self.assertEqual(res_explicit_bld.reason, expected_reason)

        # Cyclic and deeply nested mappings fail closed without raising ValueError or RecursionError.
        cyclic: dict = {}
        cyclic["self"] = cyclic
        deep: dict = {}
        cur = deep
        for _ in range(100):
            nxt: dict = {}
            cur["nested"] = nxt
            cur = nxt
        for bad_payload in (cyclic, deep, json.dumps(deep)):
            res_bad_rev = validate_acp_review_verdict(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                payload=bad_payload,
                observed_head_sha=BASE_SHA,
                changed_files=["src/app.py"],
                excluded_contributors=["codex"],
                agent_product="devin",
            )
            self.assertFalse(res_bad_rev.accepted)
            self.assertEqual(res_bad_rev.outcome, "unknown")
            self.assertEqual(res_bad_rev.reason, "malformed_result")
            self.assertIsNone(res_bad_rev.gate_signal)

            res_bad_bld = validate_acp_builder_result(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                payload=bad_payload,
                observed_head_sha=NEW_SHA,
            )
            self.assertFalse(res_bad_bld.accepted)
            self.assertEqual(res_bad_bld.outcome, "unknown")
            self.assertEqual(res_bad_bld.reason, "malformed_result")
            self.assertIsNone(res_bad_bld.gate_signal)

    def test_maps_stop_reasons_and_transport_errors_to_non_success_without_gate_signal(self) -> None:
        stop_cases = [
            ("cancelled", "incomplete", "cancelled"),
            ("refusal", "failed", "refusal"),
            ("max_tokens", "incomplete", "limit_reached"),
            ("max_turn_requests", "incomplete", "limit_reached"),
            ("disconnected", "unknown", "disconnected"),
            ("unexpected_reason", "unknown", "unsupported_stop_reason"),
        ]
        for stop_reason, exp_outcome, exp_reason in stop_cases:
            with self.subTest(stop_reason=stop_reason):
                res = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=_prompt_result(
                        stop_reason=stop_reason,
                        output_text=json.dumps(_valid_review_payload()),
                    ),
                )
                self.assertFalse(res.accepted)
                self.assertEqual(res.outcome, exp_outcome)
                self.assertEqual(res.reason, exp_reason)
                self.assertIsNone(res.gate_signal)

        error_cases = [
            (
                AcpCancelledError(
                    "cancelled",
                    session_id="s",
                    quiesced=False,
                    forced_kill=True,
                    uncertain_mutation=True,
                    reconciliation_required=True,
                ),
                "incomplete",
                "cancelled",
                True,
            ),
            (
                AcpPermissionPausedError(
                    "paused",
                    session_id="s",
                    tool_call={"kind": "execute"},
                    reconciliation_required=False,
                ),
                "incomplete",
                "permission_paused",
                False,
            ),
            (
                AcpTimeoutError("timed out", stage="prompt", timeout_s=30.0, reconciliation_required=True),
                "unknown",
                "timeout",
                True,
            ),
            (AcpAuthRequiredError("login needed"), "failed", "auth_required", False),
            (AcpProtocolError("bad frame"), "unknown", "protocol_error", False),
            (AcpTransportError("eof disconnect"), "unknown", "disconnected", False),
        ]
        for err, exp_outcome, exp_reason, exp_reconcile in error_cases:
            with self.subTest(error=type(err).__name__):
                res = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    error=err,
                )
                self.assertFalse(res.accepted)
                self.assertEqual(res.outcome, exp_outcome)
                self.assertEqual(res.reason, exp_reason)
                self.assertEqual(res.reconciliation_required, exp_reconcile)
                self.assertIsNone(res.gate_signal)

    def test_enforces_contributor_exclusion_and_builder_lineage_independence(self) -> None:
        payload = _valid_review_payload(verdict="PASS")
        # Same product as PR builder is rejected.
        same_vendor = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(agent_id="codex", output_text=json.dumps(payload)),
            excluded_contributors=["codex"],
        )
        self.assertFalse(same_vendor.accepted)
        self.assertEqual(same_vendor.reason, "contributor_excluded")
        self.assertIsNone(same_vendor.gate_signal)

        # Unknown reviewer identity cannot bypass exclusion.
        unknown_rev = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(agent_id="unknown", output_text=json.dumps(payload)),
            excluded_contributors=["codex"],
        )
        self.assertFalse(unknown_rev.accepted)
        self.assertEqual(unknown_rev.reason, "unknown_reviewer_identity")
        self.assertIsNone(unknown_rev.gate_signal)

        # Same vendor via provider-family alias (e.g. codex-acp / devin-cli / claude-code) is rejected.
        for agent_alias, excluded in (
            ("codex-acp", ["codex"]),
            ("devin-cli", ["devin"]),
            ("claude-code", ["claude"]),
            ("gemini-cli", ["gemini"]),
            ("hermes-cli", ["hermes"]),
        ):
            with self.subTest(agent_alias=agent_alias, excluded=excluded):
                alias_blocked = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=_prompt_result(agent_id=agent_alias, output_text=json.dumps(payload)),
                    excluded_contributors=excluded,
                )
                self.assertFalse(alias_blocked.accepted)
                self.assertEqual(alias_blocked.reason, "contributor_excluded")
                self.assertIsNone(alias_blocked.gate_signal)

        # Builder lineage contract integration (including aliased ACP reviewer name).
        target = builder_lineage.Target(REPO, 42, "codex/feat-1", BASE_SHA)
        episode = builder_lineage.Episode(
            sequence=1,
            repo=REPO,
            pr_number=42,
            branch="codex/feat-1",
            source_lane="codex",
            destination_lane="codex",
            expected_head=OTHER_SHA,
            resulting_head=BASE_SHA,
            writer_state="completed",
            kind="creation",
        )
        chain = builder_lineage.Chain.from_arrivals(target, [episode])
        identity = builder_lineage.Identity(
            {"enabled": True, "authors": {}, "labels": {}, "branch_prefixes": {}}
        )
        lineage = builder_lineage.resolve(chain, identity, "octocat", ())

        for same_vendor_agent in ("codex", "codex-acp", "codex-cli"):
            with self.subTest(same_vendor_agent=same_vendor_agent):
                excluded_by_lineage = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=_prompt_result(
                        agent_id=same_vendor_agent, output_text=json.dumps(payload)
                    ),
                    lineage=lineage,
                )
                self.assertFalse(excluded_by_lineage.accepted)
                self.assertEqual(excluded_by_lineage.reason, "reviewer_not_independent")
                self.assertIsNone(excluded_by_lineage.gate_signal)

        admitted_by_lineage = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(agent_id="devin", output_text=json.dumps(payload)),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            lineage=lineage,
        )
        self.assertTrue(admitted_by_lineage.accepted)
        self.assertEqual(admitted_by_lineage.outcome, "PASS")

    def test_verdict_artifact_ownership_requires_validated_result_and_omits_transcript(self) -> None:
        accepted = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(_valid_review_payload())),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        artifact = build_acp_verdict_artifact_payload(
            accepted,
            lane_id="devin-acp",
            pr_number=42,
            trailer="<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->",
            comment_body=(
                f"Devin ACP Audit Result — PASS\n\nHead SHA: `{BASE_SHA}`\n\n"
                "Summary:\n\nClean review.\n\n"
                "<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->"
            ),
            duration_seconds=4.5,
        )
        self.assertEqual(artifact["schema"], VERDICT_ARTIFACT_SCHEMA)
        self.assertEqual(artifact["verdict"], "PASS")
        self.assertEqual(artifact["head_sha_start"], BASE_SHA)
        self.assertEqual(artifact["acp_provenance"]["transport"], "acp")
        self.assertNotIn("session_id", json.dumps(artifact))
        self.assertNotIn("updates", artifact)

        rejected = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text="just prose"),
        )
        with self.assertRaises(ValueError):
            build_acp_verdict_artifact_payload(
                rejected,
                lane_id="devin-acp",
                pr_number=42,
                trailer="<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->",
                comment_body=(
                    f"Head SHA: `{BASE_SHA}`\n\nshould fail\n\n"
                    "<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->"
                ),
            )

    def test_verdict_artifact_preserves_bounded_sanitized_findings_for_summary_only_blocked_comment(
        self,
    ) -> None:
        from code_mower import audit_publication

        # 12 findings (9 P3s first, then P2, P1, P0) to verify severity-first capping.
        findings_12 = [
            {
                "severity": "P3",
                "title": f"Minor style note {i}",
                "file": "src/app.py",
                "line": i,
                "detail": "Non-blocking suggestion.",
            }
            for i in range(1, 10)
        ] + [
            {
                "severity": "P2",
                "title": "Missing head SHA validation",
                "file": "src/app.py",
                "line": 20,
                "detail": "Head SHA must match.",
            },
            {
                "severity": "P1",
                "title": "Unsafe secret handling ghp_" + "SyntheticSecretToken1234567890",
                "file": "src/app.py",
                "line": 30,
                "detail": "Never log credentials.",
            },
            {
                "severity": "P0",
                "title": "Unauthenticated merge gate bypass",
                "file": "src/app.py",
                "line": 40,
                "detail": "Gate signal emitted without validation.",
            },
        ]
        blocked = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                output_text=json.dumps(
                    _valid_review_payload(
                        verdict="BLOCKED",
                        summary="Blocked on critical gate and auth issues.",
                        findings=findings_12,
                    )
                )
            ),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        self.assertTrue(blocked.accepted)
        self.assertEqual(blocked.outcome, "BLOCKED")

        # Summary-only comment body (no bullets or HTML finding markers).
        artifact = build_acp_verdict_artifact_payload(
            blocked,
            lane_id="devin-acp",
            pr_number=42,
            trailer="<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-blocked -->",
            comment_body=(
                f"Devin ACP Audit Result — BLOCKED\n\nHead SHA: `{BASE_SHA}`\n\n"
                "Summary:\n\nBlocked on critical issues.\n\n"
                "<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-blocked -->"
            ),
        )
        self.assertEqual(artifact["findings_total"], 12)
        self.assertTrue(artifact["findings_truncated"])
        self.assertEqual(len(artifact["findings"]), audit_publication.MAX_FINDINGS)
        self.assertEqual([item["severity"] for item in artifact["findings"][:3]], ["P0", "P1", "P2"])
        # Secret canary in finding title is redacted by audit_publication sanitization.
        self.assertNotIn("SyntheticSecretToken1234567890", json.dumps(artifact))
        audit_publication.validate_findings(artifact["findings"])

        extracted, total, truncated = audit_publication.extract_sanitized_findings_with_metadata(
            artifact
        )
        self.assertEqual(len(extracted), audit_publication.MAX_FINDINGS)
        self.assertEqual(total, 12)
        self.assertTrue(truncated)

        # Unbounded small finding list is preserved verbatim with findings_truncated=False.
        small_blocked = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                output_text=json.dumps(
                    _valid_review_payload(
                        verdict="BLOCKED",
                        findings=findings_12[-2:],
                    )
                )
            ),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        small_artifact = build_acp_verdict_artifact_payload(
            small_blocked,
            lane_id="devin-acp",
            pr_number=42,
            trailer="<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-blocked -->",
            comment_body=(
                f"Head SHA: `{BASE_SHA}`\n\nSummary:\n\nTwo blocking issues.\n\n"
                "<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-blocked -->"
            ),
        )
        self.assertEqual(len(small_artifact["findings"]), 2)
        self.assertEqual(small_artifact["findings_total"], 2)
        self.assertFalse(small_artifact["findings_truncated"])

    def test_structured_mapping_with_non_string_keys_fails_closed_as_malformed_result(self) -> None:
        top_level_int_key = dict(_valid_review_payload())
        top_level_int_key[1] = "unexpected"  # type: ignore[index]

        nested_evidence_int_key = _valid_review_payload()
        nested_evidence_int_key["evidence"][2] = "bad-nested-key"

        nested_finding_int_key = _valid_review_payload(
            verdict="BLOCKED",
            findings=[
                {
                    "severity": "P1",
                    "title": "Issue",
                    "file": "src/app.py",
                    "line": 10,
                    "detail": "Detail",
                    3: "bad-finding-key",
                }
            ],
        )

        for bad_payload in (top_level_int_key, nested_evidence_int_key, nested_finding_int_key):
            res = validate_acp_review_verdict(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                prompt_result=_prompt_result(),
                payload=bad_payload,
                observed_head_sha=BASE_SHA,
                changed_files=["src/app.py"],
                excluded_contributors=["codex"],
            )
            self.assertFalse(res.accepted)
            self.assertEqual(res.outcome, "unknown")
            self.assertEqual(res.reason, "malformed_result")
            self.assertIsNone(res.gate_signal)

        bad_builder = dict(_valid_builder_payload())
        bad_builder[99] = "unexpected"  # type: ignore[index]
        res_builder = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(role="builder"),
            payload=bad_builder,
            observed_head_sha=NEW_SHA,
        )
        self.assertFalse(res_builder.accepted)
        self.assertEqual(res_builder.outcome, "unknown")
        self.assertEqual(res_builder.reason, "malformed_result")

    def test_verdict_artifact_enforces_validated_pr_number_binding(self) -> None:
        payload_with_pr = _valid_review_payload()
        payload_with_pr["pr_number"] = 42
        validated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=42,
            prompt_result=_prompt_result(output_text=json.dumps(payload_with_pr)),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        self.assertTrue(validated.accepted)
        self.assertEqual(validated.pr_number, 42)
        self.assertEqual(validated.to_metadata_dict()["pr_number"], 42)

        artifact = build_acp_verdict_artifact_payload(
            validated,
            lane_id="devin-acp",
            pr_number=42,
            trailer="<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->",
            comment_body=(
                f"Head SHA: `{BASE_SHA}`\n\nSummary: Clean review.\n\n"
                "<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->"
            ),
        )
        self.assertEqual(artifact["pr_number"], 42)

        with self.assertRaises(ValueError):
            build_acp_verdict_artifact_payload(
                validated,
                lane_id="devin-acp",
                pr_number=99,
                trailer="<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->",
                comment_body=(
                    f"Head SHA: `{BASE_SHA}`\n\nSummary: Clean review.\n\n"
                    "<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->"
                ),
            )

        # Payload-supplied pr_number (even when caller omitted pr_number) is also enforced.
        validated_from_payload = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(payload_with_pr)),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        self.assertEqual(validated_from_payload.pr_number, 42)
        with self.assertRaises(ValueError):
            build_acp_verdict_artifact_payload(
                validated_from_payload,
                lane_id="devin-acp",
                pr_number=77,
                trailer="<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->",
                comment_body=(
                    f"Head SHA: `{BASE_SHA}`\n\nSummary: Clean review.\n\n"
                    "<!-- DEVIN_ACP_AUDIT_STATE: devin-acp-audit-done -->"
                ),
            )

    def test_verdict_artifact_binds_trailer_comment_verdict_and_head_sha_fail_closed(self) -> None:
        pass_result = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(_valid_review_payload(verdict="PASS"))),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        blocked_result = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                output_text=json.dumps(
                    _valid_review_payload(
                        verdict="BLOCKED",
                        findings=[
                            {
                                "severity": "P1",
                                "title": "Real bug in handler",
                                "file": "src/app.py",
                                "line": 12,
                                "detail": "Guard missing.",
                            }
                        ],
                    )
                )
            ),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        assert pass_result.accepted and blocked_result.accepted

        codex_done = "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
        codex_blocked = "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
        claude_done = "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"

        # Matching PASS & BLOCKED payloads succeed (including "-audit" lane_id suffix).
        ok_pass = build_acp_verdict_artifact_payload(
            pass_result,
            lane_id="codex-audit",
            pr_number=42,
            trailer=codex_done,
            comment_body=(
                f"## Codex audit\n\nHead SHA: `{BASE_SHA}`\nCodex Audit: PASS\n\n"
                f"Summary:\n\nClean.\n\n{codex_done}\n"
            ),
        )
        self.assertEqual(ok_pass["verdict"], "PASS")
        self.assertEqual(ok_pass["trailer"], codex_done)

        ok_blocked = build_acp_verdict_artifact_payload(
            blocked_result,
            lane_id="codex",
            pr_number=42,
            trailer=codex_blocked,
            comment_body=(
                f"## Codex audit\n\nHead SHA: `{BASE_SHA}`\nVerdict: BLOCKED\n\n"
                f"Summary:\n\nBlocked.\n\n{codex_blocked}\n"
            ),
        )
        self.assertEqual(ok_blocked["verdict"], "BLOCKED")
        self.assertEqual(ok_blocked["trailer"], codex_blocked)

        # Fail-closed rejections:
        bad_cases = [
            # Stale PASS trailer on BLOCKED verdict
            (
                blocked_result,
                "codex",
                codex_done,
                f"Head SHA: `{BASE_SHA}`\nVerdict: BLOCKED\n\n{codex_done}\n",
            ),
            # BLOCKED trailer on PASS verdict
            (
                pass_result,
                "codex",
                codex_blocked,
                f"Head SHA: `{BASE_SHA}`\nVerdict: PASS\n\n{codex_blocked}\n",
            ),
            # Opposite lane trailer
            (
                pass_result,
                "codex",
                claude_done,
                f"Head SHA: `{BASE_SHA}`\nVerdict: PASS\n\n{claude_done}\n",
            ),
            # Comment missing canonical trailer
            (
                blocked_result,
                "codex",
                codex_blocked,
                f"Head SHA: `{BASE_SHA}`\nVerdict: BLOCKED\n\nNo trailer here.\n",
            ),
            # Comment containing conflicting done + blocked trailers
            (
                blocked_result,
                "codex",
                codex_blocked,
                f"Head SHA: `{BASE_SHA}`\nVerdict: BLOCKED\n\n{codex_done}\n{codex_blocked}\n",
            ),
            # Comment containing opposite lane trailer alongside canonical trailer
            (
                pass_result,
                "codex",
                codex_done,
                f"Head SHA: `{BASE_SHA}`\nVerdict: PASS\n\n{codex_done}\n{claude_done}\n",
            ),
            # Comment containing stale requeue marker
            (
                pass_result,
                "codex",
                codex_done,
                f"Head SHA: `{BASE_SHA}`\nVerdict: PASS\n"
                f"<!-- CODE_MOWER_AUDIT_REQUEUE: kind=stale -->\n{codex_done}\n",
            ),
            # Comment missing validated head_sha
            (
                pass_result,
                "codex",
                codex_done,
                f"Verdict: PASS\n\nNo head SHA.\n\n{codex_done}\n",
            ),
            # Comment declaring mismatched Head SHA
            (
                pass_result,
                "codex",
                codex_done,
                f"Head SHA: `{NEW_SHA}`\n(also mentions {BASE_SHA})\nVerdict: PASS\n\n{codex_done}\n",
            ),
            # Stale PASS verdict header on BLOCKED result
            (
                blocked_result,
                "codex",
                codex_blocked,
                f"Head SHA: `{BASE_SHA}`\nCodex Audit: PASS\n\n{codex_blocked}\n",
            ),
            # Stale Verdict: PASS header on BLOCKED result
            (
                blocked_result,
                "codex",
                codex_blocked,
                f"Head SHA: `{BASE_SHA}`\nVerdict: PASS\n\n{codex_blocked}\n",
            ),
            # Conflicting BLOCKED header on PASS result
            (
                pass_result,
                "codex",
                codex_done,
                f"Head SHA: `{BASE_SHA}`\nClaude Audit: BLOCKED\n\n{codex_done}\n",
            ),
            # Conflicting UNKNOWN header on PASS result
            (
                pass_result,
                "codex",
                codex_done,
                f"Head SHA: `{BASE_SHA}`\nVerdict: UNKNOWN\n\n{codex_done}\n",
            ),
            # Invalid lane_id
            (
                pass_result,
                "-audit",
                codex_done,
                f"Head SHA: `{BASE_SHA}`\nVerdict: PASS\n\n{codex_done}\n",
            ),
        ]
        for idx, (res, lane, bad_trailer, bad_body) in enumerate(bad_cases):
            with self.subTest(case=idx):
                with self.assertRaises(ValueError):
                    build_acp_verdict_artifact_payload(
                        res,
                        lane_id=lane,
                        pr_number=42,
                        trailer=bad_trailer,
                        comment_body=bad_body,
                    )

        # Reject boolean duration_seconds cleanly.
        with self.assertRaises(ValueError):
            build_acp_verdict_artifact_payload(
                pass_result,
                lane_id="codex",
                pr_number=42,
                trailer=codex_done,
                comment_body=f"Head SHA: `{BASE_SHA}`\nVerdict: PASS\n\n{codex_done}\n",
                duration_seconds=True,  # type: ignore[arg-type]
            )

    def test_unpaired_surrogates_fail_closed_as_malformed_result(self) -> None:
        raw_surrogate_str = '{"summary": "\ud800"}'
        escaped_surrogate_json = json.dumps({**_valid_review_payload(), "summary": "\ud800"})
        mapping_surrogate = {**_valid_review_payload(), "summary": "\ud800"}

        for bad in (raw_surrogate_str, escaped_surrogate_json, mapping_surrogate):
            res = validate_acp_review_verdict(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                prompt_result=_prompt_result(),
                payload=bad,
                observed_head_sha=BASE_SHA,
                changed_files=["src/app.py"],
                excluded_contributors=["codex"],
            )
            self.assertFalse(res.accepted)
            self.assertEqual(res.outcome, "unknown")
            self.assertEqual(res.reason, "malformed_result")
            self.assertIsNone(res.gate_signal)

    def test_pass_requires_complete_changed_file_coverage(self) -> None:
        changed = ["src/app.py", "src/auth.py"]
        partial_pass = _valid_review_payload(
            verdict="PASS",
            reviewed_files=["src/app.py"],
        )
        res_partial = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(partial_pass)),
            changed_files=changed,
        )
        self.assertFalse(res_partial.accepted)
        self.assertEqual(res_partial.outcome, "incomplete")
        self.assertEqual(res_partial.reason, "incomplete_changed_file_coverage")
        self.assertIsNone(res_partial.gate_signal)

        full_pass = _valid_review_payload(
            verdict="PASS",
            reviewed_files=["src/app.py", "src/auth.py"],
        )
        res_full = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(full_pass)),
            observed_head_sha=BASE_SHA,
            changed_files=changed,
            excluded_contributors=["codex"],
        )
        self.assertTrue(res_full.accepted)
        self.assertEqual(res_full.outcome, "PASS")
        self.assertEqual(res_full.gate_signal, "PASS")

        # Partial coverage may still report a valid BLOCKED finding.
        partial_blocked = _valid_review_payload(
            verdict="BLOCKED",
            reviewed_files=["src/app.py"],
            findings=[
                {
                    "severity": "P1",
                    "title": "Unchecked error branch",
                    "file": "src/app.py",
                    "line": 12,
                    "detail": "Returns stale value on timeout.",
                }
            ],
        )
        res_blocked = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(partial_blocked)),
            observed_head_sha=BASE_SHA,
            changed_files=changed,
            excluded_contributors=["codex"],
        )
        self.assertTrue(res_blocked.accepted)
        self.assertEqual(res_blocked.outcome, "BLOCKED")
        self.assertEqual(res_blocked.gate_signal, "BLOCKED")

    def test_preserves_legitimate_repo_paths_starting_with_a_or_b(self) -> None:
        # Legitimate paths a/foo.py and b/bar.py must not lose their leading segment.
        ok_pass = _valid_review_payload(
            verdict="PASS",
            reviewed_files=["a/foo.py", "b/bar.py"],
        )
        res_ok = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(ok_pass)),
            observed_head_sha=BASE_SHA,
            changed_files=["a/foo.py", "b/bar.py"],
            excluded_contributors=["codex"],
        )
        self.assertTrue(res_ok.accepted)
        self.assertEqual(res_ok.outcome, "PASS")

        # Distinct files a/foo.py and foo.py must not collapse into each other.
        res_mismatch_1 = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                output_text=json.dumps(_valid_review_payload(reviewed_files=["foo.py"]))
            ),
            changed_files=["a/foo.py"],
        )
        self.assertFalse(res_mismatch_1.accepted)
        self.assertEqual(res_mismatch_1.reason, "reviewed_file_outside_changed_files")

        res_mismatch_2 = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                output_text=json.dumps(_valid_review_payload(reviewed_files=["a/foo.py"]))
            ),
            changed_files=["foo.py"],
        )
        self.assertFalse(res_mismatch_2.accepted)
        self.assertEqual(res_mismatch_2.reason, "reviewed_file_outside_changed_files")

        # Finding file path b/bar.py is preserved verbatim.
        blocked_b = _valid_review_payload(
            verdict="BLOCKED",
            reviewed_files=["b/bar.py"],
            findings=[
                {
                    "severity": "P2",
                    "title": "Off-by-one boundary",
                    "file": "b/bar.py",
                    "line": 7,
                    "detail": "Slice excludes the final element.",
                }
            ],
        )
        res_b = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(blocked_b)),
            observed_head_sha=BASE_SHA,
            changed_files=["b/bar.py"],
            excluded_contributors=["codex"],
        )
        self.assertTrue(res_b.accepted)
        self.assertEqual(res_b.findings[0]["file"], "b/bar.py")

    def test_omitted_independent_review_inputs_fail_closed(self) -> None:
        pass_prompt = _prompt_result(output_text=json.dumps(_valid_review_payload(verdict="PASS")))
        blocked_prompt = _prompt_result(
            output_text=json.dumps(
                _valid_review_payload(
                    verdict="BLOCKED",
                    findings=[
                        {
                            "severity": "P1",
                            "title": "Missing auth check",
                            "file": "src/app.py",
                            "line": 10,
                            "detail": "Allows unauthenticated access.",
                        }
                    ],
                )
            )
        )
        cases = [
            (
                "missing_observed_head_sha",
                dict(
                    observed_head_sha=None,
                    changed_files=["src/app.py"],
                    excluded_contributors=["codex"],
                ),
                "missing:observed_head_sha",
            ),
            (
                "empty_observed_head_sha",
                dict(
                    observed_head_sha="   ",
                    changed_files=["src/app.py"],
                    excluded_contributors=["codex"],
                ),
                "missing:observed_head_sha",
            ),
            (
                "missing_changed_files",
                dict(
                    observed_head_sha=BASE_SHA,
                    changed_files=None,
                    excluded_contributors=["codex"],
                ),
                "missing:changed_files",
            ),
            (
                "empty_changed_files",
                dict(
                    observed_head_sha=BASE_SHA,
                    changed_files=[],
                    excluded_contributors=["codex"],
                ),
                "missing:changed_files",
            ),
            (
                "missing_independence_evidence",
                dict(
                    observed_head_sha=BASE_SHA,
                    changed_files=["src/app.py"],
                    excluded_contributors=None,
                    lineage=None,
                ),
                "missing:independence_evidence",
            ),
        ]
        for label, prompt in (("PASS", pass_prompt), ("BLOCKED", blocked_prompt)):
            for case_name, kwargs, expected_diag in cases:
                with self.subTest(verdict=label, case=case_name):
                    res = validate_acp_review_verdict(
                        job_id=JOB_ID,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=prompt,
                        **kwargs,
                    )
                    self.assertFalse(res.accepted)
                    self.assertEqual(res.outcome, "incomplete")
                    self.assertEqual(res.reason, "unverified_review_evidence")
                    self.assertIsNone(res.gate_signal)
                    self.assertIn(expected_diag, res.diagnostics)


class AcpBuilderValidationTests(unittest.TestCase):
    def test_accepts_builder_delivery_only_with_verified_commit_or_target_state(self) -> None:
        payload = _valid_builder_payload()
        prompt = _prompt_result(role="builder", output_text=json.dumps(payload))

        # Without independent observation, self-reported builder JSON is NOT accepted.
        unverified = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt,
        )
        self.assertFalse(unverified.accepted)
        self.assertFalse(unverified.delivered)
        self.assertEqual(unverified.outcome, "unknown")
        self.assertEqual(unverified.reason, "unverified_delivery_evidence")
        self.assertIsNone(unverified.gate_signal)

        # With lane_delivery TargetState showing head_advanced matching commit_sha -> accepted!
        before = TargetState(kind="pr", number="12", pr_number="12", head_sha=BASE_SHA)
        after = TargetState(kind="pr", number="12", pr_number="12", head_sha=NEW_SHA)
        delivered = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt,
            before_state=before,
            after_state=after,
        )
        self.assertTrue(delivered.accepted)
        self.assertTrue(delivered.delivered)
        self.assertEqual(delivered.outcome, "delivered")
        self.assertEqual(delivered.transition, TRANSITION_HEAD_ADVANCED)
        self.assertEqual(delivered.resulting_head_sha, NEW_SHA)
        self.assertIsNone(delivered.gate_signal)
        self.assertFalse(delivered.grants_merge_authority)

        # With observed_head_sha advancing to NEW_SHA -> accepted!
        by_sha = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt,
            observed_head_sha=NEW_SHA,
        )
        self.assertTrue(by_sha.accepted)
        self.assertEqual(by_sha.resulting_head_sha, NEW_SHA)

        # Validated pr_opened, no_change, and owner_action transitions.
        pr_opened = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt,
            before_state=TargetState(kind="issue", number="99"),
            after_state=TargetState(kind="issue", number="99", pr_number="100", head_sha=NEW_SHA),
        )
        self.assertTrue(pr_opened.accepted)
        self.assertEqual(pr_opened.transition, TRANSITION_PR_OPENED)

        no_change = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                role="builder",
                output_text=json.dumps(
                    _valid_builder_payload(commit_sha=BASE_SHA, declared_outcome=TRANSITION_NO_CHANGE)
                ),
            ),
            before_state=TargetState(kind="pr", number="12", pr_number="12", head_sha=BASE_SHA),
            after_state=TargetState(
                kind="pr",
                number="12",
                pr_number="12",
                head_sha=BASE_SHA,
                runner_comment_id="9001",
            ),
        )
        self.assertTrue(no_change.accepted)
        self.assertEqual(no_change.transition, TRANSITION_NO_CHANGE)

        owner_act = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                role="builder",
                output_text=json.dumps(
                    _valid_builder_payload(
                        commit_sha=BASE_SHA,
                        declared_outcome=TRANSITION_OWNER_ACTION,
                    )
                ),
            ),
            before_state=TargetState(kind="pr", number="12", pr_number="12", head_sha=BASE_SHA),
            after_state=TargetState(
                kind="pr",
                number="12",
                pr_number="12",
                head_sha=BASE_SHA,
                labels=(OWNER_ACTION_LABEL,),
                runner_comment_id="9002",
            ),
        )
        self.assertTrue(owner_act.accepted)
        self.assertEqual(owner_act.transition, TRANSITION_OWNER_ACTION)

    def test_rejects_builder_commit_mismatch_incomplete_snapshot_and_end_turn_only(self) -> None:
        # end_turn without structured payload fails closed.
        end_turn_only = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(role="builder", stop_reason="end_turn", output_text="Done!"),
            observed_head_sha=NEW_SHA,
        )
        self.assertFalse(end_turn_only.accepted)
        self.assertEqual(end_turn_only.outcome, "incomplete")

        # Claimed commit does not match observed commit.
        mismatch = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                role="builder",
                output_text=json.dumps(_valid_builder_payload(commit_sha=OTHER_SHA)),
            ),
            observed_head_sha=NEW_SHA,
        )
        self.assertFalse(mismatch.accepted)
        self.assertEqual(mismatch.reason, "commit_sha_mismatch")

        # Incomplete GitHub snapshot stays unknown.
        incomplete_snap = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                role="builder",
                output_text=json.dumps(_valid_builder_payload()),
            ),
            before_state=TargetState(kind="pr", number="12", pr_number="12", head_sha=BASE_SHA),
            after_state=TargetState(
                kind="pr",
                number="12",
                pr_number="12",
                head_sha=NEW_SHA,
                snapshot_complete=False,
            ),
        )
        self.assertFalse(incomplete_snap.accepted)
        self.assertEqual(incomplete_snap.outcome, "unknown")
        self.assertEqual(incomplete_snap.transition, TRANSITION_UNKNOWN)

        # Bounded no_change and owner_action deliveries reject mismatched observed_head_sha.
        for declared, extra_after in (
            (TRANSITION_NO_CHANGE, {"runner_comment_id": "9001"}),
            (TRANSITION_OWNER_ACTION, {"labels": (OWNER_ACTION_LABEL,), "runner_comment_id": "9002"}),
        ):
            with self.subTest(declared=declared):
                stale_bounded = validate_acp_builder_result(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=_prompt_result(
                        role="builder",
                        output_text=json.dumps(
                            _valid_builder_payload(commit_sha=BASE_SHA, declared_outcome=declared)
                        ),
                    ),
                    before_state=TargetState(kind="pr", number="12", pr_number="12", head_sha=BASE_SHA),
                    after_state=TargetState(
                        kind="pr",
                        number="12",
                        pr_number="12",
                        head_sha=BASE_SHA,
                        **extra_after,
                    ),
                    observed_head_sha=OTHER_SHA,
                )
                self.assertFalse(stale_bounded.accepted)
                self.assertEqual(stale_bounded.outcome, "failed")
                self.assertEqual(stale_bounded.reason, "observed_head_sha_mismatch")

        # Unsupported declared_outcome is rejected consistently on both evidence paths.
        bad_declared_payload = _valid_builder_payload(declared_outcome="magic_done")
        bad_via_sha = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(role="builder", output_text=json.dumps(bad_declared_payload)),
            observed_head_sha=NEW_SHA,
        )
        self.assertFalse(bad_via_sha.accepted)
        self.assertEqual(bad_via_sha.reason, "invalid_declared_outcome")

        bad_via_state = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(role="builder", output_text=json.dumps(bad_declared_payload)),
            before_state=TargetState(kind="pr", number="12", pr_number="12", head_sha=BASE_SHA),
            after_state=TargetState(kind="pr", number="12", pr_number="12", head_sha=NEW_SHA),
        )
        self.assertFalse(bad_via_state.accepted)
        self.assertEqual(bad_via_state.reason, "invalid_declared_outcome")

    def test_non_commit_deliveries_reject_malformed_commit_sha_and_allow_omitted(self) -> None:
        for declared, extra_after in (
            (TRANSITION_NO_CHANGE, {"runner_comment_id": "9001"}),
            (TRANSITION_OWNER_ACTION, {"labels": (OWNER_ACTION_LABEL,), "runner_comment_id": "9002"}),
        ):
            before = TargetState(kind="pr", number="12", pr_number="12", head_sha=BASE_SHA)
            after = TargetState(kind="pr", number="12", pr_number="12", head_sha=BASE_SHA, **extra_after)

            # Explicitly supplied malformed commit_sha MUST fail closed!
            for bad_commit in ("not-a-sha", "", "   ", 12345):
                with self.subTest(declared=declared, bad_commit=bad_commit):
                    bad_payload = _valid_builder_payload(declared_outcome=declared)
                    bad_payload["evidence"] = {"commit_sha": bad_commit, "note": "checked"}
                    res = validate_acp_builder_result(
                        job_id=JOB_ID,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=_prompt_result(role="builder", output_text=json.dumps(bad_payload)),
                        before_state=before,
                        after_state=after,
                    )
                    self.assertFalse(res.accepted)
                    self.assertFalse(res.delivered)
                    self.assertEqual(res.outcome, "failed")
                    self.assertEqual(res.reason, "invalid_commit_sha")

            # Explicitly omitted (absent or None) commit_sha is accepted cleanly.
            for omit_evidence in ({"note": "no code change needed"}, {"commit_sha": None, "note": "owner needed"}):
                with self.subTest(declared=declared, omit_evidence=omit_evidence):
                    ok_payload = _valid_builder_payload(declared_outcome=declared)
                    ok_payload["evidence"] = omit_evidence
                    res_ok = validate_acp_builder_result(
                        job_id=JOB_ID,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=_prompt_result(role="builder", output_text=json.dumps(ok_payload)),
                        before_state=before,
                        after_state=after,
                    )
                    self.assertTrue(res_ok.accepted)
                    self.assertTrue(res_ok.delivered)
                    self.assertEqual(res_ok.transition, declared)

    def test_preserves_exact_job_id_matching_acp_run_binding_without_truncation_or_space_collapse(
        self,
    ) -> None:
        from pathlib import Path
        import tempfile

        from code_mower.acp.models import AcpRunBinding

        long_job_a = "job-" + ("a" * 200) + "-tail-a"
        long_job_b = "job-" + ("a" * 200) + "-tail-b"
        spaced_job = "job  with   internal  spaces"
        collapsed_job = "job with internal spaces"

        with tempfile.TemporaryDirectory() as tmpdir:
            for exact_job, mismatched_job in (
                (long_job_a, long_job_b),
                (spaced_job, collapsed_job),
            ):
                with self.subTest(exact_job_len=len(exact_job)):
                    rev_binding = AcpRunBinding(
                        checkout_path=Path(tmpdir),
                        role="reviewer",
                        job_id=f"  {exact_job}  ",
                        expected_head_sha=BASE_SHA,
                    )
                    self.assertEqual(rev_binding.job_id, exact_job)
                    rev_payload = _valid_review_payload(job_id=exact_job)
                    rev_prompt = _prompt_result(
                        role="reviewer",
                        job_id=rev_binding.job_id,
                        output_text=json.dumps(rev_payload),
                    )
                    rev_ok = validate_acp_review_verdict(
                        job_id=exact_job,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=rev_prompt,
                        observed_head_sha=BASE_SHA,
                        changed_files=["src/app.py"],
                        excluded_contributors=["codex"],
                    )
                    self.assertTrue(rev_ok.accepted)
                    self.assertEqual(rev_ok.gate_signal, "PASS")
                    self.assertEqual(rev_ok.job_id, exact_job)

                    # Actual mismatch (differing only after char 180 or in internal spacing)
                    # MUST still fail closed as job_id_mismatch!
                    rev_bad = validate_acp_review_verdict(
                        job_id=mismatched_job,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=rev_prompt,
                        observed_head_sha=BASE_SHA,
                        changed_files=["src/app.py"],
                        excluded_contributors=["codex"],
                    )
                    self.assertFalse(rev_bad.accepted)
                    self.assertIsNone(rev_bad.gate_signal)
                    self.assertEqual(rev_bad.reason, "job_id_mismatch")

                    bld_binding = AcpRunBinding(
                        checkout_path=Path(tmpdir),
                        role="builder",
                        job_id=exact_job,
                        expected_head_sha=BASE_SHA,
                    )
                    bld_payload = _valid_builder_payload(job_id=exact_job)
                    bld_prompt = _prompt_result(
                        role="builder",
                        job_id=bld_binding.job_id,
                        output_text=json.dumps(bld_payload),
                    )
                    bld_ok = validate_acp_builder_result(
                        job_id=exact_job,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=bld_prompt,
                        observed_head_sha=NEW_SHA,
                    )
                    self.assertTrue(bld_ok.accepted)
                    self.assertTrue(bld_ok.delivered)
                    self.assertEqual(bld_ok.job_id, exact_job)

                    bld_bad = validate_acp_builder_result(
                        job_id=mismatched_job,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=bld_prompt,
                        observed_head_sha=NEW_SHA,
                    )
                    self.assertFalse(bld_bad.accepted)
                    self.assertFalse(bld_bad.delivered)
                    self.assertEqual(bld_bad.reason, "job_id_mismatch")

    def test_rejects_conflicting_repository_and_pr_number_in_prompt_binding_summary(self) -> None:
        rev_payload = _valid_review_payload()
        rev_payload["pr_number"] = 42
        bld_payload = _valid_builder_payload()

        for binding_key in ("binding_summary", "binding"):
            # Conflicting repository rejected fail-closed for both reviewer and builder.
            for bad_repo in ("other-org/other-repo", 123, "not-a-valid-repo"):
                with self.subTest(binding_key=binding_key, bad_repo=bad_repo):
                    rev_prompt = {
                        "stop_reason": "end_turn",
                        "output_text": json.dumps(rev_payload),
                        "provenance": {"agent_id": "devin", "model_id": "devin-v2"},
                        binding_key: {
                            "role": "reviewer",
                            "job_id": JOB_ID,
                            "expected_head_sha": BASE_SHA,
                            "repository": bad_repo,
                            "pr_number": 42,
                        },
                    }
                    res_rev = validate_acp_review_verdict(
                        job_id=JOB_ID,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        pr_number=42,
                        prompt_result=rev_prompt,
                        observed_head_sha=BASE_SHA,
                        changed_files=["src/app.py"],
                        excluded_contributors=["codex"],
                    )
                    self.assertFalse(res_rev.accepted)
                    self.assertIsNone(res_rev.gate_signal)
                    self.assertEqual(res_rev.reason, "repository_mismatch")

                    bld_prompt = {
                        "stop_reason": "end_turn",
                        "output_text": json.dumps(bld_payload),
                        "provenance": {"agent_id": "devin", "model_id": "devin-v2"},
                        binding_key: {
                            "role": "builder",
                            "job_id": JOB_ID,
                            "expected_head_sha": BASE_SHA,
                            "repository": bad_repo,
                            "pr_number": 42,
                        },
                    }
                    res_bld = validate_acp_builder_result(
                        job_id=JOB_ID,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        pr_number=42,
                        prompt_result=bld_prompt,
                        observed_head_sha=NEW_SHA,
                    )
                    self.assertFalse(res_bld.accepted)
                    self.assertFalse(res_bld.delivered)
                    self.assertEqual(res_bld.reason, "repository_mismatch")

            # Conflicting or non-int/bool pr_number rejected fail-closed for both roles.
            for bad_pr in (99, True, 0, -5, "42"):
                with self.subTest(binding_key=binding_key, bad_pr=bad_pr):
                    rev_prompt = {
                        "stop_reason": "end_turn",
                        "output_text": json.dumps(rev_payload),
                        "provenance": {"agent_id": "devin", "model_id": "devin-v2"},
                        binding_key: {
                            "role": "reviewer",
                            "job_id": JOB_ID,
                            "expected_head_sha": BASE_SHA,
                            "repository": REPO,
                            "pr_number": bad_pr,
                        },
                    }
                    res_rev = validate_acp_review_verdict(
                        job_id=JOB_ID,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        pr_number=42,
                        prompt_result=rev_prompt,
                        observed_head_sha=BASE_SHA,
                        changed_files=["src/app.py"],
                        excluded_contributors=["codex"],
                    )
                    self.assertFalse(res_rev.accepted)
                    self.assertIsNone(res_rev.gate_signal)
                    self.assertEqual(res_rev.reason, "pr_number_mismatch")

                    bld_prompt = {
                        "stop_reason": "end_turn",
                        "output_text": json.dumps(bld_payload),
                        "provenance": {"agent_id": "devin", "model_id": "devin-v2"},
                        binding_key: {
                            "role": "builder",
                            "job_id": JOB_ID,
                            "expected_head_sha": BASE_SHA,
                            "repository": REPO,
                            "pr_number": bad_pr,
                        },
                    }
                    res_bld = validate_acp_builder_result(
                        job_id=JOB_ID,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        pr_number=42,
                        prompt_result=bld_prompt,
                        observed_head_sha=NEW_SHA,
                    )
                    self.assertFalse(res_bld.accepted)
                    self.assertFalse(res_bld.delivered)
                    self.assertEqual(res_bld.reason, "pr_number_mismatch")

            # Matching repository (normalized) + pr_number accepted cleanly.
            ok_rev_prompt = {
                "stop_reason": "end_turn",
                "output_text": json.dumps(rev_payload),
                "provenance": {"agent_id": "devin", "model_id": "devin-v2"},
                binding_key: {
                    "role": "reviewer",
                    "job_id": JOB_ID,
                    "expected_head_sha": BASE_SHA,
                    "repository": "  ACME/Widget  ",
                    "pr_number": 42,
                },
            }
            ok_rev = validate_acp_review_verdict(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                pr_number=42,
                prompt_result=ok_rev_prompt,
                observed_head_sha=BASE_SHA,
                changed_files=["src/app.py"],
                excluded_contributors=["codex"],
            )
            self.assertTrue(ok_rev.accepted)
            self.assertEqual(ok_rev.gate_signal, "PASS")

            ok_bld_prompt = {
                "stop_reason": "end_turn",
                "output_text": json.dumps(bld_payload),
                "provenance": {"agent_id": "devin", "model_id": "devin-v2"},
                binding_key: {
                    "role": "builder",
                    "job_id": JOB_ID,
                    "expected_head_sha": BASE_SHA,
                    "repository": "ACME/Widget",
                    "pr_number": 42,
                },
            }
            ok_bld = validate_acp_builder_result(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                pr_number=42,
                prompt_result=ok_bld_prompt,
                observed_head_sha=NEW_SHA,
            )
            self.assertTrue(ok_bld.accepted)
            self.assertTrue(ok_bld.delivered)

    def test_builder_delivery_snapshots_must_match_expected_pr_number_and_repository(self) -> None:
        bld_payload = _valid_builder_payload()
        prompt = _prompt_result(role="builder", output_text=json.dumps(bld_payload))

        # Both before_state and after_state belong to unrelated PR #99 while expected pr_number=42:
        # MUST fail closed BEFORE classify_delivery()!
        before_99 = TargetState(kind="pr", number="99", pr_number="99", head_sha=BASE_SHA)
        after_99 = TargetState(kind="pr", number="99", pr_number="99", head_sha=NEW_SHA)
        res_wrong_pr = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=42,
            prompt_result=prompt,
            before_state=before_99,
            after_state=after_99,
        )
        self.assertFalse(res_wrong_pr.accepted)
        self.assertFalse(res_wrong_pr.delivered)
        self.assertEqual(res_wrong_pr.outcome, "failed")
        self.assertEqual(res_wrong_pr.reason, "pr_number_mismatch")

        # Missing pr_number on after_state when pr_number=42 is required also fails closed.
        before_42 = TargetState(kind="pr", number="42", pr_number="42", head_sha=BASE_SHA)
        after_missing_pr = TargetState(kind="pr", number="42", pr_number="", head_sha=NEW_SHA)
        res_missing_pr = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=42,
            prompt_result=prompt,
            before_state=before_42,
            after_state=after_missing_pr,
        )
        self.assertFalse(res_missing_pr.accepted)
        self.assertEqual(res_missing_pr.reason, "pr_number_mismatch")

        # Matching PR #42 snapshots advance cleanly.
        after_42 = TargetState(kind="pr", number="42", pr_number="42", head_sha=NEW_SHA)
        res_ok_42 = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=42,
            prompt_result=prompt,
            before_state=before_42,
            after_state=after_42,
        )
        self.assertTrue(res_ok_42.accepted)
        self.assertTrue(res_ok_42.delivered)
        self.assertEqual(res_ok_42.transition, TRANSITION_HEAD_ADVANCED)

        # Issue -> PR opened: matches expected pr_number=42 when opened as PR #42, rejects PR #99.
        before_issue = TargetState(kind="issue", number="10", pr_number="", head_sha="")
        after_open_99 = TargetState(kind="issue", number="10", pr_number="99", head_sha=NEW_SHA)
        res_open_wrong = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=42,
            prompt_result=prompt,
            before_state=before_issue,
            after_state=after_open_99,
        )
        self.assertFalse(res_open_wrong.accepted)
        self.assertEqual(res_open_wrong.reason, "pr_number_mismatch")

        after_open_42 = TargetState(kind="issue", number="10", pr_number="42", head_sha=NEW_SHA)
        res_open_ok = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=42,
            prompt_result=prompt,
            before_state=before_issue,
            after_state=after_open_42,
        )
        self.assertTrue(res_open_ok.accepted)
        self.assertEqual(res_open_ok.transition, TRANSITION_PR_OPENED)

        # Unicode superscript digits ("²") and oversized >4300-digit PR strings fail closed
        # as structured rejections instead of raising ValueError in int().
        for bad_pr_str in ("²", "9" * 5000):
            bad_before = TargetState(kind="pr", number=bad_pr_str, pr_number=bad_pr_str, head_sha=BASE_SHA)
            bad_after = TargetState(kind="pr", number=bad_pr_str, pr_number=bad_pr_str, head_sha=NEW_SHA)
            res_bad_pr = validate_acp_builder_result(
                job_id=JOB_ID,
                repository=REPO,
                expected_head_sha=BASE_SHA,
                pr_number=42,
                prompt_result=prompt,
                before_state=bad_before,
                after_state=bad_after,
            )
            self.assertFalse(res_bad_pr.accepted)
            self.assertFalse(res_bad_pr.delivered)
            self.assertEqual(res_bad_pr.outcome, "failed")
            self.assertEqual(res_bad_pr.reason, "pr_number_mismatch")

        # Snapshot carrying a mismatched repository attribute fails closed as repository_mismatch.
        class _RepoTaggedState(TargetState):
            repository: str = "other-org/other-repo"

        bad_repo_after = _RepoTaggedState(kind="pr", number="42", pr_number="42", head_sha=NEW_SHA)
        res_bad_repo = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=42,
            prompt_result=prompt,
            before_state=before_42,
            after_state=bad_repo_after,
        )
        self.assertFalse(res_bad_repo.accepted)
        self.assertEqual(res_bad_repo.reason, "repository_mismatch")

    def test_reviewer_validator_enforces_bound_pr_number_when_pr_number_arg_is_omitted(self) -> None:
        base_prompt = _prompt_result()
        for binding_key in ("binding_summary", "binding"):
            with self.subTest(binding_key=binding_key):
                # Payload claims PR #99 while prompt binding says PR #42 (and caller omits pr_number):
                # MUST fail closed with pr_number_mismatch!
                bad_payload = _valid_review_payload()
                bad_payload["pr_number"] = 99
                if binding_key == "binding_summary":
                    bad_prompt: AcpPromptResult | dict = AcpPromptResult(
                        **{
                            **base_prompt.__dict__,
                            "output_text": json.dumps(bad_payload),
                            "binding_summary": {**base_prompt.binding_summary, "pr_number": 42},
                        }
                    )
                else:
                    bad_prompt = {
                        "stop_reason": "end_turn",
                        "output_text": json.dumps(bad_payload),
                        "provenance": {"agent_id": "devin", "model_id": "devin-v2"},
                        "binding": {
                            "role": "reviewer",
                            "job_id": JOB_ID,
                            "expected_head_sha": BASE_SHA,
                            "repository": REPO,
                            "pr_number": 42,
                        },
                    }
                res_bad = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=bad_prompt,
                    observed_head_sha=BASE_SHA,
                    changed_files=["src/app.py"],
                    excluded_contributors=["codex"],
                )
                self.assertFalse(res_bad.accepted)
                self.assertIsNone(res_bad.gate_signal)
                self.assertEqual(res_bad.reason, "pr_number_mismatch")

                # Matching PR #42 (or payload omitting pr_number) accepts cleanly with pr_number=42!
                for include_pr in (True, False):
                    ok_payload = _valid_review_payload()
                    if include_pr:
                        ok_payload["pr_number"] = 42
                    if binding_key == "binding_summary":
                        ok_prompt: AcpPromptResult | dict = AcpPromptResult(
                            **{
                                **base_prompt.__dict__,
                                "output_text": json.dumps(ok_payload),
                                "binding_summary": {**base_prompt.binding_summary, "pr_number": 42},
                            }
                        )
                    else:
                        ok_prompt = {
                            "stop_reason": "end_turn",
                            "output_text": json.dumps(ok_payload),
                            "provenance": {"agent_id": "devin", "model_id": "devin-v2"},
                            "binding": {
                                "role": "reviewer",
                                "job_id": JOB_ID,
                                "expected_head_sha": BASE_SHA,
                                "repository": REPO,
                                "pr_number": 42,
                            },
                        }
                    res_ok = validate_acp_review_verdict(
                        job_id=JOB_ID,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=ok_prompt,
                        observed_head_sha=BASE_SHA,
                        changed_files=["src/app.py"],
                        excluded_contributors=["codex"],
                    )
                    self.assertTrue(res_ok.accepted)
                    self.assertEqual(res_ok.gate_signal, "PASS")
                    self.assertEqual(res_ok.pr_number, 42)

    def test_preserves_leading_and_trailing_spaces_in_repo_relative_file_names(self) -> None:
        # Distinct git paths differing only in trailing/leading whitespace remain distinct!
        changed = ["foo.py", "foo.py ", " dir/notes .md "]
        payload_ok = _valid_review_payload(
            verdict="BLOCKED",
            reviewed_files=["foo.py", "foo.py ", " dir/notes .md "],
            findings=[
                {
                    "severity": "P2",
                    "file": "foo.py ",
                    "line": 12,
                    "title": "Issue in trailing-space file",
                    "detail": "Targets the exact file with trailing space.",
                },
                {
                    "severity": "P2",
                    "file": " dir/notes .md ",
                    "line": 3,
                    "title": "Issue in spaced directory file",
                    "detail": "Targets exact spaced path.",
                },
            ],
        )
        res_ok = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(payload_ok)),
            observed_head_sha=BASE_SHA,
            changed_files=changed,
            excluded_contributors=["codex"],
        )
        self.assertTrue(res_ok.accepted)
        self.assertEqual(res_ok.gate_signal, "BLOCKED")
        self.assertEqual([f["file"] for f in res_ok.findings], ["foo.py ", " dir/notes .md "])

        # Finding targeting "foo.py " MUST NOT match changed_files=["foo.py"] (no whitespace stripping!).
        payload_mismatch = _valid_review_payload(
            verdict="BLOCKED",
            reviewed_files=["foo.py"],
            findings=[
                {
                    "severity": "P2",
                    "file": "foo.py ",
                    "line": 12,
                    "title": "Mismatched trailing space",
                    "detail": "Does not match foo.py.",
                }
            ],
        )
        res_mismatch = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(payload_mismatch)),
            observed_head_sha=BASE_SHA,
            changed_files=["foo.py"],
            excluded_contributors=["codex"],
        )
        self.assertFalse(res_mismatch.accepted)
        self.assertIsNone(res_mismatch.gate_signal)
        self.assertEqual(res_mismatch.reason, "finding_outside_changed_files")


class AcpTelemetryDeduplicationAndCostTests(unittest.TestCase):
    def _provenance(self, role: str = "reviewer") -> AcpProvenance:
        return extract_acp_provenance(
            _prompt_result(role=role),
            role=role,
            agent_product="devin",
            model_id="devin-review-v2",
            adapter_version=__version__,
        )

    def test_deduplicates_duplicate_partial_and_replayed_notifications(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance(),
            started_at=t0,
        )

        u1 = AcpUpdateEvent(
            sequence=1,
            session_id="s1",
            kind="tool_call",
            payload={
                "sessionUpdate": "tool_call",
                "notificationId": "notif-1",
                "toolCallId": "tc-1",
                "kind": "read",
                "status": "in_progress",
            },
        )
        ev1 = projector.project_update(u1, timestamp=t0 + timedelta(seconds=1))
        self.assertIsNotNone(ev1)
        assert ev1 is not None
        self.assertEqual(ev1["acp_telemetry"]["counts"]["tool_calls_started"], 1)
        self.assertEqual(ev1["acp_telemetry"]["latency_ms"], 1000.0)

        # Exact replay (same sequence & notificationId) -> deduplicated.
        self.assertIsNone(projector.project_update(u1, timestamp=t0 + timedelta(seconds=2)))

        # Partial redundant in_progress update for same toolCallId -> deduplicated.
        u2_partial = AcpUpdateEvent(
            sequence=2,
            session_id="s1",
            kind="tool_call_update",
            payload={
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-1",
                "status": "in_progress",
            },
        )
        self.assertIsNone(projector.project_update(u2_partial, timestamp=t0 + timedelta(seconds=3)))

        # Terminal completion for tc-1 counted ONCE.
        u3_done = AcpUpdateEvent(
            sequence=3,
            session_id="s1",
            kind="tool_call_update",
            payload={
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-1",
                "status": "completed",
            },
        )
        ev3 = projector.project_update(u3_done, timestamp=t0 + timedelta(seconds=4))
        self.assertIsNotNone(ev3)
        assert ev3 is not None
        self.assertEqual(ev3["acp_telemetry"]["counts"]["tool_calls_started"], 1)
        self.assertEqual(ev3["acp_telemetry"]["counts"]["tool_calls_completed"], 1)

        # Replayed completion with a NEW sequence number -> still deduplicated, never double-counted!
        u4_replayed_done = AcpUpdateEvent(
            sequence=4,
            session_id="s1",
            kind="tool_call_update",
            payload={
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-1",
                "status": "completed",
            },
        )
        self.assertIsNone(projector.project_update(u4_replayed_done, timestamp=t0 + timedelta(seconds=5)))

        # Stale out-of-order in_progress after completion -> ignored!
        u5_stale = AcpUpdateEvent(
            sequence=5,
            session_id="s1",
            kind="tool_call_update",
            payload={
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-1",
                "status": "in_progress",
            },
        )
        self.assertIsNone(projector.project_update(u5_stale, timestamp=t0 + timedelta(seconds=6)))

        # Replayed permission wait and cancellation are also idempotent.
        self.assertIsNotNone(
            projector.project_permission_wait(
                tool_category="execute",
                tool_call_id="tc-perm-1",
                timestamp=t0 + timedelta(seconds=7),
            )
        )
        self.assertIsNone(
            projector.project_permission_wait(
                tool_category="execute",
                tool_call_id="tc-perm-1",
                timestamp=t0 + timedelta(seconds=8),
            )
        )
        cancel_ev = projector.project_cancellation(timestamp=t0 + timedelta(seconds=9))
        self.assertIsNotNone(cancel_ev)
        self.assertIsNone(projector.project_cancellation(timestamp=t0 + timedelta(seconds=10)))

        assert cancel_ev is not None
        counts = cancel_ev["acp_telemetry"]["counts"]
        self.assertEqual(counts["tool_calls_started"], 1)
        self.assertEqual(counts["tool_calls_completed"], 1)
        self.assertEqual(counts["permission_waits"], 1)
        self.assertEqual(counts["cancellations"], 1)
        self.assertGreaterEqual(counts["updates_deduplicated"], 4)

    def test_cumulative_cost_is_never_summed_and_context_window_is_not_billing_usage(self) -> None:
        tracker = AcpCostTracker()

        # Context window update with NO cost leaves cost and billing usage unknown.
        r0 = tracker.record_usage_update({"used": 14500, "size": 200000}, dedupe_key="u0")
        self.assertFalse(r0.recorded)
        self.assertEqual(r0.anomaly, "missing_cost")
        snap0 = tracker.snapshot()
        self.assertEqual(snap0["status"], "unknown")
        self.assertIsNone(snap0["cumulative_amount"])
        self.assertTrue(snap0["missing_cost"])
        ctx = tracker.context_window_snapshot()
        self.assertEqual(ctx, {"used": 14500, "size": 200000, "is_billing_usage": False})
        billing = tracker.billing_usage_snapshot()
        self.assertEqual(billing["status"], "unknown")
        self.assertIsNone(billing["input_tokens"])
        self.assertIsNone(billing["output_tokens"])
        self.assertIsNone(billing["total_tokens"])

        # Monotonic cumulative snapshots: 0.05 -> 0.12 -> 0.12 (dup) -> 0.20 USD.
        r1 = tracker.record_usage_update(
            {"used": 18000, "size": 200000, "cost": {"amount": 0.05, "currency": "USD"}},
            dedupe_key="u1",
        )
        r2 = tracker.record_usage_update(
            {"used": 25000, "size": 200000, "cost": {"amount": 0.12, "currency": "USD"}},
            dedupe_key="u2",
        )
        # Replay of u2 is deduplicated.
        r2_dup = tracker.record_usage_update(
            {"used": 25000, "size": 200000, "cost": {"amount": 0.12, "currency": "USD"}},
            dedupe_key="u2",
        )
        # Repeated snapshot under new key yields zero delta (never summed!).
        r3_same = tracker.record_usage_update(
            {"used": 26000, "size": 200000, "cost": {"amount": 0.12, "currency": "USD"}},
            dedupe_key="u3",
        )
        r4 = tracker.record_usage_update(
            {
                "used": 30000,
                "size": 200000,
                "cost": {
                    "amount": 0.20,
                    "currency": "USD",
                    "scope": "session",
                    "provenance": "provider_settled",
                    "settlement": "settled",
                },
            },
            dedupe_key="u4",
        )

        self.assertEqual(r1.delta, Decimal("0.05"))
        self.assertEqual(r2.delta, Decimal("0.07"))
        self.assertTrue(r2_dup.deduplicated)
        self.assertEqual(r3_same.delta, Decimal("0"))
        self.assertEqual(r4.delta, Decimal("0.08"))

        snap = tracker.snapshot()
        self.assertEqual(snap["status"], "settled")
        self.assertEqual(snap["currency"], "USD")
        self.assertEqual(snap["scope"], "session")
        self.assertEqual(snap["provenance"], "provider_settled")
        self.assertEqual(snap["settlement"], "settled")
        self.assertAlmostEqual(snap["cumulative_amount"], 0.20, places=6)
        self.assertFalse(snap["currency_changed"])
        self.assertFalse(snap["provider_reset_detected"])

    def test_cost_flags_currency_change_provider_reset_and_missing_currency_as_unknown(self) -> None:
        # Missing currency
        t_missing_curr = AcpCostTracker()
        res_mc = t_missing_curr.record_usage_update({"cost": {"amount": 0.10}})
        self.assertFalse(res_mc.recorded)
        self.assertEqual(res_mc.anomaly, "missing_currency")
        self.assertEqual(t_missing_curr.snapshot()["status"], "unknown")
        self.assertIsNone(t_missing_curr.snapshot()["cumulative_amount"])

        # Currency change USD -> EUR
        t_curr = AcpCostTracker()
        t_curr.record_usage_update({"cost": {"amount": 0.10, "currency": "USD"}}, dedupe_key="c1")
        res_cc = t_curr.record_usage_update({"cost": {"amount": 0.15, "currency": "EUR"}}, dedupe_key="c2")
        self.assertFalse(res_cc.recorded)
        self.assertEqual(res_cc.anomaly, "currency_changed")
        snap_cc = t_curr.snapshot()
        self.assertEqual(snap_cc["status"], "unknown")
        self.assertTrue(snap_cc["currency_changed"])
        self.assertIsNone(snap_cc["currency"])
        self.assertIsNone(snap_cc["cumulative_amount"])
        self.assertIn("currency_changed", snap_cc["anomalies"])

        # Provider reset 0.25 -> 0.04 USD
        t_reset = AcpCostTracker()
        t_reset.record_usage_update({"cost": {"amount": 0.25, "currency": "USD"}}, dedupe_key="r1")
        res_pr = t_reset.record_usage_update({"cost": {"amount": 0.04, "currency": "USD"}}, dedupe_key="r2")
        self.assertFalse(res_pr.recorded)
        self.assertEqual(res_pr.anomaly, "provider_reset")
        snap_pr = t_reset.snapshot()
        self.assertEqual(snap_pr["status"], "unknown")
        self.assertTrue(snap_pr["provider_reset_detected"])
        self.assertIsNone(snap_pr["cumulative_amount"])
        self.assertIn("provider_reset", snap_pr["anomalies"])

        # Invalid settlement / scope / provenance rejected as unknown.
        t_bad = AcpCostTracker()
        res_bad = t_bad.record_usage_update(
            {"cost": {"amount": 0.10, "currency": "USD", "settlement": "estimated"}}
        )
        self.assertFalse(res_bad.recorded)
        self.assertEqual(res_bad.anomaly, "invalid_settlement")
        self.assertEqual(t_bad.snapshot()["status"], "unknown")

    def test_existing_board_observation_and_cloud_event_schema_compatibility(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=12)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        projector.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="raw-sess",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "t1", "kind": "search", "status": "completed"},
            ),
            timestamp=t0 + timedelta(seconds=3),
        )
        projector.project_update(
            AcpUpdateEvent(
                sequence=2,
                session_id="raw-sess",
                kind="usage_update",
                payload={"sessionUpdate": "usage_update", "used": 8000, "size": 128000, "cost": {"amount": 0.18, "currency": "USD"}},
            ),
            timestamp=t0 + timedelta(seconds=6),
        )

        validated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(_valid_review_payload())),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        projector.project_completion(validated_result=validated, timestamp=t1)

        # Verify emitted boardEvent.v1 JSONL events round-trip cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "events.jsonl"
            store_path.write_text(
                "".join(json.dumps(ev, sort_keys=True) + "\n" for ev in projector.events),
                encoding="utf-8",
            )
            loaded = [
                json.loads(line)
                for line in store_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(loaded), len(projector.events))
            self.assertEqual(loaded[0]["schema"], "code_mower.boardEvent.v1")
            self.assertEqual(loaded[0]["type"], "acp_activity")

        # Validate full code_mower.boardObservation.v1 record with our projected run & measurements.
        session_hex = "a" * 32
        worktree_id = "sha256:" + ("b" * 64)
        run = projector.to_board_run_observation(
            run_id="acp-run-1",
            session_id=session_hex,
            work_id="work-1116",
            worktree_id=worktree_id,
            source_id="acp-runner",
            observed_at=t1,
        )
        measurements = projector.to_board_measurements(observed_at=t1)
        observation = {
            "schema": "code_mower.boardObservation.v1",
            "kind": "work",
            "created_at": "2026-12-08T10:00:12Z",
            "scope": {
                "session_id": session_hex,
                "repository": REPO,
                "worktree_id": worktree_id,
            },
            "display": {"authorized": True, "session_label": "acp-check"},
            "sources": [
                {
                    "id": "acp-runner",
                    "kind": "local_runner",
                    "freshness": "fresh",
                    "coverage": "complete",
                    "event_at": "2026-12-08T10:00:12Z",
                    "observed_at": "2026-12-08T10:00:12Z",
                    "checked_at": "2026-12-08T10:00:12Z",
                    "heartbeat_at": "2026-12-08T10:00:12Z",
                }
            ],
            "work": {
                "id": "work-1116",
                "reference": "issue-1116",
                "stage": "in_review",
                "reasons": [],
                "primary": {"actor": "none", "action": "none"},
                "pull_request": {"number": 42, "head_sha": BASE_SHA},
                "runs": [run],
                "evidence": {
                    "lease": {"state": "unknown", "source_id": None},
                    "assignment": {"state": "unknown", "source_id": None},
                    "review_request": {"state": "unknown", "source_id": None},
                    "review": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                    "ci": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                    "gate_publisher": {"state": "unknown", "source_id": None},
                    "gate": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                    "merge": {"state": "unknown", "source_id": None},
                },
                "measurements": measurements,
            },
            "unlinked": [],
        }
        _assert_board_observation_shape(observation)
        self.assertAlmostEqual(measurements["cost_usd"]["value"], 0.18, places=6)
        self.assertEqual(measurements["cost_usd"]["coverage"], "partial")

        # Validate existing code_mower.benchmarkEvent.v1 cloud event shape (zero new schemas).
        cloud_event = projector.to_cloud_event(
            validated_result=validated,
            team_id="team-acme",
            install_id="inst-1",
            observed_at=t1,
        )
        validate_cloud_event(cloud_event)
        self.assertEqual(cloud_event["event_type"], "reviewer_run")
        self.assertEqual(cloud_event["status"], "pass")
        self.assertEqual(cloud_event["dimensions"]["transport"], "acp")
        self.assertEqual(cloud_event["dimensions"]["billing_usage_status"], "unknown")
        self.assertAlmostEqual(cloud_event["metrics"]["cost_usd"], 0.18, places=6)

        # Non-USD cost must NOT be projected as cost_usd!
        eur_projector = AcpTelemetryProjector(
            job_id="job-eur-1",
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        eur_projector.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="s-eur",
                kind="usage_update",
                payload={"sessionUpdate": "usage_update", "cost": {"amount": 0.40, "currency": "EUR"}},
            ),
            timestamp=t1,
        )
        self.assertEqual(
            eur_projector.to_board_measurements(observed_at=t1)["cost_usd"]["coverage"],
            "unavailable",
        )
        eur_cloud = eur_projector.to_cloud_event(observed_at=t1)
        self.assertNotIn("cost_usd", eur_cloud["metrics"])
        self.assertEqual(eur_cloud["dimensions"]["cost_currency"], "EUR")

    def test_unvalidated_end_turn_never_projects_as_complete_or_pass(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev = projector.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=5))
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev["acp_telemetry"]["phase"], "provider_progress")
        self.assertFalse(ev["acp_telemetry"]["activity"]["validated"])
        self.assertIsNone(ev["acp_telemetry"]["activity"]["gate_signal"])
        cloud = projector.to_cloud_event(observed_at=t0 + timedelta(seconds=5))
        self.assertEqual(cloud["status"], "unknown")

    def test_board_observation_run_validates_across_all_actionable_phases(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=4)
        session_hex = "c" * 32
        worktree_id = "sha256:" + ("d" * 64)

        def _validate_projector(projector: AcpTelemetryProjector, *, reasons: list[str]) -> None:
            run = projector.to_board_run_observation(
                run_id="acp-run-phase",
                session_id=session_hex,
                work_id="work-phase",
                worktree_id=worktree_id,
                source_id="acp-runner",
                observed_at=t1,
            )
            obs = {
                "schema": "code_mower.boardObservation.v1",
                "kind": "work",
                "created_at": "2026-12-08T10:00:04Z",
                "scope": {
                    "session_id": session_hex,
                    "repository": REPO,
                    "worktree_id": worktree_id,
                },
                "display": {"authorized": True, "session_label": "acp"},
                "sources": [
                    {
                        "id": "acp-runner",
                        "kind": "local_runner",
                        "freshness": "fresh",
                        "coverage": "complete",
                        "event_at": "2026-12-08T10:00:04Z",
                        "observed_at": "2026-12-08T10:00:04Z",
                        "checked_at": "2026-12-08T10:00:04Z",
                        "heartbeat_at": "2026-12-08T10:00:04Z",
                    }
                ],
                "work": {
                    "id": "work-phase",
                    "reference": "issue-1116",
                    "stage": "in_review",
                    "reasons": reasons,
                    "primary": (
                        _PRIMARY_ROUTES[reasons[0]] if reasons else {"actor": "none", "action": "none"}
                    ),
                    "pull_request": {"number": 42, "head_sha": BASE_SHA},
                    "runs": [run],
                    "evidence": {
                        "lease": {"state": "unknown", "source_id": None},
                        "assignment": {"state": "unknown", "source_id": None},
                        "review_request": {"state": "unknown", "source_id": None},
                        "review": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                        "ci": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                        "gate_publisher": {"state": "unknown", "source_id": None},
                        "gate": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                        "merge": {"state": "unknown", "source_id": None},
                    },
                    "measurements": projector.to_board_measurements(observed_at=t1),
                },
                "unlinked": [],
            }
            _assert_board_observation_shape(obs)

        # provider_progress
        p_prog = AcpTelemetryProjector(
            job_id=JOB_ID, repository=REPO, role="reviewer", provenance=self._provenance(), started_at=t0
        )
        p_prog.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="s",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "t1", "kind": "read", "status": "in_progress"},
            ),
            timestamp=t1,
        )
        _validate_projector(p_prog, reasons=[])

        # waiting_for_approval
        p_wait = AcpTelemetryProjector(
            job_id=JOB_ID, repository=REPO, role="builder", provenance=self._provenance("builder"), started_at=t0
        )
        p_wait.project_permission_wait(tool_category="execute", tool_call_id="p1", timestamp=t1)
        _validate_projector(p_wait, reasons=["approval_required"])

        # cancelled
        p_cancel = AcpTelemetryProjector(
            job_id=JOB_ID, repository=REPO, role="builder", provenance=self._provenance("builder"), started_at=t0
        )
        p_cancel.project_cancellation(quiesced=True, timestamp=t1)
        _validate_projector(p_cancel, reasons=["cancelled"])

        # failed
        p_fail = AcpTelemetryProjector(
            job_id=JOB_ID, repository=REPO, role="reviewer", provenance=self._provenance(), started_at=t0
        )
        p_fail.project_completion(error=AcpTransportError("disconnect"), timestamp=t1)
        _validate_projector(p_fail, reasons=["provider_failed"])

    def test_project_prompt_result_preserves_truncation_flags_and_top_level_exports(self) -> None:
        import code_mower.acp as acp_pkg

        self.assertIs(acp_pkg.validate_acp_review_verdict, validate_acp_review_verdict)
        self.assertIs(acp_pkg.validate_acp_builder_result, validate_acp_builder_result)
        self.assertIs(acp_pkg.AcpTelemetryProjector, AcpTelemetryProjector)
        self.assertIs(acp_pkg.AcpCostTracker, AcpCostTracker)

        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        prompt = _prompt_result(
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="tool_call",
                    payload={"sessionUpdate": "tool_call", "toolCallId": "t1", "kind": "read", "status": "completed"},
                ),
            ),
            dropped_updates=2,
            updates_truncated=True,
            dropped_retained_updates=5,
            permission_events_truncated=True,
            dropped_permission_events=3,
        )
        projector = AcpTelemetryProjector.from_prompt_result(prompt, repository=REPO, started_at=t0)
        emitted = projector.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=2))
        self.assertGreaterEqual(len(emitted), 2)
        counts = emitted[-1]["acp_telemetry"]["counts"]
        self.assertTrue(counts["updates_truncated"])
        self.assertEqual(counts["dropped_updates_reported"], 7)
        self.assertTrue(counts["permission_events_truncated"])
        self.assertEqual(counts["dropped_permission_events_reported"], 3)
        cloud_trunc = projector.to_cloud_event(observed_at=t0 + timedelta(seconds=2))
        validate_cloud_event(cloud_trunc)
        self.assertTrue(cloud_trunc["dimensions"]["updates_truncated"])
        self.assertTrue(cloud_trunc["dimensions"]["permission_events_truncated"])
        self.assertEqual(cloud_trunc["metrics"]["dropped_updates_reported"], 7)
        self.assertEqual(cloud_trunc["metrics"]["dropped_permission_events_reported"], 3)

    def test_validated_completion_after_transport_end_turn_and_persisted_cloud_outcome(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )

        # 1. Unvalidated transport end_turn leaves run in provider_progress.
        ev_transport = projector.project_completion(
            stop_reason="end_turn",
            timestamp=t0 + timedelta(seconds=2),
        )
        self.assertIsNotNone(ev_transport)
        assert ev_transport is not None
        self.assertEqual(ev_transport["acp_telemetry"]["phase"], "provider_progress")
        self.assertEqual(ev_transport["acp_telemetry"]["counts"]["completions"], 0)

        # Duplicate transport end_turn is deduplicated.
        self.assertIsNone(
            projector.project_completion(
                stop_reason="end_turn",
                timestamp=t0 + timedelta(seconds=3),
            )
        )

        # 2. Subsequent validated outcome is accepted (NOT discarded by transport guard!).
        validated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(_valid_review_payload())),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        ev_final = projector.project_completion(
            validated_result=validated,
            timestamp=t0 + timedelta(seconds=5),
        )
        self.assertIsNotNone(ev_final)
        assert ev_final is not None
        self.assertEqual(ev_final["acp_telemetry"]["phase"], "implementation_complete")
        self.assertTrue(ev_final["acp_telemetry"]["activity"]["validated"])
        self.assertEqual(ev_final["acp_telemetry"]["activity"]["outcome"], "PASS")
        self.assertEqual(ev_final["acp_telemetry"]["activity"]["gate_signal"], "PASS")
        self.assertEqual(ev_final["acp_telemetry"]["counts"]["completions"], 1)

        # Replaying either validated or transport completion afterward is deduplicated.
        self.assertIsNone(projector.project_completion(validated_result=validated))
        self.assertIsNone(projector.project_completion(stop_reason="end_turn"))

        # 3. Cloud projection without resupplying validated_result retains validated outcome!
        cloud_event = projector.to_cloud_event()
        validate_cloud_event(cloud_event)
        self.assertEqual(cloud_event["status"], "pass")
        self.assertTrue(cloud_event["dimensions"]["validated"])
        self.assertEqual(cloud_event["dimensions"]["head_sha"], BASE_SHA)

        # Also verify builder delivered outcome persists on subsequent to_cloud_event().
        builder_proj = AcpTelemetryProjector(
            job_id="job-builder-persist",
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        validated_builder = validate_acp_builder_result(
            job_id="job-builder-persist",
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                role="builder",
                job_id="job-builder-persist",
                output_text=json.dumps(_valid_builder_payload(job_id="job-builder-persist")),
            ),
            observed_head_sha=NEW_SHA,
        )
        builder_proj.project_completion(
            validated_result=validated_builder,
            timestamp=t0 + timedelta(seconds=7),
        )
        builder_cloud = builder_proj.to_cloud_event()
        validate_cloud_event(builder_cloud)
        self.assertEqual(builder_cloud["status"], "delivered")
        self.assertTrue(builder_cloud["dimensions"]["validated"])
        self.assertEqual(builder_cloud["dimensions"]["head_sha"], BASE_SHA)

    def test_project_prompt_result_uses_measured_elapsed_s_when_completed_at_omitted(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        payload = _valid_review_payload()
        prompt = _prompt_result(
            output_text=json.dumps(payload),
            elapsed_s=4.25,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": "t1",
                        "kind": "read",
                        "status": "completed",
                    },
                ),
            ),
        )
        validated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt,
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        projector = AcpTelemetryProjector.from_prompt_result(prompt, repository=REPO, started_at=t0)
        emitted = projector.project_prompt_result(prompt, validated_result=validated)
        self.assertEqual(emitted[-1]["acp_telemetry"]["latency_ms"], 4250.0)
        self.assertEqual(projector.to_board_measurements()["elapsed_seconds"]["value"], 4.25)
        cloud = projector.to_cloud_event()
        self.assertEqual(cloud["metrics"]["wall_seconds"], 4.25)
        self.assertEqual(cloud["status"], "pass")

    def test_late_tool_and_plan_updates_never_reopen_terminal_runs(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        session_hex = "e" * 32
        worktree_id = "sha256:" + ("f" * 64)

        validated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(_valid_review_payload())),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )

        cases = (
            ("completed", "implementation_complete", "complete", lambda p: p.project_completion(validated_result=validated, timestamp=t0 + timedelta(seconds=2))),
            ("failed", "failed", "failed", lambda p: p.project_completion(error=AcpTransportError("eof"), timestamp=t0 + timedelta(seconds=2))),
            ("cancelled", "cancelled", "terminated", lambda p: p.project_cancellation(quiesced=True, timestamp=t0 + timedelta(seconds=2))),
        )
        for name, expected_phase, expected_lifecycle_state, finish in cases:
            with self.subTest(terminal_state=name):
                projector = AcpTelemetryProjector(
                    job_id=JOB_ID,
                    repository=REPO,
                    role="reviewer",
                    provenance=self._provenance("reviewer"),
                    started_at=t0,
                )
                finish(projector)

                # Feed delayed tool_call, plan, and permission_wait notifications after terminal state.
                late_tool = projector.project_update(
                    AcpUpdateEvent(
                        sequence=10,
                        session_id="s",
                        kind="tool_call",
                        payload={
                            "sessionUpdate": "tool_call",
                            "toolCallId": "late-tc-1",
                            "kind": "read",
                            "status": "in_progress",
                        },
                    ),
                    timestamp=t0 + timedelta(seconds=3),
                )
                late_plan = projector.project_update(
                    AcpUpdateEvent(
                        sequence=11,
                        session_id="s",
                        kind="plan",
                        payload={"sessionUpdate": "plan", "entries": [{"status": "in_progress"}]},
                    ),
                    timestamp=t0 + timedelta(seconds=4),
                )
                late_perm = projector.project_permission_wait(
                    tool_category="execute",
                    tool_call_id="late-perm-1",
                    timestamp=t0 + timedelta(seconds=5),
                )
                for ev in (late_tool, late_plan, late_perm):
                    self.assertIsNotNone(ev)
                    assert ev is not None
                    self.assertEqual(ev["acp_telemetry"]["phase"], expected_phase)

                run = projector.to_board_run_observation(
                    run_id="acp-run-late",
                    session_id=session_hex,
                    work_id="work-late",
                    worktree_id=worktree_id,
                    source_id="acp-runner",
                    observed_at=t0 + timedelta(seconds=5),
                )
                self.assertEqual(run["phase"], expected_phase)
                self.assertEqual(run["lifecycle"]["state"], expected_lifecycle_state)
                self.assertIsNone(run["reported_stage"])

    def test_missing_cost_update_after_valid_cost_marks_current_cost_unknown(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )

        # 1. Valid settled cost snapshot.
        projector.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="s",
                kind="usage_update",
                payload={
                    "sessionUpdate": "usage_update",
                    "used": 10000,
                    "size": 128000,
                    "cost": {
                        "amount": 0.10,
                        "currency": "USD",
                        "scope": "session",
                        "provenance": "provider_settled",
                        "settlement": "settled",
                    },
                },
            ),
            timestamp=t0 + timedelta(seconds=1),
        )
        self.assertEqual(projector.cost_tracker.snapshot()["status"], "settled")
        self.assertEqual(projector.cost_tracker.snapshot()["availability"], "available")
        self.assertAlmostEqual(projector.cost_tracker.snapshot()["cumulative_amount"], 0.10, places=6)

        # 2. Subsequent usage_update omits `cost` -> current snapshot MUST become unknown!
        ev_missing = projector.project_update(
            AcpUpdateEvent(
                sequence=2,
                session_id="s",
                kind="usage_update",
                payload={"sessionUpdate": "usage_update", "used": 22000, "size": 128000},
            ),
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev_missing is not None
        snap = ev_missing["acp_telemetry"]["cost"]
        self.assertEqual(snap["availability"], "unknown")
        self.assertEqual(snap["status"], "unknown")
        self.assertIsNone(snap["cumulative_amount"])
        self.assertIsNone(snap["settlement"])
        self.assertTrue(snap["missing_cost"])
        self.assertIsNotNone(snap["last_observed"])
        self.assertAlmostEqual(snap["last_observed"]["cumulative_amount"], 0.10, places=6)
        self.assertEqual(
            projector.to_board_measurements(observed_at=t0 + timedelta(seconds=2))["cost_usd"]["coverage"],
            "unavailable",
        )
        self.assertNotIn("cost_usd", projector.to_cloud_event(observed_at=t0 + timedelta(seconds=2))["metrics"])

        # 3. Also test cost object omitting `amount`.
        tracker = AcpCostTracker()
        tracker.record_usage_update({"cost": {"amount": 0.10, "currency": "USD"}}, dedupe_key="m1")
        r_no_amt = tracker.record_usage_update({"cost": {"currency": "USD"}}, dedupe_key="m2")
        self.assertEqual(r_no_amt.status, "unknown")
        self.assertIsNone(r_no_amt.cumulative_amount)
        self.assertEqual(tracker.snapshot()["status"], "unknown")
        self.assertIsNone(tracker.snapshot()["cumulative_amount"])

        # 4. Subsequent monotonic valid cost restores availability; lower amount still triggers provider_reset.
        r_recover = tracker.record_usage_update({"cost": {"amount": 0.16, "currency": "USD"}}, dedupe_key="m3")
        self.assertTrue(r_recover.recorded)
        self.assertEqual(r_recover.delta, Decimal("0.06"))
        self.assertAlmostEqual(tracker.snapshot()["cumulative_amount"], 0.16, places=6)

        r_reset = tracker.record_usage_update({"cost": {"amount": 0.05, "currency": "USD"}}, dedupe_key="m4")
        self.assertFalse(r_reset.recorded)
        self.assertEqual(r_reset.anomaly, "provider_reset")
        self.assertEqual(tracker.snapshot()["status"], "unknown")

        # 5. Sequence-less / ID-less usage_update: valid($1) -> dup($1) -> missing -> valid($1) recovers cleanly!
        sl_proj = AcpTelemetryProjector(
            job_id="job-seqless-usage",
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        valid_cost_msg = {
            "sessionUpdate": "usage_update",
            "used": 5000,
            "size": 128000,
            "cost": {"amount": 1.0, "currency": "USD"},
        }
        missing_cost_msg = {"sessionUpdate": "usage_update", "used": 6000, "size": 128000}

        ev_u1 = sl_proj.project_update(valid_cost_msg, timestamp=t0 + timedelta(seconds=1))
        self.assertIsNotNone(ev_u1)
        self.assertAlmostEqual(sl_proj.cost_tracker.snapshot()["cumulative_amount"], 1.0, places=6)

        # Immediate consecutive duplicate is still deduplicated.
        self.assertIsNone(sl_proj.project_update(valid_cost_msg, timestamp=t0 + timedelta(seconds=2)))

        # Omitted-cost update marks current cost unknown.
        ev_u2 = sl_proj.project_update(missing_cost_msg, timestamp=t0 + timedelta(seconds=3))
        self.assertIsNotNone(ev_u2)
        self.assertEqual(sl_proj.cost_tracker.snapshot()["status"], "unknown")

        # Re-reporting valid($1) after omitted-cost update MUST NOT be dropped by historical payload hash!
        ev_u3 = sl_proj.project_update(valid_cost_msg, timestamp=t0 + timedelta(seconds=4))
        self.assertIsNotNone(ev_u3)
        recovered_snap = sl_proj.cost_tracker.snapshot()
        self.assertEqual(recovered_snap["status"], "observed")
        self.assertEqual(recovered_snap["availability"], "available")
        self.assertAlmostEqual(recovered_snap["cumulative_amount"], 1.0, places=6)
        self.assertAlmostEqual(recovered_snap["last_delta"], 0.0, places=6)

    def test_live_project_update_uses_clock_while_replay_stays_deterministic(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        clock_ticks = iter([t0 + timedelta(seconds=2), t0 + timedelta(seconds=5)])

        live_projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            clock=lambda: next(clock_ticks),
        )
        ev1 = live_projector.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="s",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "tc-1", "kind": "read", "status": "in_progress"},
            )
        )
        ev2 = live_projector.project_update(
            AcpUpdateEvent(
                sequence=2,
                session_id="s",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "status": "completed"},
            )
        )
        assert ev1 is not None and ev2 is not None
        self.assertEqual(ev1["acp_telemetry"]["latency_ms"], 2000.0)
        self.assertEqual(ev1["acp_telemetry"]["event_at"], "2026-12-08T10:00:02Z")
        self.assertEqual(ev2["acp_telemetry"]["latency_ms"], 5000.0)
        self.assertEqual(ev2["acp_telemetry"]["event_at"], "2026-12-08T10:00:05Z")

        # Historical replay must remain deterministic (ignoring live clock) and use elapsed_s.
        replay_prompt = _prompt_result(
            elapsed_s=3.5,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="s",
                    kind="tool_call",
                    payload={"sessionUpdate": "tool_call", "toolCallId": "tc-r1", "kind": "read", "status": "completed"},
                ),
            ),
        )
        replay_projector = AcpTelemetryProjector.from_prompt_result(
            replay_prompt,
            repository=REPO,
            started_at=t0,
            clock=lambda: t0 + timedelta(seconds=999),
        )
        replayed = replay_projector.project_prompt_result(replay_prompt)
        self.assertIsNone(replayed[0]["acp_telemetry"]["latency_ms"])
        self.assertFalse(replayed[0]["acp_telemetry"]["latency_available"])
        self.assertEqual(replayed[-1]["acp_telemetry"]["latency_ms"], 3500.0)
        self.assertTrue(replayed[-1]["acp_telemetry"]["latency_available"])

    def test_cancellation_stays_terminal_across_delayed_completion_and_freezes_latency(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )

        # Cancel at t0 + 2s.
        ev_cancel = projector.project_cancellation(quiesced=True, timestamp=t0 + timedelta(seconds=2))
        self.assertIsNotNone(ev_cancel)

        # Delayed end_turn and delayed validated completion must NOT reopen cancellation.
        self.assertIsNone(
            projector.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=10))
        )
        validated_pass = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(_valid_review_payload())),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        self.assertIsNone(
            projector.project_completion(
                validated_result=validated_pass,
                timestamp=t0 + timedelta(seconds=15),
            )
        )

        # Late tool update at t0 + 60s must NOT inflate completed-run duration.
        late_ev = projector.project_update(
            AcpUpdateEvent(
                sequence=99,
                session_id="s",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "late-1", "kind": "read", "status": "completed"},
            ),
            timestamp=t0 + timedelta(seconds=60),
        )
        assert late_ev is not None
        self.assertEqual(late_ev["acp_telemetry"]["phase"], "cancelled")
        self.assertEqual(late_ev["acp_telemetry"]["latency_ms"], 2000.0)
        self.assertEqual(projector.to_board_measurements()["elapsed_seconds"]["value"], 2.0)
        cloud = projector.to_cloud_event()
        self.assertEqual(cloud["status"], "cancelled")
        self.assertEqual(cloud["metrics"]["wall_seconds"], 2.0)

        # Passing validated_result directly to to_cloud_event() must NOT override terminal cancellation!
        cloud_with_override_attempt = projector.to_cloud_event(validated_result=validated_pass)
        self.assertEqual(cloud_with_override_attempt["status"], "cancelled")
        self.assertNotIn("validated", cloud_with_override_attempt["dimensions"])

    def test_completion_succeeds_after_validated_permission_pause(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )

        paused = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            error=AcpPermissionPausedError(
                "owner approval required",
                session_id="s",
                tool_call={"kind": "execute"},
            ),
        )
        ev_pause = projector.project_completion(
            validated_result=paused,
            timestamp=t0 + timedelta(seconds=3),
        )
        assert ev_pause is not None
        self.assertEqual(ev_pause["acp_telemetry"]["phase"], "waiting_for_approval")
        self.assertEqual(ev_pause["acp_telemetry"]["counts"]["completions"], 0)
        self.assertEqual(ev_pause["acp_telemetry"]["counts"]["permission_waits"], 1)

        # Repeated identical permission pause while waiting_for_approval is deduplicated.
        self.assertIsNone(
            projector.project_completion(
                validated_result=paused,
                timestamp=t0 + timedelta(seconds=4),
            )
        )
        self.assertEqual(projector.events[-1]["acp_telemetry"]["counts"]["permission_waits"], 1)

        # After owner approval, final validated PASS completion MUST be recorded!
        validated_pass = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(_valid_review_payload())),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        ev_final = projector.project_completion(
            validated_result=validated_pass,
            timestamp=t0 + timedelta(seconds=8),
        )
        assert ev_final is not None
        self.assertEqual(ev_final["acp_telemetry"]["phase"], "implementation_complete")
        self.assertEqual(ev_final["acp_telemetry"]["activity"]["outcome"], "PASS")
        self.assertEqual(ev_final["acp_telemetry"]["counts"]["completions"], 1)
        cloud = projector.to_cloud_event()
        self.assertEqual(cloud["status"], "pass")
        self.assertEqual(cloud["metrics"]["wall_seconds"], 8.0)

        # Permission pause followed by terminal timeout/error reports failed (not stale pause).
        fail_proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        self.assertIsNotNone(
            fail_proj.project_completion(
                validated_result=paused,
                timestamp=t0 + timedelta(seconds=2),
            )
        )
        self.assertEqual(fail_proj.to_cloud_event()["status"], "waiting_for_approval")
        self.assertIsNotNone(
            fail_proj.project_completion(
                error=AcpTimeoutError("timed out", stage="prompt", timeout_s=10.0),
                timestamp=t0 + timedelta(seconds=6),
            )
        )
        fail_cloud = fail_proj.to_cloud_event()
        self.assertEqual(fail_cloud["status"], "failed")
        self.assertEqual(fail_cloud["metrics"]["wall_seconds"], 6.0)

        # Unvalidated stop_reason="cancelled" is strictly sticky against later validated completion.
        cancel_stop_proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev_stop_cancel = cancel_stop_proj.project_completion(
            stop_reason="cancelled",
            timestamp=t0 + timedelta(seconds=4),
        )
        assert ev_stop_cancel is not None
        self.assertEqual(ev_stop_cancel["acp_telemetry"]["phase"], "cancelled")
        self.assertIsNone(
            cancel_stop_proj.project_completion(
                validated_result=validated_pass,
                timestamp=t0 + timedelta(seconds=9),
            )
        )
        cancel_cloud = cancel_stop_proj.to_cloud_event()
        self.assertEqual(cancel_cloud["status"], "cancelled")
        self.assertEqual(cancel_cloud["metrics"]["wall_seconds"], 4.0)

    def test_out_of_range_decimal_costs_fail_closed_without_invalid_operation(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        for bad_amount in (Decimal("1e23"), "1e100", 1_000_000_001):
            with self.subTest(bad_amount=bad_amount):
                projector = AcpTelemetryProjector(
                    job_id=JOB_ID,
                    repository=REPO,
                    role="reviewer",
                    provenance=self._provenance("reviewer"),
                    started_at=t0,
                )
                ev = projector.project_update(
                    AcpUpdateEvent(
                        sequence=1,
                        session_id="s",
                        kind="usage_update",
                        payload={
                            "sessionUpdate": "usage_update",
                            "cost": {"amount": bad_amount, "currency": "USD"},
                        },
                    ),
                    timestamp=t0 + timedelta(seconds=1),
                )
                assert ev is not None
                snap = ev["acp_telemetry"]["cost"]
                self.assertEqual(snap["status"], "unknown")
                self.assertEqual(snap["availability"], "unknown")
                self.assertIsNone(snap["cumulative_amount"])
                self.assertIn("cost_out_of_range", snap["anomalies"])
                self.assertEqual(
                    projector.to_board_measurements(observed_at=t0 + timedelta(seconds=1))["cost_usd"]["coverage"],
                    "unavailable",
                )
                cloud = projector.to_cloud_event(observed_at=t0 + timedelta(seconds=1))
                self.assertNotIn("cost_usd", cloud["metrics"])

    def test_binds_validated_results_to_projector_and_preserves_cancelled_cloud_status(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )

        # Wrong job_id, wrong repository, and wrong role must raise ValueError.
        wrong_job = validate_acp_review_verdict(
            job_id="other-job-99",
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                job_id="other-job-99",
                output_text=json.dumps(_valid_review_payload(job_id="other-job-99")),
            ),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        wrong_repo = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository="other/repo",
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                output_text=json.dumps(_valid_review_payload(repository="other/repo")),
            ),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        wrong_role = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                role="builder",
                output_text=json.dumps(_valid_builder_payload()),
            ),
            observed_head_sha=NEW_SHA,
        )
        for bad_result in (wrong_job, wrong_repo, wrong_role):
            with self.subTest(bad_result=bad_result.job_id + ":" + bad_result.repository + ":" + bad_result.provenance.role):
                with self.assertRaises(ValueError):
                    projector.project_completion(validated_result=bad_result, timestamp=t0 + timedelta(seconds=2))
                with self.assertRaises(ValueError):
                    projector.to_cloud_event(validated_result=bad_result, observed_at=t0 + timedelta(seconds=2))

        # Validated cancellation exports status="cancelled" (not "incomplete") in cloud telemetry.
        validated_cancelled = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            error=AcpCancelledError(
                "cancelled",
                session_id="s",
                quiesced=True,
                forced_kill=False,
                uncertain_mutation=False,
                reconciliation_required=False,
            ),
        )
        self.assertEqual(validated_cancelled.outcome, "incomplete")
        self.assertEqual(validated_cancelled.reason, "cancelled")
        ev_c = projector.project_completion(
            validated_result=validated_cancelled,
            timestamp=t0 + timedelta(seconds=3),
        )
        assert ev_c is not None
        self.assertEqual(ev_c["acp_telemetry"]["phase"], "cancelled")
        cloud_c = projector.to_cloud_event()
        self.assertEqual(cloud_c["status"], "cancelled")

    def test_sequence_less_tool_transitions_preserve_revisited_states(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        pending_msg = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-retry",
            "kind": "execute",
            "status": "pending",
        }
        running_msg = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-retry",
            "kind": "execute",
            "status": "in_progress",
        }
        done_msg = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-retry",
            "kind": "execute",
            "status": "completed",
        }

        e1 = projector.project_update(pending_msg, timestamp=t0 + timedelta(seconds=1))
        e2 = projector.project_update(running_msg, timestamp=t0 + timedelta(seconds=2))
        # Consecutive duplicate in_progress is deduplicated.
        e2_dup = projector.project_update(running_msg, timestamp=t0 + timedelta(seconds=3))
        # Legitimate revisit pending -> in_progress -> completed is preserved!
        e3 = projector.project_update(pending_msg, timestamp=t0 + timedelta(seconds=4))
        e4 = projector.project_update(running_msg, timestamp=t0 + timedelta(seconds=5))
        e5 = projector.project_update(done_msg, timestamp=t0 + timedelta(seconds=6))
        e5_dup = projector.project_update(done_msg, timestamp=t0 + timedelta(seconds=7))

        self.assertIsNotNone(e1)
        self.assertIsNotNone(e2)
        self.assertIsNone(e2_dup)
        self.assertIsNotNone(e3)
        self.assertIsNotNone(e4)
        self.assertIsNotNone(e5)
        self.assertIsNone(e5_dup)
        assert e5 is not None
        self.assertEqual(e5["acp_telemetry"]["counts"]["tool_calls_started"], 1)
        self.assertEqual(e5["acp_telemetry"]["counts"]["tool_calls_completed"], 1)

        # Tool category reclassification ("other" -> "execute") reconciles category counts.
        reclass_proj = AcpTelemetryProjector(
            job_id="job-reclass",
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev_init = reclass_proj.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="s",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "notificationId": "n1", "toolCallId": "tc-x", "status": "pending"},
            ),
            timestamp=t0 + timedelta(seconds=1),
        )
        assert ev_init is not None
        self.assertEqual(ev_init["acp_telemetry"]["counts"]["tool_category_counts"], {"other": 1})

        # Duplicate notification_id with a NEW sequence=2 still records sequence=2 as seen!
        self.assertIsNone(
            reclass_proj.project_update(
                AcpUpdateEvent(
                    sequence=2,
                    session_id="s",
                    kind="tool_call_update",
                    payload={"sessionUpdate": "tool_call_update", "notificationId": "n1", "toolCallId": "tc-x", "kind": "execute", "status": "in_progress"},
                ),
                timestamp=t0 + timedelta(seconds=2),
            )
        )
        # A later event reusing sequence=2 (even with a brand new notification_id) is deduplicated!
        self.assertIsNone(
            reclass_proj.project_update(
                AcpUpdateEvent(
                    sequence=2,
                    session_id="s",
                    kind="tool_call_update",
                    payload={"sessionUpdate": "tool_call_update", "notificationId": "n2-replay-seq", "toolCallId": "tc-x", "kind": "execute", "status": "in_progress"},
                ),
                timestamp=t0 + timedelta(seconds=3),
            )
        )

        ev_reclass = reclass_proj.project_update(
            AcpUpdateEvent(
                sequence=3,
                session_id="s",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "notificationId": "n3", "toolCallId": "tc-x", "kind": "execute", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=4),
        )
        assert ev_reclass is not None
        self.assertEqual(ev_reclass["acp_telemetry"]["counts"]["tool_calls_started"], 1)
        self.assertEqual(ev_reclass["acp_telemetry"]["counts"]["tool_category_counts"], {"execute": 1})

    def test_from_prompt_result_infers_started_at_from_elapsed_so_replay_never_completes_in_future(
        self,
    ) -> None:
        t_now = datetime(2026, 12, 8, 10, 5, 0, tzinfo=timezone.utc)
        prompt = _prompt_result(
            elapsed_s=4.25,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="tool_call",
                    payload={"sessionUpdate": "tool_call", "toolCallId": "t1", "kind": "read", "status": "completed"},
                ),
            ),
        )
        projector = AcpTelemetryProjector.from_prompt_result(
            prompt,
            repository=REPO,
            clock=lambda: t_now,
        )
        self.assertEqual(projector.started_at, t_now - timedelta(seconds=4.25))

        emitted = projector.project_prompt_result(prompt)
        self.assertEqual(len(emitted), 2)
        # Timestamp-less historical update does NOT fabricate latency_ms=0; completion carries measured elapsed_s.
        self.assertIsNone(emitted[0]["acp_telemetry"]["latency_ms"])
        self.assertFalse(emitted[0]["acp_telemetry"]["latency_available"])
        final_ev = emitted[-1]
        self.assertEqual(final_ev["created_at"], "2026-12-08T10:05:00Z")
        self.assertEqual(final_ev["acp_telemetry"]["event_at"], "2026-12-08T10:05:00Z")
        self.assertEqual(final_ev["acp_telemetry"]["latency_ms"], 4250.0)
        self.assertTrue(final_ev["acp_telemetry"]["latency_available"])
        self.assertEqual(projector.to_board_measurements()["elapsed_seconds"]["value"], 4.25)
        self.assertEqual(projector.to_cloud_event()["metrics"]["wall_seconds"], 4.25)

        # Explicit completed_at anchors historical replay without advancing into the future.
        t_past = datetime(2026, 12, 8, 9, 30, 0, tzinfo=timezone.utc)
        past_projector = AcpTelemetryProjector.from_prompt_result(
            prompt,
            repository=REPO,
            completed_at=t_past,
            clock=lambda: t_now,
        )
        self.assertEqual(past_projector.started_at, t_past - timedelta(seconds=4.25))
        past_emitted = past_projector.project_prompt_result(prompt)
        self.assertEqual(past_emitted[-1]["created_at"], "2026-12-08T09:30:00Z")
        self.assertEqual(past_projector.to_board_measurements()["elapsed_seconds"]["value"], 4.25)
        self.assertEqual(past_projector.to_cloud_event()["metrics"]["wall_seconds"], 4.25)

        # When BOTH started_at and completed_at are provided to from_prompt_result(),
        # completed_at is preserved as the default completion timestamp for project_prompt_result().
        t_start_explicit = datetime(2026, 12, 8, 9, 0, 0, tzinfo=timezone.utc)
        t_end_explicit = t_start_explicit + timedelta(seconds=10)
        both_projector = AcpTelemetryProjector.from_prompt_result(
            prompt,
            repository=REPO,
            started_at=t_start_explicit,
            completed_at=t_end_explicit,
            clock=lambda: t_now,
        )
        both_emitted = both_projector.project_prompt_result(prompt)
        self.assertEqual(both_emitted[-1]["created_at"], "2026-12-08T09:00:10Z")
        self.assertEqual(both_projector.to_board_measurements()["elapsed_seconds"]["value"], 10.0)

    def test_transport_end_turn_freezes_measured_duration_across_delayed_validation(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev_transport = projector.project_completion(
            stop_reason="end_turn",
            timestamp=t0 + timedelta(seconds=2),
        )
        self.assertIsNotNone(ev_transport)
        assert ev_transport is not None
        self.assertEqual(ev_transport["acp_telemetry"]["latency_ms"], 2000.0)

        # Even while awaiting validation at t0+10s, measured ACP duration stays frozen at 2.0s.
        self.assertEqual(
            projector.to_board_measurements(observed_at=t0 + timedelta(seconds=10))["elapsed_seconds"]["value"],
            2.0,
        )
        self.assertEqual(
            projector.to_cloud_event(observed_at=t0 + timedelta(seconds=10))["metrics"]["wall_seconds"],
            2.0,
        )

        # Subsequent validated completion arriving much later still records PASS,
        # while preserving the frozen 2.0s ACP execution duration (not 15.0s).
        validated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(output_text=json.dumps(_valid_review_payload())),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        ev_final = projector.project_completion(
            validated_result=validated,
            timestamp=t0 + timedelta(seconds=15),
        )
        self.assertIsNotNone(ev_final)
        assert ev_final is not None
        self.assertEqual(ev_final["acp_telemetry"]["activity"]["outcome"], "PASS")
        self.assertEqual(ev_final["acp_telemetry"]["event_at"], "2026-12-08T10:00:15Z")
        self.assertEqual(ev_final["acp_telemetry"]["latency_ms"], 2000.0)
        self.assertEqual(projector.to_board_measurements()["elapsed_seconds"]["value"], 2.0)
        cloud_ev = projector.to_cloud_event()
        validate_cloud_event(cloud_ev)
        self.assertEqual(cloud_ev["status"], "pass")
        self.assertEqual(cloud_ev["metrics"]["wall_seconds"], 2.0)

    def test_cost_tracker_rejects_unassigned_and_synthetic_three_letter_currencies(self) -> None:
        for fake_code in ("ABC", "ZZZ", "XXX", "XTS", "BTC"):
            tracker = AcpCostTracker()
            res = tracker.record_usage_update(
                {"cost": {"amount": 0.15, "currency": fake_code}},
                dedupe_key=f"fake-{fake_code}",
            )
            self.assertFalse(res.recorded)
            self.assertEqual(res.status, "unknown")
            self.assertEqual(res.anomaly, "invalid_currency")
            snap = tracker.snapshot()
            self.assertEqual(snap["status"], "unknown")
            self.assertIsNone(snap["currency"])
            self.assertIsNone(snap["cumulative_amount"])

        # Real active ISO-4217 currency codes are accepted cleanly.
        for valid_code in ("USD", "EUR", "GBP", "JPY", "INR", "XCG"):
            tracker = AcpCostTracker()
            res = tracker.record_usage_update(
                {"cost": {"amount": 1.25, "currency": valid_code}},
                dedupe_key=f"ok-{valid_code}",
            )
            self.assertTrue(res.recorded)
            self.assertEqual(res.status, "observed")
            self.assertEqual(res.currency, valid_code)

    def test_to_cloud_event_preserves_waiting_for_approval_status_for_permission_paused_result(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        paused_review = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            error=AcpPermissionPausedError(
                "owner approval required",
                session_id="sess-perm",
                tool_call={"toolCallId": "tc-perm", "kind": "execute"},
            ),
            agent_product="devin",
        )
        self.assertEqual(paused_review.reason, "permission_paused")

        # Direct to_cloud_event(validated_result=paused) preserves waiting_for_approval.
        proj_direct = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        cloud_direct = proj_direct.to_cloud_event(
            validated_result=paused_review,
            observed_at=t0 + timedelta(seconds=3),
        )
        validate_cloud_event(cloud_direct)
        self.assertEqual(cloud_direct["status"], "waiting_for_approval")
        self.assertFalse(cloud_direct["dimensions"]["validated"])

        # After project_completion(validated_result=paused), both to_cloud_event() and
        # to_cloud_event(validated_result=paused) export status="waiting_for_approval".
        proj_recorded = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev = proj_recorded.project_completion(
            validated_result=paused_review,
            timestamp=t0 + timedelta(seconds=4),
        )
        self.assertIsNotNone(ev)
        cloud_no_arg = proj_recorded.to_cloud_event()
        cloud_with_arg = proj_recorded.to_cloud_event(validated_result=paused_review)
        validate_cloud_event(cloud_no_arg)
        validate_cloud_event(cloud_with_arg)
        self.assertEqual(cloud_no_arg["status"], "waiting_for_approval")
        self.assertEqual(cloud_with_arg["status"], "waiting_for_approval")

    def test_message_and_thought_chunks_advance_non_terminal_heartbeat_without_retaining_text(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        secret_msg = "CANARY_STREAMING_MESSAGE_TEXT_DO_NOT_RETAIN"
        secret_thought = "CANARY_STREAMING_THOUGHT_TEXT_DO_NOT_RETAIN"

        self.assertIsNone(
            projector.project_update(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="agent_message_chunk",
                    payload={"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": secret_msg}},
                ),
                timestamp=t0 + timedelta(seconds=12),
            )
        )
        self.assertEqual(projector.last_event_at, t0 + timedelta(seconds=12))

        self.assertIsNone(
            projector.project_update(
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="agent_thought_chunk",
                    payload={"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": secret_thought}},
                ),
                timestamp=t0 + timedelta(seconds=35),
            )
        )
        self.assertEqual(projector.last_event_at, t0 + timedelta(seconds=35))

        run_obs = projector.to_board_run_observation(
            run_id="acp-stream-hb",
            session_id="e" * 32,
            work_id="work-hb",
            worktree_id="sha256:" + ("f" * 64),
            observed_at=t0 + timedelta(seconds=40),
        )
        self.assertEqual(run_obs["heartbeat_at"], "2026-12-08T10:00:35Z")
        self.assertEqual(run_obs["event_at"], "2026-12-08T10:00:35Z")
        self.assertNotIn(secret_msg, json.dumps(run_obs))
        self.assertNotIn(secret_thought, json.dumps(run_obs))

        # Duplicate chunk does not advance heartbeat; terminal completion freezes it.
        self.assertIsNone(
            projector.project_update(
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="agent_thought_chunk",
                    payload={"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": secret_thought}},
                ),
                timestamp=t0 + timedelta(seconds=50),
            )
        )
        self.assertEqual(projector.last_event_at, t0 + timedelta(seconds=35))

        projector.project_completion(
            error=AcpTransportError("disconnect"),
            timestamp=t0 + timedelta(seconds=60),
        )
        self.assertIsNone(
            projector.project_update(
                AcpUpdateEvent(
                    sequence=3,
                    session_id="sess",
                    kind="agent_message_chunk",
                    payload={"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "late chunk"}},
                ),
                timestamp=t0 + timedelta(seconds=90),
            )
        )
        self.assertEqual(projector.last_event_at, t0 + timedelta(seconds=60))

    def test_sequence_less_identical_stream_chunks_are_not_deduplicated_but_replayed_ids_are(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        dot_chunk = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "."}}
        thought_dot = {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "."}}

        # Identical consecutive sequence-less chunks are legitimate stream tokens, not replays.
        projector.project_update(dot_chunk, timestamp=t0 + timedelta(seconds=1))
        projector.project_update(dot_chunk, timestamp=t0 + timedelta(seconds=2))
        projector.project_update(dot_chunk, timestamp=t0 + timedelta(seconds=3))
        projector.project_update(thought_dot, timestamp=t0 + timedelta(seconds=4))
        projector.project_update(thought_dot, timestamp=t0 + timedelta(seconds=5))

        self.assertEqual(projector.last_event_at, t0 + timedelta(seconds=5))
        ev = projector.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=6))
        assert ev is not None
        counts = ev["acp_telemetry"]["counts"]
        self.assertEqual(counts["message_chunks_discarded"], 3)
        self.assertEqual(counts["thought_chunks_discarded"], 2)
        self.assertEqual(counts["updates_deduplicated"], 0)

        # Explicit notificationId replays of stream chunks ARE deduplicated.
        proj_id = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        with_id = {
            "sessionUpdate": "agent_message_chunk",
            "notificationId": "chunk-1",
            "content": {"type": "text", "text": "."},
        }
        proj_id.project_update(with_id, timestamp=t0 + timedelta(seconds=1))
        proj_id.project_update(with_id, timestamp=t0 + timedelta(seconds=10))
        self.assertEqual(proj_id.last_event_at, t0 + timedelta(seconds=1))
        ev_id = proj_id.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=11))
        assert ev_id is not None
        self.assertEqual(ev_id["acp_telemetry"]["counts"]["message_chunks_discarded"], 1)
        self.assertEqual(ev_id["acp_telemetry"]["counts"]["updates_deduplicated"], 1)

    def test_mismatched_validated_result_provenance_is_rejected(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )

        # Different provider
        diff_provider = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                agent_id="claude",
                model_id="claude-sonnet-4",
                output_text=json.dumps(_valid_review_payload()),
            ),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        # Same provider, different model retry
        diff_model = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(
                agent_id="devin",
                model_id="devin-review-v3-retry",
                output_text=json.dumps(_valid_review_payload()),
            ),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        # Same provider & model, different agent_version
        ver_prompt = _prompt_result(output_text=json.dumps(_valid_review_payload()))
        ver_prompt = AcpPromptResult(
            **{
                **ver_prompt.__dict__,
                "provenance": {**ver_prompt.provenance, "agent_version": "9.9.9"},
            }
        )
        diff_version = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=ver_prompt,
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )

        for bad in (diff_provider, diff_model, diff_version):
            with self.assertRaises(ValueError):
                projector.project_completion(validated_result=bad, timestamp=t0 + timedelta(seconds=2))
            with self.assertRaises(ValueError):
                projector.to_cloud_event(validated_result=bad, observed_at=t0 + timedelta(seconds=2))

    def test_sequence_less_replayed_cost_snapshot_is_deduplicated_without_invalidating_total(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        ev1 = projector.project_update(
            {"sessionUpdate": "usage_update", "used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD"}},
            timestamp=t0 + timedelta(seconds=1),
        )
        ev2 = projector.project_update(
            {"sessionUpdate": "usage_update", "used": 25000, "size": 200000, "cost": {"amount": 0.20, "currency": "USD"}},
            timestamp=t0 + timedelta(seconds=2),
        )
        self.assertIsNotNone(ev1)
        self.assertIsNotNone(ev2)

        # Stale sequence-less replay of earlier $0.10 snapshot is ignored as a replay,
        # preserving $0.20 cumulative total and context window without flagging a provider reset!
        ev_replay = projector.project_update(
            {"sessionUpdate": "usage_update", "used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD"}},
            timestamp=t0 + timedelta(seconds=3),
        )
        self.assertIsNone(ev_replay)
        snap = projector.cost_tracker.snapshot()
        self.assertEqual(snap["status"], "observed")
        self.assertAlmostEqual(snap["cumulative_amount"], 0.20, places=6)
        self.assertFalse(snap["provider_reset_detected"])
        self.assertEqual(projector.cost_tracker.context_window_snapshot()["used"], 25000)

        ev_end = projector.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=4))
        assert ev_end is not None
        self.assertEqual(ev_end["acp_telemetry"]["counts"]["updates_deduplicated"], 1)

        # valid($0.10) -> missing -> valid($0.10) still restores cleanly when current is unknown.
        restore_tracker = AcpCostTracker(default_scope="run")
        restore_tracker.record_usage_update({"cost": {"amount": 0.10, "currency": "USD"}})
        restore_tracker.record_usage_update({"used": 12000, "size": 200000})
        self.assertEqual(restore_tracker.snapshot()["status"], "unknown")
        res_restore = restore_tracker.record_usage_update({"cost": {"amount": 0.10, "currency": "USD"}})
        self.assertTrue(res_restore.recorded)
        self.assertFalse(res_restore.deduplicated)
        self.assertAlmostEqual(restore_tracker.snapshot()["cumulative_amount"], 0.10, places=6)

        # Genuine unseen lower drop (e.g., $0.00 or $0.04) still flags provider_reset!
        reset_tracker = AcpCostTracker(default_scope="run")
        reset_tracker.record_usage_update({"cost": {"amount": 0.10, "currency": "USD"}})
        reset_tracker.record_usage_update({"cost": {"amount": 0.20, "currency": "USD"}})
        res_reset = reset_tracker.record_usage_update({"cost": {"amount": 0.04, "currency": "USD"}})
        self.assertFalse(res_reset.recorded)
        self.assertFalse(res_reset.deduplicated)
        self.assertEqual(res_reset.anomaly, "provider_reset")
        self.assertTrue(reset_tracker.snapshot()["provider_reset_detected"])
        self.assertEqual(reset_tracker.snapshot()["status"], "unknown")

        # Decreasing cost matching a previous amount ($0.10) with DIFFERENT context-window
        # or metadata fields is NOT a replay: update context window AND flag provider_reset!
        diff_payload_tracker = AcpCostTracker(default_scope="run")
        diff_payload_tracker.record_usage_update(
            {"used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD"}}
        )
        diff_payload_tracker.record_usage_update(
            {"used": 25000, "size": 200000, "cost": {"amount": 0.20, "currency": "USD"}}
        )
        res_diff_reset = diff_payload_tracker.record_usage_update(
            {"used": 32000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD"}}
        )
        self.assertFalse(res_diff_reset.recorded)
        self.assertFalse(res_diff_reset.deduplicated)
        self.assertEqual(res_diff_reset.anomaly, "provider_reset")
        self.assertTrue(diff_payload_tracker.snapshot()["provider_reset_detected"])
        self.assertEqual(diff_payload_tracker.snapshot()["status"], "unknown")
        self.assertEqual(diff_payload_tracker.context_window_snapshot()["used"], 32000)

        # observed($0.10) -> settled($0.10) -> replayed observed($0.10) preserves settled!
        settled_tracker = AcpCostTracker(default_scope="run")
        settled_tracker.record_usage_update(
            {"used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD", "settlement": "observed"}}
        )
        settled_tracker.record_usage_update(
            {"used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD", "settlement": "settled"}}
        )
        res_obs_replay = settled_tracker.record_usage_update(
            {"used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD", "settlement": "observed"}}
        )
        self.assertTrue(res_obs_replay.deduplicated)
        self.assertEqual(settled_tracker.snapshot()["status"], "settled")
        self.assertEqual(settled_tracker.snapshot()["settlement"], "settled")
        # Even a new equal-amount observed update with different context window keeps settled sticky.
        settled_tracker.record_usage_update(
            {"used": 12000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD", "settlement": "observed"}}
        )
        self.assertEqual(settled_tracker.snapshot()["status"], "settled")
        self.assertEqual(settled_tracker.snapshot()["settlement"], "settled")

        # Live raw unsequenced usage mappings (including an omitted-cost snapshot!) replayed
        # later through project_prompt_result() as sequenced AcpUpdateEvents are deduplicated
        # cleanly without incrementing counters, clobbering last_delta, or triggering a reset!
        mixed_proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        u_raw_1 = {"sessionUpdate": "usage_update", "used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD"}}
        u_raw_missing = {"sessionUpdate": "usage_update", "used": 18000, "size": 200000}
        u_raw_2 = {"sessionUpdate": "usage_update", "used": 25000, "size": 200000, "cost": {"amount": 0.20, "currency": "USD"}}
        self.assertIsNotNone(mixed_proj.project_update(u_raw_1, timestamp=t0 + timedelta(seconds=1)))
        self.assertIsNotNone(mixed_proj.project_update(u_raw_missing, timestamp=t0 + timedelta(seconds=2)))
        self.assertIsNotNone(mixed_proj.project_update(u_raw_2, timestamp=t0 + timedelta(seconds=3)))
        snap_before = mixed_proj.cost_tracker.snapshot()
        self.assertEqual(snap_before["updates_observed"], 2)
        self.assertEqual(snap_before["missing_cost_updates"], 1)
        self.assertAlmostEqual(snap_before["cumulative_amount"], 0.20, places=6)
        self.assertAlmostEqual(snap_before["last_delta"], 0.10, places=6)

        replay_mixed_prompt = _prompt_result(
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="usage_update", payload=dict(u_raw_1)),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="usage_update", payload=dict(u_raw_missing)),
                AcpUpdateEvent(sequence=3, session_id="sess", kind="usage_update", payload=dict(u_raw_2)),
            ),
        )
        mixed_proj.project_prompt_result(replay_mixed_prompt, completed_at=t0 + timedelta(seconds=4))
        mixed_snap = mixed_proj.cost_tracker.snapshot()
        self.assertEqual(mixed_snap["status"], "observed")
        self.assertEqual(mixed_snap["updates_observed"], 2)
        self.assertEqual(mixed_snap["missing_cost_updates"], 1)
        self.assertAlmostEqual(mixed_snap["cumulative_amount"], 0.20, places=6)
        self.assertAlmostEqual(mixed_snap["last_delta"], 0.10, places=6)
        self.assertFalse(mixed_snap["provider_reset_detected"])

        # A subsequent genuinely new sequenced cost observation still advances cleanly!
        ev_new = mixed_proj.project_update(
            AcpUpdateEvent(
                sequence=4,
                session_id="sess",
                kind="usage_update",
                payload={"sessionUpdate": "usage_update", "used": 30000, "size": 200000, "cost": {"amount": 0.28, "currency": "USD"}},
            ),
            timestamp=t0 + timedelta(seconds=5),
        )
        self.assertIsNotNone(ev_new)
        snap_after = mixed_proj.cost_tracker.snapshot()
        self.assertEqual(snap_after["updates_observed"], 3)
        self.assertAlmostEqual(snap_after["cumulative_amount"], 0.28, places=6)
        self.assertAlmostEqual(snap_after["last_delta"], 0.08, places=6)

    def test_unsequenced_live_stream_replayed_as_sequenced_prompt_result_is_fully_idempotent(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        raw_plan = {"sessionUpdate": "plan", "entries": [{"content": "Inspect diff", "status": "in_progress"}]}
        raw_tool_pending = {"sessionUpdate": "tool_call", "toolCallId": "tc-live", "kind": "read", "status": "pending"}
        raw_tool_running = {"sessionUpdate": "tool_call_update", "toolCallId": "tc-live", "kind": "read", "status": "in_progress"}
        raw_msg_1 = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "."}}
        raw_msg_2 = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "."}}
        raw_thought = {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}}
        raw_mode = {"sessionUpdate": "current_mode_update", "mode": "review"}
        raw_usage_1 = {"sessionUpdate": "usage_update", "used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD"}}
        raw_usage_missing = {"sessionUpdate": "usage_update", "used": 15000, "size": 200000}
        raw_usage_2 = {"sessionUpdate": "usage_update", "used": 20000, "size": 200000, "cost": {"amount": 0.20, "currency": "USD"}}

        live_stream = [
            raw_plan,
            raw_tool_pending,
            raw_tool_running,
            raw_msg_1,
            raw_msg_2,
            raw_thought,
            raw_mode,
            raw_usage_1,
            raw_usage_missing,
            raw_usage_2,
        ]
        for idx, item in enumerate(live_stream, start=1):
            projector.project_update(item, timestamp=t0 + timedelta(seconds=idx))

        events_before = len(projector.events)
        self.assertEqual(events_before, 6)  # plan + 2 tool + 3 usage

        # Replay ALL 10 updates as sequenced AcpUpdateEvent objects via project_prompt_result().
        prompt = _prompt_result(
            updates=tuple(
                AcpUpdateEvent(
                    sequence=idx,
                    session_id="sess",
                    kind=str(item["sessionUpdate"]),
                    payload=dict(item),
                )
                for idx, item in enumerate(live_stream, start=1)
            ),
        )
        replayed_emitted = projector.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=20))
        # ONLY the completion event is emitted — zero duplicate plan/tool/usage Board events!
        self.assertEqual(len(replayed_emitted), 1)
        self.assertEqual(replayed_emitted[0]["acp_telemetry"]["activity"]["event_kind"], "transport_completion")
        counts = replayed_emitted[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts["plan_updates"], 1)
        self.assertEqual(counts["tool_calls_started"], 1)
        self.assertEqual(counts["message_chunks_discarded"], 2)
        self.assertEqual(counts["thought_chunks_discarded"], 1)
        self.assertEqual(counts["updates_processed"], 10)
        self.assertEqual(counts["updates_deduplicated"], 10)
        # Cost tracker counters and last_delta also stayed exact.
        cost_snap = projector.cost_tracker.snapshot()
        self.assertEqual(cost_snap["updates_observed"], 2)
        self.assertEqual(cost_snap["missing_cost_updates"], 1)
        self.assertAlmostEqual(cost_snap["cumulative_amount"], 0.20, places=6)
        self.assertAlmostEqual(cost_snap["last_delta"], 0.10, places=6)

    def test_invalid_or_empty_explicit_timestamps_do_not_report_measured_latency(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        for bad_ts in ("", "   ", "not-a-timestamp"):
            projector = AcpTelemetryProjector(
                job_id=JOB_ID,
                repository=REPO,
                role="reviewer",
                provenance=self._provenance("reviewer"),
                started_at=t0,
            )
            ev = projector.project_update(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="tool_call",
                    payload={"sessionUpdate": "tool_call", "toolCallId": "tc-bad-ts", "kind": "read", "status": "in_progress"},
                ),
                timestamp=bad_ts,
            )
            assert ev is not None
            self.assertIsNone(ev["acp_telemetry"]["latency_ms"])
            self.assertFalse(ev["acp_telemetry"]["latency_available"])

            ev_comp = projector.project_completion(stop_reason="end_turn", timestamp=bad_ts)
            assert ev_comp is not None
            self.assertIsNone(ev_comp["acp_telemetry"]["latency_ms"])
            self.assertFalse(ev_comp["acp_telemetry"]["latency_available"])

            # Unavailable completion timing propagates to Board measurements and cloud telemetry
            # (never fabricating 0.0s or an inflated observed_at duration!).
            meas = projector.to_board_measurements(observed_at=t0 + timedelta(seconds=99))
            self.assertEqual(
                meas["elapsed_seconds"],
                {"value": None, "coverage": "unavailable", "observed": 0, "total": None},
            )
            cloud = projector.to_cloud_event(observed_at=t0 + timedelta(seconds=99))
            validate_cloud_event(cloud)
            self.assertNotIn("wall_seconds", cloud["metrics"])
            self.assertFalse(cloud["dimensions"]["timing_available"])

            # Also verify Board observation with unavailable elapsed_seconds validates cleanly.
            run_obs = projector.to_board_run_observation(
                run_id="acp-unmeasured-timing",
                session_id="a" * 32,
                work_id="work-unmeasured",
                worktree_id="sha256:" + ("b" * 64),
                observed_at=t0 + timedelta(seconds=99),
            )
            obs = {
                "schema": "code_mower.boardObservation.v1",
                "kind": "work",
                "created_at": "2026-12-08T10:01:39Z",
                "scope": {
                    "session_id": "a" * 32,
                    "repository": REPO,
                    "worktree_id": "sha256:" + ("b" * 64),
                },
                "display": {"authorized": True, "session_label": "acp"},
                "sources": [
                    {
                        "id": "acp-runner",
                        "kind": "local_runner",
                        "freshness": "fresh",
                        "coverage": "complete",
                        "event_at": "2026-12-08T10:00:00Z",
                        "observed_at": "2026-12-08T10:01:39Z",
                        "checked_at": "2026-12-08T10:01:39Z",
                        "heartbeat_at": "2026-12-08T10:00:00Z",
                    }
                ],
                "work": {
                    "id": "work-unmeasured",
                    "reference": "issue-1116",
                    "stage": "in_review",
                    "reasons": [],
                    "primary": {"actor": "none", "action": "none"},
                    "pull_request": {"number": 42, "head_sha": BASE_SHA},
                    "runs": [run_obs],
                    "evidence": {
                        "lease": {"state": "unknown", "source_id": None},
                        "assignment": {"state": "unknown", "source_id": None},
                        "review_request": {"state": "unknown", "source_id": None},
                        "review": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                        "ci": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                        "gate_publisher": {"state": "unknown", "source_id": None},
                        "gate": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                        "merge": {"state": "unknown", "source_id": None},
                    },
                    "measurements": meas,
                },
                "unlinked": [],
            }
            _assert_board_observation_shape(obs)

    def test_cost_deduplication_keeps_notification_ids_disjoint_from_sequences(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        ev1 = projector.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="sess",
                kind="usage_update",
                payload={"sessionUpdate": "usage_update", "cost": {"amount": 0.10, "currency": "USD"}},
            ),
            timestamp=t0 + timedelta(seconds=1),
        )
        # Literal notificationId="seq:1" on a new sequence=2 must NOT collide with sequence=1!
        ev2 = projector.project_update(
            AcpUpdateEvent(
                sequence=2,
                session_id="sess",
                kind="usage_update",
                payload={
                    "sessionUpdate": "usage_update",
                    "notificationId": "seq:1",
                    "cost": {"amount": 0.25, "currency": "USD"},
                },
            ),
            timestamp=t0 + timedelta(seconds=2),
        )
        self.assertIsNotNone(ev1)
        self.assertIsNotNone(ev2)
        self.assertAlmostEqual(projector.cost_tracker.snapshot()["cumulative_amount"], 0.25, places=6)

        # Replaying notificationId="seq:1" (even with sequence=3) IS deduplicated.
        ev3_dup = projector.project_update(
            AcpUpdateEvent(
                sequence=3,
                session_id="sess",
                kind="usage_update",
                payload={
                    "sessionUpdate": "usage_update",
                    "notificationId": "seq:1",
                    "cost": {"amount": 0.25, "currency": "USD"},
                },
            ),
            timestamp=t0 + timedelta(seconds=3),
        )
        self.assertIsNone(ev3_dup)
        self.assertAlmostEqual(projector.cost_tracker.snapshot()["cumulative_amount"], 0.25, places=6)

    def test_in_flight_tool_progress_updates_refresh_non_terminal_heartbeat_without_double_counting(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev1 = projector.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="sess",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "tc-long", "kind": "execute", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=2),
        )
        self.assertIsNotNone(ev1)
        self.assertEqual(projector.last_event_at, t0 + timedelta(seconds=2))

        # New in-flight progress notification with same status/category refreshes heartbeat without double-counting.
        ev2 = projector.project_update(
            AcpUpdateEvent(
                sequence=2,
                session_id="sess",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-long", "kind": "execute", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=30),
        )
        self.assertIsNone(ev2)
        self.assertEqual(projector.last_event_at, t0 + timedelta(seconds=30))
        run_obs = projector.to_board_run_observation(
            run_id="acp-tool-hb",
            session_id="a" * 32,
            work_id="work-tool-hb",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=35),
        )
        self.assertEqual(run_obs["heartbeat_at"], "2026-12-08T10:00:30Z")

        # Replayed sequence=2 does NOT advance heartbeat.
        self.assertIsNone(
            projector.project_update(
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-long", "kind": "execute", "status": "in_progress"},
                ),
                timestamp=t0 + timedelta(seconds=45),
            )
        )
        self.assertEqual(projector.last_event_at, t0 + timedelta(seconds=30))

        ev_done = projector.project_update(
            AcpUpdateEvent(
                sequence=3,
                session_id="sess",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-long", "kind": "execute", "status": "completed"},
            ),
            timestamp=t0 + timedelta(seconds=50),
        )
        assert ev_done is not None
        self.assertEqual(ev_done["acp_telemetry"]["counts"]["tool_calls_started"], 1)
        self.assertEqual(ev_done["acp_telemetry"]["counts"]["tool_calls_completed"], 1)

    def test_board_measurements_omits_session_scoped_cost_and_exports_run_or_turn_scoped_cost(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=5)

        # Session-scoped cost (even settled!) must NOT export as a run-level Board cost_usd measurement.
        session_proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="session",
            cost_settlement="settled",
        )
        ev_sess = session_proj.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="sess",
                kind="usage_update",
                payload={"sessionUpdate": "usage_update", "cost": {"amount": 0.42, "currency": "USD", "scope": "session", "settlement": "settled"}},
            ),
            timestamp=t1,
        )
        assert ev_sess is not None
        self.assertEqual(ev_sess["acp_telemetry"]["cost"]["scope"], "session")
        sess_meas = session_proj.to_board_measurements(observed_at=t1)
        self.assertEqual(
            sess_meas["cost_usd"],
            {"value": None, "coverage": "unavailable", "observed": 0, "total": None},
        )
        # Cloud telemetry omits session-scoped cost_usd from run totals while retaining cost_scope.
        sess_cloud = session_proj.to_cloud_event(observed_at=t1)
        validate_cloud_event(sess_cloud)
        self.assertNotIn("cost_usd", sess_cloud["metrics"])
        self.assertEqual(sess_cloud["dimensions"]["cost_scope"], "session")

        # Run- and turn-scoped settled USD costs DO export complete run-attributable cost_usd.
        for scope in ("run", "turn"):
            scoped_proj = AcpTelemetryProjector(
                job_id=f"job-scope-{scope}",
                repository=REPO,
                role="reviewer",
                provenance=self._provenance("reviewer"),
                started_at=t0,
                cost_scope=scope,
                cost_settlement="settled",
            )
            scoped_proj.project_update(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={"sessionUpdate": "usage_update", "cost": {"amount": 0.31, "currency": "USD", "scope": scope, "settlement": "settled"}},
                ),
                timestamp=t1,
            )
            meas = scoped_proj.to_board_measurements(observed_at=t1)
            self.assertEqual(
                meas["cost_usd"],
                {"value": 0.31, "coverage": "complete", "observed": 1, "total": 1},
            )
            scoped_cloud = scoped_proj.to_cloud_event(observed_at=t1)
            validate_cloud_event(scoped_cloud)
            self.assertAlmostEqual(scoped_cloud["metrics"]["cost_usd"], 0.31, places=6)
            self.assertEqual(scoped_cloud["dimensions"]["cost_scope"], scope)

    def test_context_window_updates_remain_accurate_after_cost_corruption_or_malformed_cost(
        self,
    ) -> None:
        tracker = AcpCostTracker(default_scope="run")
        tracker.record_usage_update(
            {"used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD"}},
            dedupe_key="cw1",
        )
        # Currency change corrupts cost total, yet context-window occupancy still updates.
        res_bad = tracker.record_usage_update(
            {"used": 22000, "size": 200000, "cost": {"amount": 0.15, "currency": "EUR"}},
            dedupe_key="cw2",
        )
        self.assertEqual(res_bad.anomaly, "currency_changed")
        self.assertEqual(tracker.snapshot()["status"], "unknown")
        self.assertEqual(tracker.context_window_snapshot()["used"], 22000)

        # Subsequent non-replayed updates while corrupted STILL update context-window occupancy.
        res_after = tracker.record_usage_update(
            {"used": 41000, "size": 200000, "cost": {"amount": 0.30, "currency": "USD"}},
            dedupe_key="cw3",
        )
        self.assertFalse(res_after.recorded)
        self.assertFalse(res_after.deduplicated)
        self.assertEqual(tracker.snapshot()["status"], "unknown")
        self.assertEqual(tracker.context_window_snapshot()["used"], 41000)
        self.assertEqual(tracker.context_window_snapshot()["size"], 200000)

        # Malformed cost payload also preserves context-window measurement independently.
        malformed_tracker = AcpCostTracker(default_scope="run")
        malformed_tracker.record_usage_update(
            {"used": 18000, "size": 128000, "cost": "not-a-mapping"},
            dedupe_key="cw-malformed",
        )
        self.assertEqual(malformed_tracker.snapshot()["status"], "unknown")
        self.assertEqual(malformed_tracker.context_window_snapshot()["used"], 18000)
        self.assertEqual(malformed_tracker.context_window_snapshot()["size"], 128000)

    def test_plan_and_metadata_updates_preserve_waiting_for_approval_state(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
            cost_scope="run",
        )
        ev_wait = projector.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-approve",
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev_wait is not None
        self.assertEqual(ev_wait["acp_telemetry"]["phase"], "waiting_for_approval")

        # Plan, usage, mode, and chunk notifications during waiting_for_approval preserve
        # approval-wait phase, lifecycle, and Board guidance while keeping counts/heartbeat fresh.
        ev_plan = projector.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="sess",
                kind="plan",
                payload={"sessionUpdate": "plan", "entries": [{"content": "Run tests", "status": "pending"}]},
            ),
            timestamp=t0 + timedelta(seconds=5),
        )
        assert ev_plan is not None
        self.assertEqual(ev_plan["acp_telemetry"]["phase"], "waiting_for_approval")
        self.assertEqual(ev_plan["acp_telemetry"]["reason"], "approval_required")
        self.assertEqual(ev_plan["summary"]["next_action"], "respond_to_approval")
        self.assertEqual(ev_plan["acp_telemetry"]["counts"]["plan_updates"], 1)

        projector.project_update(
            AcpUpdateEvent(
                sequence=2,
                session_id="sess",
                kind="usage_update",
                payload={"sessionUpdate": "usage_update", "used": 9000, "size": 200000, "cost": {"amount": 0.05, "currency": "USD"}},
            ),
            timestamp=t0 + timedelta(seconds=6),
        )
        projector.project_update(
            AcpUpdateEvent(
                sequence=3,
                session_id="sess",
                kind="current_mode_update",
                payload={"sessionUpdate": "current_mode_update", "mode": "code"},
            ),
            timestamp=t0 + timedelta(seconds=7),
        )

        run_obs = projector.to_board_run_observation(
            run_id="acp-wait-plan",
            session_id="a" * 32,
            work_id="work-wait-plan",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=8),
        )
        self.assertEqual(run_obs["phase"], "waiting_for_approval")
        self.assertEqual(run_obs["lifecycle"]["state"], "waiting_for_approval")
        self.assertEqual(run_obs["lifecycle"]["reason"], "approval_required")
        self.assertIsNone(run_obs["reported_stage"])
        self.assertEqual(projector.to_cloud_event(observed_at=t0 + timedelta(seconds=8))["status"], "waiting_for_approval")

    def test_unrelated_tool_updates_preserve_waiting_for_approval_until_paused_tool_resolves(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        projector.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-approve",
            timestamp=t0 + timedelta(seconds=2),
        )

        # Unrelated tool activity MUST NOT clear waiting_for_approval!
        ev_unrelated = projector.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="sess",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "tc-other", "kind": "read", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=3),
        )
        assert ev_unrelated is not None
        self.assertEqual(ev_unrelated["acp_telemetry"]["phase"], "waiting_for_approval")
        self.assertEqual(ev_unrelated["acp_telemetry"]["reason"], "approval_required")
        self.assertEqual(ev_unrelated["summary"]["next_action"], "respond_to_approval")

        # Pending update on the paused tool itself also preserves waiting_for_approval.
        ev_still_pending = projector.project_update(
            AcpUpdateEvent(
                sequence=2,
                session_id="sess",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "tc-approve", "kind": "execute", "status": "pending"},
            ),
            timestamp=t0 + timedelta(seconds=4),
        )
        assert ev_still_pending is not None
        self.assertEqual(ev_still_pending["acp_telemetry"]["phase"], "waiting_for_approval")

        # When the paused tool itself resumes (in_progress), approval wait resolves cleanly.
        ev_resumed = projector.project_update(
            AcpUpdateEvent(
                sequence=3,
                session_id="sess",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-approve", "kind": "execute", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=5),
        )
        assert ev_resumed is not None
        self.assertEqual(ev_resumed["acp_telemetry"]["phase"], "provider_progress")
        self.assertEqual(ev_resumed["acp_telemetry"]["reason"], "none")

        # An unbound generic approval pause stays waiting_for_approval across any tool update.
        generic_proj = AcpTelemetryProjector(
            job_id="job-generic-wait",
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev_generic_wait = generic_proj.project_permission_wait(
            tool_category="execute",
            tool_call_id=None,
            timestamp=t0 + timedelta(seconds=1),
        )
        self.assertIsNotNone(ev_generic_wait)
        # Repeated generic pause without tool_call_id is deduplicated (never double-counted).
        self.assertIsNone(
            generic_proj.project_permission_wait(
                tool_category="execute",
                tool_call_id=None,
                timestamp=t0 + timedelta(seconds=1, milliseconds=500),
            )
        )
        ev_generic_tool = generic_proj.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="sess",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "tc-any", "kind": "read", "status": "completed"},
            ),
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev_generic_tool is not None
        self.assertEqual(ev_generic_tool["acp_telemetry"]["phase"], "waiting_for_approval")
        self.assertEqual(ev_generic_tool["acp_telemetry"]["reason"], "approval_required")
        self.assertEqual(ev_generic_tool["acp_telemetry"]["counts"]["permission_waits"], 1)
        self.assertEqual(ev_generic_tool["acp_telemetry"]["counts"]["updates_deduplicated"], 1)

        # Tool already in_progress before requesting permission preserves waiting_for_approval
        # across metadata-only updates (omitting status), and clears it only when an explicit
        # non-pending status update arrives (without double-counting starts).
        inprog_proj = AcpTelemetryProjector(
            job_id="job-inprog-resume",
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        inprog_proj.project_update(
            AcpUpdateEvent(
                sequence=1,
                session_id="sess",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "tc-exec", "kind": "execute", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=1),
        )
        inprog_proj.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-exec",
            timestamp=t0 + timedelta(seconds=2),
        )
        # Title/metadata-only partial update omitting status MUST NOT clear waiting_for_approval!
        ev_meta_only = inprog_proj.project_update(
            AcpUpdateEvent(
                sequence=2,
                session_id="sess",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-exec", "title": "awaiting approval"},
            ),
            timestamp=t0 + timedelta(seconds=3),
        )
        self.assertIsNone(ev_meta_only)
        self.assertEqual(inprog_proj.to_cloud_event(observed_at=t0 + timedelta(seconds=3))["status"], "waiting_for_approval")

        ev_resume_same_status = inprog_proj.project_update(
            AcpUpdateEvent(
                sequence=3,
                session_id="sess",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-exec", "kind": "execute", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=5),
        )
        assert ev_resume_same_status is not None
        self.assertEqual(ev_resume_same_status["acp_telemetry"]["phase"], "provider_progress")
        self.assertEqual(ev_resume_same_status["acp_telemetry"]["reason"], "none")
        self.assertEqual(ev_resume_same_status["acp_telemetry"]["counts"]["tool_calls_started"], 1)

        # After tc-exec resumes, a NEW recurring permission request on the SAME tool_call_id
        # transitions back into waiting_for_approval and increments permission_waits, while
        # replaying an explicit request_id is still deduplicated!
        ev_second_wait = inprog_proj.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-exec",
            request_id="perm-req-2",
            timestamp=t0 + timedelta(seconds=7),
        )
        self.assertIsNotNone(ev_second_wait)
        assert ev_second_wait is not None
        self.assertEqual(ev_second_wait["acp_telemetry"]["phase"], "waiting_for_approval")
        self.assertEqual(ev_second_wait["acp_telemetry"]["counts"]["permission_waits"], 2)

        # Replaying request_id="perm-req-2" (even after resuming!) is still deduplicated.
        inprog_proj.project_update(
            AcpUpdateEvent(
                sequence=4,
                session_id="sess",
                kind="tool_call_update",
                payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-exec", "kind": "execute", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=8),
        )
        self.assertIsNone(
            inprog_proj.project_permission_wait(
                tool_category="execute",
                tool_call_id="tc-exec",
                request_id="perm-req-2",
                timestamp=t0 + timedelta(seconds=9),
            )
        )
        self.assertEqual(inprog_proj.to_cloud_event(observed_at=t0 + timedelta(seconds=9))["metrics"]["permission_waits"], 2)

        # Replayed tool_call omitting status for an existing in_progress tool inherits
        # existing status (in_progress) instead of regressing back to pending!
        self.assertIsNone(
            inprog_proj.project_update(
                AcpUpdateEvent(
                    sequence=5,
                    session_id="sess",
                    kind="tool_call",
                    payload={"sessionUpdate": "tool_call", "toolCallId": "tc-exec", "kind": "execute"},
                ),
                timestamp=t0 + timedelta(seconds=10),
            )
        )
        # Nullable/blank kind & status in tool_call_update preserve existing category, counters, stage, and status!
        self.assertIsNone(
            inprog_proj.project_update(
                AcpUpdateEvent(
                    sequence=6,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={"sessionUpdate": "tool_call_update", "toolCallId": "tc-exec", "kind": None, "status": None},
                ),
                timestamp=t0 + timedelta(seconds=10, milliseconds=500),
            )
        )
        # After transport end_turn, delayed plan/tool updates preserve result_not_ready lifecycle state!
        inprog_proj.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=11))
        ev_delayed_plan = inprog_proj.project_update(
            AcpUpdateEvent(
                sequence=7,
                session_id="sess",
                kind="plan",
                payload={"sessionUpdate": "plan", "entries": [{"content": "Late plan", "status": "completed"}]},
            ),
            timestamp=t0 + timedelta(seconds=12),
        )
        assert ev_delayed_plan is not None
        self.assertEqual(ev_delayed_plan["acp_telemetry"]["counts"]["tool_category_counts"], {"execute": 1})
        self.assertEqual(ev_delayed_plan["acp_telemetry"]["reported_stage"], "testing")
        obs_after_late_plan = inprog_proj.to_board_run_observation(
            run_id="acp-post-end-turn",
            session_id="a" * 32,
            work_id="work-post-end-turn",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=13),
        )
        self.assertEqual(obs_after_late_plan["lifecycle"]["reason"], "result_not_ready")
        self.assertEqual(obs_after_late_plan["reported_stage"], "testing")

    def test_project_prompt_result_verifies_binding_summary_and_cloud_event_preserves_pr_number(
        self,
    ) -> None:
        from code_mower.cloud_client.operations import _pr_number_from_run_event

        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )

        # Mismatched job_id, role, repository, or provider on prompt_result fails closed
        # BEFORE mutating projector state!
        wrong_job_prompt = _prompt_result(job_id="job-different", dropped_updates=3)
        wrong_role_prompt = _prompt_result(role="builder", dropped_updates=3)
        wrong_prov_prompt = _prompt_result(agent_id="claude", model_id="claude-sonnet-4")
        base_prompt = _prompt_result()
        wrong_repo_prompt = AcpPromptResult(
            **{
                **base_prompt.__dict__,
                "binding_summary": {**base_prompt.binding_summary, "repository": "other-org/other-repo"},
            }
        )
        for bad_prompt in (wrong_job_prompt, wrong_role_prompt, wrong_prov_prompt, wrong_repo_prompt):
            with self.assertRaises(ValueError):
                projector.project_prompt_result(bad_prompt)
        # Zero state mutated by rejected prompt_results.
        self.assertEqual(len(projector.events), 0)
        self.assertFalse(projector.to_cloud_event(observed_at=t0)["dimensions"]["updates_truncated"])

        # Validated pr_number propagates into cloud event dimensions for PR cost attribution.
        payload_with_pr = _valid_review_payload()
        payload_with_pr["pr_number"] = 42
        ok_prompt = _prompt_result(
            output_text=json.dumps(payload_with_pr),
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={"sessionUpdate": "usage_update", "cost": {"amount": 0.19, "currency": "USD", "scope": "run"}},
                ),
            ),
        )
        validated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=42,
            prompt_result=ok_prompt,
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        projector.project_prompt_result(ok_prompt, validated_result=validated, completed_at=t0 + timedelta(seconds=3))
        cloud_ev = projector.to_cloud_event()
        validate_cloud_event(cloud_ev)
        self.assertEqual(cloud_ev["dimensions"]["pr_number"], 42)
        self.assertEqual(_pr_number_from_run_event(cloud_ev), "42")
        self.assertAlmostEqual(cloud_ev["metrics"]["cost_usd"], 0.19, places=6)
        with self.assertRaises(ValueError):
            projector.to_cloud_event(pr_number=99)

        # Late permission notifications received after completion are deduplicated without
        # double-incrementing permission_waits!
        ev_late1 = projector.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-late",
            timestamp=t0 + timedelta(seconds=4),
        )
        ev_late2 = projector.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-late",
            timestamp=t0 + timedelta(seconds=5),
        )
        self.assertIsNotNone(ev_late1)
        self.assertIsNone(ev_late2)
        self.assertEqual(projector.to_cloud_event()["metrics"]["permission_waits"], 1)

        # Replaying the exact same AcpPromptResult (with a permission wait lacking request_id)
        # twice after transport completion keeps permission_waits == 1 (never double-counted!).
        replay_prompt = _prompt_result(
            permission_events=(
                {"action": "pause_for_owner", "tool_call_kind": "execute", "tool_call_id": "tc-perm-replay"},
            ),
        )
        replay_proj = AcpTelemetryProjector.from_prompt_result(
            replay_prompt,
            repository=REPO,
            started_at=t0,
        )
        replay_proj.project_prompt_result(replay_prompt, completed_at=t0 + timedelta(seconds=2))
        replay_proj.project_prompt_result(replay_prompt, completed_at=t0 + timedelta(seconds=2))
        self.assertEqual(replay_proj.to_cloud_event()["metrics"]["permission_waits"], 1)

        # Distinct explicit request_ids on the same (tool_call_id, category) ARE counted even
        # during post-completion replay, while replaying an already-seen request_id is deduplicated!
        distinct_prompt = _prompt_result(
            permission_events=(
                {"action": "pause_for_owner", "tool_call_kind": "execute", "tool_call_id": "tc-multi", "request_id": "req-1"},
                {"action": "pause_for_owner", "tool_call_kind": "execute", "tool_call_id": "tc-multi", "request_id": "req-2"},
                {"action": "pause_for_owner", "tool_call_kind": "execute", "tool_call_id": "tc-multi", "request_id": "req-1"},
            ),
        )
        distinct_proj = AcpTelemetryProjector.from_prompt_result(
            distinct_prompt,
            repository=REPO,
            started_at=t0,
        )
        distinct_proj.project_prompt_result(distinct_prompt, completed_at=t0 + timedelta(seconds=3))
        # Also verify another distinct explicit request_id arriving post-completion is counted.
        ev_post_distinct = distinct_proj.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-multi",
            request_id="req-3",
            timestamp=t0 + timedelta(seconds=4),
        )
        self.assertIsNotNone(ev_post_distinct)
        self.assertEqual(distinct_proj.to_cloud_event()["metrics"]["permission_waits"], 3)

        # Validated cancellations with reconciliation_required=True preserve reconcile_dispatch
        # lifecycle reason on both reviewer and builder projectors!
        for role in ("reviewer", "builder"):
            cancel_err = AcpCancelledError(
                "forced kill during mutation",
                session_id="sess-kill",
                quiesced=False,
                forced_kill=True,
                uncertain_mutation=True,
                reconciliation_required=True,
            )
            if role == "reviewer":
                val_cancel = validate_acp_review_verdict(
                    job_id=f"job-reconcile-{role}",
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    error=cancel_err,
                    agent_product="devin",
                )
            else:
                val_cancel = validate_acp_builder_result(
                    job_id=f"job-reconcile-{role}",
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    error=cancel_err,
                    agent_product="devin",
                )
            self.assertTrue(val_cancel.reconciliation_required)
            c_proj = AcpTelemetryProjector(
                job_id=f"job-reconcile-{role}",
                repository=REPO,
                role=role,
                provenance=self._provenance(role),
                started_at=t0,
            )
            ev_c = c_proj.project_completion(validated_result=val_cancel, timestamp=t0 + timedelta(seconds=2))
            assert ev_c is not None
            self.assertTrue(ev_c["acp_telemetry"]["activity"]["reconciliation_required"])
            obs_c = c_proj.to_board_run_observation(
                run_id=f"acp-cancel-{role}",
                session_id="a" * 32,
                work_id=f"work-cancel-{role}",
                worktree_id="sha256:" + ("b" * 64),
                observed_at=t0 + timedelta(seconds=3),
            )
            self.assertEqual(obs_c["lifecycle"]["state"], "terminated")
            self.assertEqual(obs_c["lifecycle"]["reason"], "reconcile_dispatch")

    def test_resolved_live_permission_wait_is_deduplicated_during_prompt_result_replay(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)

        # Case 1: live unkeyed permission wait -> resolved by tool update ->
        # project_prompt_result replays the retained permission event -> stays 1 (not 2).
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        p_ev = proj.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-perm-1",
            timestamp=t0 + timedelta(seconds=1),
        )
        self.assertIsNotNone(p_ev)
        self.assertEqual(p_ev["acp_telemetry"]["counts"]["permission_waits"], 1)
        resumed = proj.project_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-perm-1",
                "kind": "execute",
                "status": "in_progress",
            },
            timestamp=t0 + timedelta(seconds=2),
        )
        self.assertIsNotNone(resumed)
        self.assertEqual(resumed["summary"]["phase"], "provider_progress")

        prompt = _prompt_result(
            elapsed_s=3.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-perm-1",
                        "kind": "execute",
                        "status": "in_progress",
                    },
                ),
            ),
            permission_events=(
                {
                    "session_id": "sess",
                    "tool_call_id": "tc-perm-1",
                    "tool_call_kind": "execute",
                    "action": "pause_for_owner",
                    "requires_owner_action": True,
                },
            ),
        )
        replayed = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=3))
        perm_replayed = [
            e for e in replayed if e["acp_telemetry"]["activity"]["event_kind"] == "permission_wait"
        ]
        self.assertEqual(perm_replayed, [])
        self.assertEqual(replayed[-1]["acp_telemetry"]["activity"]["event_kind"], "transport_completion")
        self.assertEqual(replayed[-1]["acp_telemetry"]["counts"]["permission_waits"], 1)
        self.assertEqual(replayed[-1]["summary"]["phase"], "provider_progress")

        # Replaying project_prompt_result a second time stays idempotent at 1.
        self.assertEqual(proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=3)), ())
        cloud = proj.to_cloud_event(observed_at=t0 + timedelta(seconds=3))
        validate_cloud_event(cloud)
        self.assertEqual(cloud["metrics"]["permission_waits"], 1)

        # Case 2: two distinct live unkeyed permission waits on the same tool call (resolved in
        # between) count as 2 live and stay 2 when both retained events are replayed.
        proj2 = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        self.assertIsNotNone(
            proj2.project_permission_wait(
                tool_category="execute",
                tool_call_id="tc-perm-2",
                timestamp=t0 + timedelta(seconds=1),
            )
        )
        self.assertIsNotNone(
            proj2.project_update(
                {"sessionUpdate": "tool_call_update", "toolCallId": "tc-perm-2", "status": "in_progress"},
                timestamp=t0 + timedelta(seconds=2),
            )
        )
        second_live = proj2.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-perm-2",
            timestamp=t0 + timedelta(seconds=3),
        )
        self.assertIsNotNone(second_live)
        self.assertEqual(second_live["acp_telemetry"]["counts"]["permission_waits"], 2)
        self.assertIsNotNone(
            proj2.project_update(
                {"sessionUpdate": "tool_call_update", "toolCallId": "tc-perm-2", "status": "completed"},
                timestamp=t0 + timedelta(seconds=4),
            )
        )
        prompt2 = _prompt_result(
            elapsed_s=5.0,
            permission_events=(
                {"tool_call_id": "tc-perm-2", "tool_call_kind": "execute", "action": "pause_for_owner"},
                {"tool_call_id": "tc-perm-2", "tool_call_kind": "execute", "action": "pause_for_owner"},
            ),
        )
        replayed2 = proj2.project_prompt_result(prompt2, completed_at=t0 + timedelta(seconds=5))
        self.assertEqual(replayed2[-1]["acp_telemetry"]["counts"]["permission_waits"], 2)

        # Case 3: live keyed permission wait (request_id="req-1") resolved, then prompt_result
        # replays req-1 (deduped) + genuinely new req-2 (counted -> 2); and unkeyed retained
        # replay after live keyed wait (AcpClient event_record shape) stays 1.
        proj3 = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        self.assertIsNotNone(
            proj3.project_permission_wait(
                tool_category="execute",
                tool_call_id="tc-perm-3",
                request_id="req-1",
                timestamp=t0 + timedelta(seconds=1),
            )
        )
        self.assertIsNotNone(
            proj3.project_update(
                {"sessionUpdate": "tool_call_update", "toolCallId": "tc-perm-3", "status": "in_progress"},
                timestamp=t0 + timedelta(seconds=2),
            )
        )
        prompt3 = _prompt_result(
            elapsed_s=3.0,
            permission_events=(
                {
                    "tool_call_id": "tc-perm-3",
                    "tool_call_kind": "execute",
                    "request_id": "req-1",
                    "action": "pause_for_owner",
                },
                {
                    "tool_call_id": "tc-perm-3",
                    "tool_call_kind": "execute",
                    "request_id": "req-2",
                    "action": "pause_for_owner",
                },
            ),
        )
        replayed3 = proj3.project_prompt_result(prompt3, completed_at=t0 + timedelta(seconds=3))
        self.assertEqual(replayed3[-1]["acp_telemetry"]["counts"]["permission_waits"], 2)

        proj4 = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        self.assertIsNotNone(
            proj4.project_permission_wait(
                tool_category="execute",
                tool_call_id="tc-perm-4",
                request_id="req-live-4",
                timestamp=t0 + timedelta(seconds=1),
            )
        )
        self.assertIsNotNone(
            proj4.project_update(
                {"sessionUpdate": "tool_call_update", "toolCallId": "tc-perm-4", "status": "in_progress"},
                timestamp=t0 + timedelta(seconds=2),
            )
        )
        prompt4 = _prompt_result(
            elapsed_s=3.0,
            permission_events=(
                {"tool_call_id": "tc-perm-4", "tool_call_kind": "execute", "action": "pause_for_owner"},
            ),
        )
        replayed4 = proj4.project_prompt_result(prompt4, completed_at=t0 + timedelta(seconds=3))
        self.assertEqual(replayed4[-1]["acp_telemetry"]["counts"]["permission_waits"], 1)

    def test_from_prompt_result_preserves_unavailable_timing_for_invalid_completion_timestamp(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        late_clock = lambda: t0 + timedelta(seconds=100)  # noqa: E731
        prompt = _prompt_result(elapsed_s=1.25)

        for bad_ts in ("not-a-timestamp", "", "   "):
            with self.subTest(bad_completed_at=bad_ts):
                proj = AcpTelemetryProjector.from_prompt_result(
                    prompt,
                    repository=REPO,
                    started_at=t0,
                    completed_at=bad_ts,
                    clock=late_clock,
                )
                emitted = proj.project_prompt_result(prompt)
                self.assertEqual(len(emitted), 1)
                self.assertIsNone(emitted[0]["acp_telemetry"]["latency_ms"])
                self.assertFalse(emitted[0]["acp_telemetry"]["latency_available"])

                measurements = proj.to_board_measurements()
                self.assertIsNone(measurements["elapsed_seconds"]["value"])
                self.assertEqual(measurements["elapsed_seconds"]["coverage"], "unavailable")

                cloud = proj.to_cloud_event()
                validate_cloud_event(cloud)
                self.assertNotIn("wall_seconds", cloud["metrics"])
                self.assertFalse(cloud["dimensions"]["timing_available"])

        # Same when started_at is also omitted alongside an invalid completed_at.
        proj_no_start = AcpTelemetryProjector.from_prompt_result(
            prompt,
            repository=REPO,
            completed_at="not-a-timestamp",
            clock=late_clock,
        )
        emitted_no_start = proj_no_start.project_prompt_result(prompt)
        self.assertIsNone(emitted_no_start[0]["acp_telemetry"]["latency_ms"])
        self.assertEqual(
            proj_no_start.to_board_measurements()["elapsed_seconds"]["coverage"], "unavailable"
        )
        self.assertNotIn("wall_seconds", proj_no_start.to_cloud_event()["metrics"])

        # Explicit valid completed_at override on project_prompt_result still measures accurately
        # when started_at was known.
        proj_override = AcpTelemetryProjector.from_prompt_result(
            prompt,
            repository=REPO,
            started_at=t0,
            completed_at="not-a-timestamp",
            clock=late_clock,
        )
        emitted_override = proj_override.project_prompt_result(
            prompt,
            completed_at=t0 + timedelta(seconds=1.25),
        )
        self.assertAlmostEqual(emitted_override[0]["acp_telemetry"]["latency_ms"], 1250.0, places=3)
        self.assertTrue(emitted_override[0]["acp_telemetry"]["latency_available"])
        self.assertAlmostEqual(
            proj_override.to_board_measurements()["elapsed_seconds"]["value"], 1.25, places=3
        )
        self.assertEqual(
            proj_override.to_board_measurements()["elapsed_seconds"]["coverage"], "complete"
        )

        # Invalid elapsed_s during historical replay never falls back to live clock or fabricates 0.0s.
        for bad_elapsed in (-1.0, float("nan"), float("inf")):
            with self.subTest(bad_elapsed=bad_elapsed):
                bad_prompt = _prompt_result(elapsed_s=bad_elapsed)
                proj_hist = AcpTelemetryProjector.from_prompt_result(
                    bad_prompt,
                    repository=REPO,
                    started_at=t0,
                    clock=late_clock,
                )
                emitted_hist = proj_hist.project_prompt_result(bad_prompt)
                self.assertIsNone(emitted_hist[0]["acp_telemetry"]["latency_ms"])
                self.assertEqual(
                    proj_hist.to_board_measurements()["elapsed_seconds"]["coverage"],
                    "unavailable",
                )
                self.assertNotIn("wall_seconds", proj_hist.to_cloud_event()["metrics"])

                proj_end_only = AcpTelemetryProjector.from_prompt_result(
                    bad_prompt,
                    repository=REPO,
                    completed_at=t0 + timedelta(seconds=5),
                    clock=late_clock,
                )
                emitted_end_only = proj_end_only.project_prompt_result(bad_prompt)
                self.assertIsNone(emitted_end_only[0]["acp_telemetry"]["latency_ms"])
                self.assertEqual(
                    proj_end_only.to_board_measurements()["elapsed_seconds"]["coverage"],
                    "unavailable",
                )
                self.assertNotIn("wall_seconds", proj_end_only.to_cloud_event()["metrics"])

    def test_live_unkeyed_and_live_sequenced_identical_updates_both_count_while_prompt_replay_deduplicates(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        dot_payload = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "."}}
        plan_payload = {"sessionUpdate": "plan", "entries": [{"content": "Inspect diff", "status": "in_progress"}]}
        missing_usage_payload = {"sessionUpdate": "usage_update", "used": 10000, "size": 200000}

        # Live unkeyed update followed by live sequenced update with identical payload:
        # BOTH are distinct live updates and MUST both count!
        proj.project_update(dot_payload, timestamp=t0 + timedelta(seconds=1))
        proj.project_update(
            AcpUpdateEvent(sequence=1, session_id="sess", kind="agent_message_chunk", payload=dot_payload),
            timestamp=t0 + timedelta(seconds=2),
        )
        # Explicit duplicate of live sequence=1 IS deduplicated.
        proj.project_update(
            AcpUpdateEvent(sequence=1, session_id="sess", kind="agent_message_chunk", payload=dot_payload),
            timestamp=t0 + timedelta(seconds=2, milliseconds=500),
        )

        ev_plan_1 = proj.project_update(plan_payload, timestamp=t0 + timedelta(seconds=3))
        ev_plan_2 = proj.project_update(
            AcpUpdateEvent(sequence=2, session_id="sess", kind="plan", payload=plan_payload),
            timestamp=t0 + timedelta(seconds=4),
        )
        self.assertIsNotNone(ev_plan_1)
        self.assertIsNotNone(ev_plan_2)
        assert ev_plan_2 is not None
        self.assertEqual(ev_plan_2["acp_telemetry"]["counts"]["message_chunks_discarded"], 2)
        self.assertEqual(ev_plan_2["acp_telemetry"]["counts"]["plan_updates"], 2)
        self.assertEqual(ev_plan_2["acp_telemetry"]["counts"]["updates_deduplicated"], 1)

        # Live unkeyed usage snapshot followed by live sequenced identical usage snapshot
        # both count as live observations (not swallowed before prompt replay).
        ev_u1 = proj.project_update(missing_usage_payload, timestamp=t0 + timedelta(seconds=5))
        ev_u2 = proj.project_update(
            AcpUpdateEvent(sequence=3, session_id="sess", kind="usage_update", payload=missing_usage_payload),
            timestamp=t0 + timedelta(seconds=6),
        )
        self.assertIsNotNone(ev_u1)
        self.assertIsNotNone(ev_u2)
        self.assertEqual(proj.cost_tracker.snapshot()["missing_cost_updates"], 2)

        # Subsequent project_prompt_result() replay containing the already-seen live
        # sequences (1, 2, 3) plus sequenced copies (4, 5, 6) of the live unkeyed updates
        # deduplicates ALL of them without double-counting!
        prompt = _prompt_result(
            elapsed_s=7.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="agent_message_chunk", payload=dot_payload),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="plan", payload=plan_payload),
                AcpUpdateEvent(sequence=3, session_id="sess", kind="usage_update", payload=missing_usage_payload),
                AcpUpdateEvent(sequence=4, session_id="sess", kind="agent_message_chunk", payload=dot_payload),
                AcpUpdateEvent(sequence=5, session_id="sess", kind="plan", payload=plan_payload),
                AcpUpdateEvent(sequence=6, session_id="sess", kind="usage_update", payload=missing_usage_payload),
            ),
        )
        emitted = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=7))
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["acp_telemetry"]["activity"]["event_kind"], "transport_completion")
        counts = emitted[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts["message_chunks_discarded"], 2)
        self.assertEqual(counts["plan_updates"], 2)
        self.assertEqual(proj.cost_tracker.snapshot()["missing_cost_updates"], 2)

    def test_arbitrary_provider_stop_reason_and_error_code_are_allowlisted_in_telemetry(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        secret_stop = "secret-prompt-leak"
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev = proj.project_completion(
            stop_reason=secret_stop,
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev is not None
        self.assertEqual(ev["acp_telemetry"]["activity"]["stop_reason"], "unknown")
        self.assertEqual(ev["acp_telemetry"]["phase"], "failed")
        cloud = proj.to_cloud_event(observed_at=t0 + timedelta(seconds=2))
        validate_cloud_event(cloud)
        obs = proj.to_board_run_observation(
            run_id="acp-stop-allowlist",
            session_id="a" * 32,
            work_id="work-stop-allowlist",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=2),
        )
        measurements = proj.to_board_measurements(observed_at=t0 + timedelta(seconds=2))
        bundle = json.dumps(
            {
                "event": ev,
                "cloud": cloud,
                "obs": obs,
                "measurements": measurements,
                "cost_snapshot": proj.cost_tracker.snapshot(),
            },
            sort_keys=True,
        )
        self.assertNotIn(secret_stop, bundle)

        # Prompt-result replay path also allowlists unsupported stop_reason to "unknown".
        bad_prompt = _prompt_result(stop_reason=secret_stop, elapsed_s=1.0)
        proj_replay = AcpTelemetryProjector.from_prompt_result(
            bad_prompt,
            repository=REPO,
            started_at=t0,
        )
        emitted_replay = proj_replay.project_prompt_result(
            bad_prompt,
            completed_at=t0 + timedelta(seconds=1),
        )
        self.assertEqual(len(emitted_replay), 1)
        self.assertEqual(emitted_replay[0]["acp_telemetry"]["activity"]["stop_reason"], "unknown")
        self.assertNotIn(secret_stop, json.dumps(emitted_replay[0]))

        # Supported stop reasons (plus US spelling alias "canceled" -> "cancelled") pass cleanly.
        for raw_stop, expected_stop in (
            ("end_turn", "end_turn"),
            ("max_tokens", "max_tokens"),
            ("max_turn_requests", "max_turn_requests"),
            ("refusal", "refusal"),
            ("cancelled", "cancelled"),
            ("canceled", "cancelled"),
            ("custom_provider_reason", "unknown"),
            ("", "unknown"),
        ):
            with self.subTest(raw_stop=raw_stop):
                p_stop = AcpTelemetryProjector(
                    job_id=JOB_ID,
                    repository=REPO,
                    role="reviewer",
                    provenance=self._provenance("reviewer"),
                    started_at=t0,
                )
                ev_stop = p_stop.project_completion(
                    stop_reason=raw_stop,
                    timestamp=t0 + timedelta(seconds=1),
                )
                assert ev_stop is not None
                self.assertEqual(ev_stop["acp_telemetry"]["activity"]["stop_reason"], expected_stop)

        # Arbitrary AcpError.code strings are allowlisted and never leak into telemetry.
        secret_err_code = "secret-provider-error-code"
        proj_err = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev_err = proj_err.project_completion(
            error=AcpTransportError("provider failed", code=secret_err_code),
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev_err is not None
        self.assertEqual(ev_err["acp_telemetry"]["activity"]["error_code"], "acp_error")
        self.assertNotIn(secret_err_code, json.dumps(ev_err))

    def test_deduplicated_live_unsequenced_updates_reconcile_without_replay_regression_or_inflation(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        pending_payload = {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-dup-pending",
            "kind": "execute",
            "status": "pending",
        }
        in_progress_payload = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-dup-pending",
            "kind": "execute",
            "status": "in_progress",
        }
        plan_a = {"sessionUpdate": "plan", "entries": [{"content": "Step 1", "status": "in_progress"}]}
        plan_b = {"sessionUpdate": "plan", "entries": [{"content": "Step 2", "status": "in_progress"}]}
        cost_10 = {"sessionUpdate": "usage_update", "used": 10000, "size": 200000, "cost": {"amount": 0.10, "currency": "USD"}}
        cost_20 = {"sessionUpdate": "usage_update", "used": 20000, "size": 200000, "cost": {"amount": 0.20, "currency": "USD"}}

        # Live unsequenced [pending, pending, in_progress], [plan A, plan A, plan B],
        # and [cost $0.10, cost $0.10, cost $0.20].
        self.assertIsNotNone(proj.project_update(pending_payload, timestamp=t0 + timedelta(seconds=1)))
        self.assertIsNone(proj.project_update(pending_payload, timestamp=t0 + timedelta(seconds=2)))
        ev_inprog = proj.project_update(in_progress_payload, timestamp=t0 + timedelta(seconds=3))
        self.assertIsNotNone(ev_inprog)

        self.assertIsNotNone(proj.project_update(plan_a, timestamp=t0 + timedelta(seconds=4)))
        self.assertIsNone(proj.project_update(plan_a, timestamp=t0 + timedelta(seconds=5)))
        self.assertIsNotNone(proj.project_update(plan_b, timestamp=t0 + timedelta(seconds=6)))

        self.assertIsNotNone(proj.project_update(cost_10, timestamp=t0 + timedelta(seconds=7)))
        self.assertIsNone(proj.project_update(cost_10, timestamp=t0 + timedelta(seconds=8)))
        ev_cost20 = proj.project_update(cost_20, timestamp=t0 + timedelta(seconds=9))
        self.assertIsNotNone(ev_cost20)
        assert ev_cost20 is not None
        processed_before_replay = ev_cost20["acp_telemetry"]["counts"]["updates_processed"]
        self.assertEqual(processed_before_replay, 6)

        # Sequenced prompt_result replay of all live updates PLUS an extra stale pending update
        # MUST NOT emit any extra tool/plan/usage events, inflate activity counts, regress
        # tool state back to pending, or trigger a spurious cost provider_reset!
        prompt = _prompt_result(
            elapsed_s=10.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="tool_call", payload=pending_payload),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="tool_call", payload=pending_payload),
                AcpUpdateEvent(sequence=3, session_id="sess", kind="tool_call_update", payload=in_progress_payload),
                AcpUpdateEvent(
                    sequence=4,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-dup-pending",
                        "kind": "execute",
                        "status": "pending",
                    },
                ),
                AcpUpdateEvent(sequence=5, session_id="sess", kind="plan", payload=plan_a),
                AcpUpdateEvent(sequence=6, session_id="sess", kind="plan", payload=plan_a),
                AcpUpdateEvent(sequence=7, session_id="sess", kind="plan", payload=plan_b),
                AcpUpdateEvent(sequence=8, session_id="sess", kind="usage_update", payload=cost_10),
                AcpUpdateEvent(sequence=9, session_id="sess", kind="usage_update", payload=cost_10),
                AcpUpdateEvent(sequence=10, session_id="sess", kind="usage_update", payload=cost_20),
            ),
        )
        replayed = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=10))
        self.assertEqual(len(replayed), 1)
        self.assertEqual(replayed[0]["acp_telemetry"]["activity"]["event_kind"], "transport_completion")
        counts = replayed[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts["updates_processed"], processed_before_replay)
        self.assertEqual(counts["tool_calls_started"], 1)
        self.assertEqual(counts["plan_updates"], 2)

        # Tool state stayed in_progress (never regressed to pending), so a redundant
        # in_progress update is still a no-op!
        self.assertIsNone(
            proj.project_update(
                AcpUpdateEvent(sequence=11, session_id="sess", kind="tool_call_update", payload=in_progress_payload),
                timestamp=t0 + timedelta(seconds=11),
            )
        )
        cost_snap = proj.cost_tracker.snapshot()
        self.assertEqual(cost_snap["status"], "observed")
        self.assertAlmostEqual(cost_snap["cumulative_amount"], 0.20, places=6)
        self.assertFalse(cost_snap["provider_reset_detected"])

    def test_unmeasured_transport_completion_locks_unavailable_duration_across_later_validation(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        valid_prompt = _prompt_result(output_text=json.dumps(_valid_review_payload()))
        validated = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=valid_prompt,
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        self.assertTrue(validated.accepted)

        # Unmeasured transport end_turn followed 60s later by timestamped validated completion
        # MUST keep run duration unavailable instead of reporting 60.0s!
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev_transport = proj.project_completion(
            stop_reason="end_turn",
            timestamp="not-a-timestamp",
        )
        assert ev_transport is not None
        self.assertIsNone(ev_transport["acp_telemetry"]["latency_ms"])
        self.assertFalse(ev_transport["acp_telemetry"]["latency_available"])

        ev_val = proj.project_completion(
            validated_result=validated,
            timestamp=t0 + timedelta(seconds=60),
        )
        assert ev_val is not None
        self.assertIsNone(ev_val["acp_telemetry"]["latency_ms"])
        self.assertFalse(ev_val["acp_telemetry"]["latency_available"])

        measurements = proj.to_board_measurements(observed_at=t0 + timedelta(seconds=65))
        self.assertIsNone(measurements["elapsed_seconds"]["value"])
        self.assertEqual(measurements["elapsed_seconds"]["coverage"], "unavailable")

        cloud = proj.to_cloud_event(observed_at=t0 + timedelta(seconds=65))
        validate_cloud_event(cloud)
        self.assertNotIn("wall_seconds", cloud["metrics"])
        self.assertFalse(cloud["dimensions"]["timing_available"])

        # Same if cancellation follows an unmeasured transport completion.
        proj_cancel = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        proj_cancel.project_completion(stop_reason="end_turn", timestamp="not-a-timestamp")
        ev_cancel = proj_cancel.project_cancellation(timestamp=t0 + timedelta(seconds=60))
        assert ev_cancel is not None
        self.assertIsNone(ev_cancel["acp_telemetry"]["latency_ms"])
        self.assertFalse(ev_cancel["acp_telemetry"]["latency_available"])
        self.assertEqual(
            proj_cancel.to_board_measurements()["elapsed_seconds"]["coverage"],
            "unavailable",
        )
        self.assertNotIn("wall_seconds", proj_cancel.to_cloud_event()["metrics"])

    def test_mismatched_adapter_version_adapter_name_wire_protocol_and_head_sha_rejected_fail_closed(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        base_prompt = _prompt_result(output_text=json.dumps(_valid_review_payload()))
        proj = AcpTelemetryProjector.from_prompt_result(
            base_prompt,
            repository=REPO,
            started_at=t0,
        )

        # Mismatched adapter_version on prompt_result and validated_result MUST raise ValueError!
        diff_adapter_prompt = _prompt_result(
            adapter_version="9.9.9",
            output_text=json.dumps(_valid_review_payload()),
        )
        diff_adapter_val = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=diff_adapter_prompt,
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        with self.assertRaises(ValueError):
            proj.project_prompt_result(diff_adapter_prompt)
        with self.assertRaises(ValueError):
            proj.project_completion(validated_result=diff_adapter_val, timestamp=t0 + timedelta(seconds=2))
        with self.assertRaises(ValueError):
            proj.to_cloud_event(validated_result=diff_adapter_val, observed_at=t0 + timedelta(seconds=2))

        # Mismatched adapter_name, transport_wire, protocol_version, and expected_head_sha
        # are all rejected fail-closed too.
        diff_adapter_name_prompt = AcpPromptResult(
            **{
                **base_prompt.__dict__,
                "provenance": {**base_prompt.provenance, "adapter_name": "other-adapter"},
            }
        )
        diff_wire_prompt = AcpPromptResult(
            **{
                **base_prompt.__dict__,
                "provenance": {**base_prompt.provenance, "transport": "acp_http"},
            }
        )
        diff_proto_prompt = AcpPromptResult(
            **{
                **base_prompt.__dict__,
                "provenance": {**base_prompt.provenance, "protocol_version": 2},
            }
        )
        diff_head_prompt = AcpPromptResult(
            **{
                **base_prompt.__dict__,
                "binding_summary": {**base_prompt.binding_summary, "expected_head_sha": NEW_SHA},
            }
        )
        for bad_prompt in (
            diff_adapter_name_prompt,
            diff_wire_prompt,
            diff_proto_prompt,
            diff_head_prompt,
        ):
            with self.assertRaises(ValueError):
                proj.project_prompt_result(bad_prompt)
        self.assertEqual(len(proj.events), 0)

        diff_head_val = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=NEW_SHA,
            prompt_result=_prompt_result(
                expected_head_sha=NEW_SHA,
                output_text=json.dumps(_valid_review_payload(head_sha=NEW_SHA)),
            ),
            observed_head_sha=NEW_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        with self.assertRaises(ValueError):
            proj.project_completion(validated_result=diff_head_val, timestamp=t0 + timedelta(seconds=2))

    def test_valid_acp_run_binding_long_and_spaced_job_ids_project_end_to_end(self) -> None:
        from code_mower.acp.models import AcpRunBinding

        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=4)
        long_job_a = "job-" + ("b" * 200) + "-tail-a"
        long_job_b = "job-" + ("b" * 200) + "-tail-b"
        spaced_job = "job  with   repeated  spaces"
        collapsed_job = "job with repeated spaces"

        with tempfile.TemporaryDirectory() as tmpdir:
            seen_telemetry_ids: set[str] = set()
            for exact_job, mismatched_job in (
                (long_job_a, long_job_b),
                (spaced_job, collapsed_job),
            ):
                with self.subTest(job_len=len(exact_job)):
                    binding = AcpRunBinding(
                        checkout_path=Path(tmpdir),
                        role="builder",
                        job_id=f"  {exact_job}  ",
                        expected_head_sha=BASE_SHA,
                    )
                    self.assertEqual(binding.job_id, exact_job)
                    bld_payload = _valid_builder_payload(job_id=exact_job)
                    prompt = _prompt_result(
                        role="builder",
                        job_id=binding.job_id,
                        elapsed_s=4.0,
                        output_text=json.dumps(bld_payload),
                        updates=(
                            AcpUpdateEvent(
                                sequence=1,
                                session_id="sess",
                                kind="tool_call",
                                payload={
                                    "sessionUpdate": "tool_call",
                                    "toolCallId": "tc-1",
                                    "kind": "edit",
                                    "status": "completed",
                                },
                            ),
                        ),
                    )
                    validated = validate_acp_builder_result(
                        job_id=exact_job,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=prompt,
                        observed_head_sha=NEW_SHA,
                    )
                    self.assertTrue(validated.accepted)
                    self.assertTrue(validated.delivered)

                    projector = AcpTelemetryProjector.from_prompt_result(
                        prompt,
                        repository=REPO,
                        started_at=t0,
                        completed_at=t1,
                    )
                    self.assertEqual(projector.job_id, exact_job)
                    self.assertTrue(projector.telemetry_job_id.startswith("acp-job-"))
                    self.assertLessEqual(len(projector.telemetry_job_id), 128)
                    seen_telemetry_ids.add(projector.telemetry_job_id)

                    emitted = projector.project_prompt_result(prompt, validated_result=validated)
                    self.assertEqual(len(emitted), 2)
                    for ev in emitted:
                        self.assertEqual(ev["acp_telemetry"]["job_id"], projector.telemetry_job_id)
                        self.assertNotIn(exact_job, json.dumps(ev))

                    session_hex = "c" * 32
                    worktree_id = "sha256:" + ("d" * 64)
                    run_obs = projector.to_board_run_observation(
                        run_id="acp-run-long-id",
                        session_id=session_hex,
                        work_id="work-1116-long",
                        worktree_id=worktree_id,
                        observed_at=t1,
                    )
                    measurements = projector.to_board_measurements(observed_at=t1)
                    observation = {
                        "schema": "code_mower.boardObservation.v1",
                        "kind": "work",
                        "created_at": "2026-12-08T10:00:04Z",
                        "scope": {
                            "session_id": session_hex,
                            "repository": REPO,
                            "worktree_id": worktree_id,
                        },
                        "display": {"authorized": True, "session_label": "acp-check"},
                        "sources": [
                            {
                                "id": "acp-runner",
                                "kind": "local_runner",
                                "freshness": "fresh",
                                "coverage": "complete",
                                "event_at": "2026-12-08T10:00:04Z",
                                "observed_at": "2026-12-08T10:00:04Z",
                                "checked_at": "2026-12-08T10:00:04Z",
                                "heartbeat_at": "2026-12-08T10:00:04Z",
                            }
                        ],
                        "work": {
                            "id": "work-1116-long",
                            "reference": "issue-1116",
                            "stage": "in_review",
                            "reasons": [],
                            "primary": {"actor": "none", "action": "none"},
                            "pull_request": {"number": 42, "head_sha": NEW_SHA},
                            "runs": [run_obs],
                            "evidence": {
                                "lease": {"state": "unknown", "source_id": None},
                                "assignment": {"state": "unknown", "source_id": None},
                                "review_request": {"state": "unknown", "source_id": None},
                                "review": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                                "ci": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                                "gate_publisher": {"state": "unknown", "source_id": None},
                                "gate": {"state": "unknown", "source_id": None, "head_sha": None, "coverage": "unavailable"},
                                "merge": {"state": "unknown", "source_id": None},
                            },
                            "measurements": measurements,
                        },
                        "unlinked": [],
                    }
                    _assert_board_observation_shape(observation)

                    cloud = projector.to_cloud_event(validated_result=validated, observed_at=t1)
                    validate_cloud_event(cloud)
                    self.assertEqual(cloud["dimensions"]["job_id"], projector.telemetry_job_id)
                    self.assertNotIn(exact_job, json.dumps(cloud))

                    # Exact binding comparison STILL rejects mismatched job_ids!
                    mismatch_prompt = _prompt_result(
                        role="builder",
                        job_id=mismatched_job,
                        output_text=json.dumps(_valid_builder_payload(job_id=mismatched_job)),
                    )
                    mismatch_val = validate_acp_builder_result(
                        job_id=mismatched_job,
                        repository=REPO,
                        expected_head_sha=BASE_SHA,
                        prompt_result=mismatch_prompt,
                        observed_head_sha=NEW_SHA,
                    )
                    with self.assertRaises(ValueError):
                        projector.project_prompt_result(mismatch_prompt)
                    with self.assertRaises(ValueError):
                        projector.to_cloud_event(validated_result=mismatch_val, observed_at=t1)

            self.assertEqual(len(seen_telemetry_ids), 2)

    def test_older_replayed_sequenced_cost_plan_and_tool_updates_do_not_invalidate_newer_state(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        # Live projection already received newer sequenced updates (seq=5, 6, 7).
        ev_cost_new = proj.project_update(
            AcpUpdateEvent(
                sequence=5,
                session_id="sess",
                kind="usage_update",
                payload={
                    "sessionUpdate": "usage_update",
                    "used": 40000,
                    "size": 200000,
                    "cost": {"amount": 0.20, "currency": "USD"},
                },
            ),
            timestamp=t0 + timedelta(seconds=5),
        )
        ev_plan_new = proj.project_update(
            AcpUpdateEvent(
                sequence=6,
                session_id="sess",
                kind="plan",
                payload={"sessionUpdate": "plan", "entries": [{"content": "Final pass", "status": "in_progress"}]},
            ),
            timestamp=t0 + timedelta(seconds=6),
        )
        ev_tool_new = proj.project_update(
            AcpUpdateEvent(
                sequence=7,
                session_id="sess",
                kind="tool_call_update",
                payload={
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-seq-1",
                    "kind": "execute",
                    "status": "in_progress",
                },
            ),
            timestamp=t0 + timedelta(seconds=7),
        )
        self.assertIsNotNone(ev_cost_new)
        self.assertIsNotNone(ev_plan_new)
        self.assertIsNotNone(ev_tool_new)

        # Retained prompt_result includes older unseen sequences (seq=2, 3, 4) alongside seq=5, 6, 7.
        prompt = _prompt_result(
            elapsed_s=8.0,
            updates=(
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 12000,
                        "size": 200000,
                        "cost": {"amount": 0.10, "currency": "USD"},
                    },
                ),
                AcpUpdateEvent(
                    sequence=3,
                    session_id="sess",
                    kind="plan",
                    payload={"sessionUpdate": "plan", "entries": [{"content": "Early plan", "status": "pending"}]},
                ),
                AcpUpdateEvent(
                    sequence=4,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-seq-1",
                        "kind": "read",
                        "status": "pending",
                    },
                ),
                AcpUpdateEvent(
                    sequence=5,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 40000,
                        "size": 200000,
                        "cost": {"amount": 0.20, "currency": "USD"},
                    },
                ),
                AcpUpdateEvent(
                    sequence=6,
                    session_id="sess",
                    kind="plan",
                    payload={"sessionUpdate": "plan", "entries": [{"content": "Final pass", "status": "in_progress"}]},
                ),
                AcpUpdateEvent(
                    sequence=7,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-seq-1",
                        "kind": "execute",
                        "status": "in_progress",
                    },
                ),
            ),
        )
        emitted = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=8))
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["acp_telemetry"]["activity"]["event_kind"], "transport_completion")

        cost_snap = proj.cost_tracker.snapshot()
        self.assertEqual(cost_snap["status"], "observed")
        self.assertAlmostEqual(cost_snap["cumulative_amount"], 0.20, places=6)
        self.assertFalse(cost_snap["provider_reset_detected"])
        self.assertEqual(cost_snap["updates_observed"], 2)
        self.assertEqual(proj.cost_tracker.context_window_snapshot()["used"], 40000)
        counts = emitted[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts["updates_processed"], 6)
        self.assertEqual(counts["updates_deduplicated"], 3)
        self.assertEqual(counts["plan_updates"], 2)
        self.assertEqual(counts["tool_category_counts"], {"execute": 1})

    def test_settled_cost_provenance_preserved_on_equal_amount_observed_updates(self) -> None:
        tracker = AcpCostTracker(default_scope="run")
        r1 = tracker.record_usage_update(
            {
                "used": 10000,
                "size": 200000,
                "cost": {
                    "amount": 0.10,
                    "currency": "USD",
                    "settlement": "settled",
                    "provenance": "provider_settled",
                },
            },
            sequence=1,
        )
        self.assertTrue(r1.recorded)
        self.assertEqual(tracker.snapshot()["status"], "settled")
        self.assertEqual(tracker.snapshot()["provenance"], "provider_settled")

        # Equal-amount observed update with acp_usage_update provenance MUST preserve
        # BOTH status="settled" AND provenance="provider_settled"!
        r2 = tracker.record_usage_update(
            {
                "used": 18000,
                "size": 200000,
                "cost": {
                    "amount": 0.10,
                    "currency": "USD",
                    "settlement": "observed",
                    "provenance": "acp_usage_update",
                },
            },
            sequence=2,
        )
        self.assertTrue(r2.recorded)
        snap2 = tracker.snapshot()
        self.assertEqual(snap2["status"], "settled")
        self.assertEqual(snap2["settlement"], "settled")
        self.assertEqual(snap2["provenance"], "provider_settled")
        self.assertEqual(snap2["currency"], "USD")
        self.assertAlmostEqual(snap2["cumulative_amount"], 0.10, places=6)

        # Equal-amount settled update with weaker provenance also keeps provider_settled.
        tracker.record_usage_update(
            {
                "used": 19000,
                "size": 200000,
                "cost": {
                    "amount": 0.10,
                    "currency": "USD",
                    "settlement": "settled",
                    "provenance": "acp_usage_update",
                },
            },
            sequence=3,
        )
        self.assertEqual(tracker.snapshot()["provenance"], "provider_settled")

        # Strictly higher subsequent observed cost advances normally.
        r4 = tracker.record_usage_update(
            {
                "used": 25000,
                "size": 200000,
                "cost": {
                    "amount": 0.15,
                    "currency": "USD",
                    "settlement": "observed",
                    "provenance": "acp_usage_update",
                },
            },
            sequence=4,
        )
        self.assertTrue(r4.recorded)
        snap4 = tracker.snapshot()
        self.assertEqual(snap4["status"], "observed")
        self.assertEqual(snap4["provenance"], "acp_usage_update")
        self.assertAlmostEqual(snap4["cumulative_amount"], 0.15, places=6)

    def test_live_unsequenced_cost_reconciles_preceding_retained_snapshots_and_detects_post_live_reset(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        # Live unsequenced $0.20 arrives without sequence numbers.
        self.assertIsNotNone(
            proj.project_update(
                {
                    "sessionUpdate": "usage_update",
                    "used": 30000,
                    "size": 200000,
                    "cost": {"amount": 0.20, "currency": "USD"},
                },
                timestamp=t0 + timedelta(seconds=2),
            )
        )

        # Prompt replay includes earlier $0.10, matched $0.20, and genuinely newer $0.25.
        prompt = _prompt_result(
            elapsed_s=5.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 10000,
                        "size": 200000,
                        "cost": {"amount": 0.10, "currency": "USD"},
                    },
                ),
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 30000,
                        "size": 200000,
                        "cost": {"amount": 0.20, "currency": "USD"},
                    },
                ),
                AcpUpdateEvent(
                    sequence=3,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 45000,
                        "size": 200000,
                        "cost": {"amount": 0.25, "currency": "USD"},
                    },
                ),
            ),
        )
        emitted = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=5))
        # Emits only the genuinely new $0.25 usage update + transport_completion.
        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[0]["acp_telemetry"]["activity"]["event_kind"], "usage_update")
        self.assertEqual(emitted[1]["acp_telemetry"]["activity"]["event_kind"], "transport_completion")

        snap = proj.cost_tracker.snapshot()
        self.assertEqual(snap["status"], "observed")
        self.assertAlmostEqual(snap["cumulative_amount"], 0.25, places=6)
        self.assertAlmostEqual(snap["last_delta"], 0.05, places=6)
        self.assertFalse(snap["provider_reset_detected"])
        self.assertEqual(proj.cost_tracker.context_window_snapshot()["used"], 45000)

        # A genuine cost drop AFTER the matched live snapshot STILL flags provider_reset!
        reset_proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        reset_proj.project_update(
            {
                "sessionUpdate": "usage_update",
                "used": 30000,
                "size": 200000,
                "cost": {"amount": 0.20, "currency": "USD"},
            },
            timestamp=t0 + timedelta(seconds=2),
        )
        reset_prompt = _prompt_result(
            elapsed_s=5.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 10000,
                        "size": 200000,
                        "cost": {"amount": 0.10, "currency": "USD"},
                    },
                ),
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 30000,
                        "size": 200000,
                        "cost": {"amount": 0.20, "currency": "USD"},
                    },
                ),
                AcpUpdateEvent(
                    sequence=3,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 35000,
                        "size": 200000,
                        "cost": {"amount": 0.05, "currency": "USD"},
                    },
                ),
            ),
        )
        reset_proj.project_prompt_result(reset_prompt, completed_at=t0 + timedelta(seconds=5))
        reset_snap = reset_proj.cost_tracker.snapshot()
        self.assertTrue(reset_snap["provider_reset_detected"])
        self.assertEqual(reset_snap["status"], "unknown")

    def test_retained_initial_tool_call_recovers_missing_category_on_terminal_and_newer_tool(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)

        # Case 1: Live partial terminal tool_call_update without kind -> falls back to "other";
        # prompt_result replay supplies initial tool_call(kind="execute") -> reclassifies to
        # "execute" while keeping terminal completed status and counts == 1.
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        ev_live_term = proj.project_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-cat-1",
                "status": "completed",
            },
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev_live_term is not None
        self.assertEqual(ev_live_term["acp_telemetry"]["counts"]["tool_category_counts"], {"other": 1})
        self.assertEqual(ev_live_term["acp_telemetry"]["counts"]["tool_calls_completed"], 1)

        prompt = _prompt_result(
            elapsed_s=3.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-cat-1",
                        "kind": "execute",
                        "status": "pending",
                    },
                ),
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-cat-1",
                        "status": "completed",
                    },
                ),
            ),
        )
        emitted = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=3))
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["acp_telemetry"]["activity"]["event_kind"], "transport_completion")
        counts = emitted[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts["tool_category_counts"], {"execute": 1})
        self.assertEqual(counts["tool_calls_started"], 1)
        self.assertEqual(counts["tool_calls_completed"], 1)

        # Case 2: Live newer sequenced non-terminal tool update without kind -> replay supplies
        # older initial tool_call(kind="edit") -> recovers "edit" without regressing status.
        proj2 = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev_live_inprog = proj2.project_update(
            AcpUpdateEvent(
                sequence=5,
                session_id="sess",
                kind="tool_call_update",
                payload={
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-cat-2",
                    "status": "in_progress",
                },
            ),
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev_live_inprog is not None
        self.assertEqual(ev_live_inprog["acp_telemetry"]["counts"]["tool_category_counts"], {"other": 1})

        prompt2 = _prompt_result(
            role="builder",
            elapsed_s=3.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-cat-2",
                        "kind": "edit",
                        "status": "pending",
                    },
                ),
                AcpUpdateEvent(
                    sequence=5,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-cat-2",
                        "status": "in_progress",
                    },
                ),
            ),
        )
        emitted2 = proj2.project_prompt_result(prompt2, completed_at=t0 + timedelta(seconds=3))
        self.assertEqual(len(emitted2), 1)
        counts2 = emitted2[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts2["tool_category_counts"], {"edit": 1})
        self.assertEqual(counts2["tool_calls_started"], 1)
        # Status remained in_progress (not regressed to pending).
        self.assertIsNone(
            proj2.project_update(
                AcpUpdateEvent(
                    sequence=6,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-cat-2",
                        "kind": "edit",
                        "status": "in_progress",
                    },
                ),
                timestamp=t0 + timedelta(seconds=4),
            )
        )

    def test_error_and_validated_failure_telemetry_preserve_reconciliation_required(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        timeout_reconcile = AcpTimeoutError(
            "builder timed out during mutation",
            stage="prompt",
            timeout_s=30.0,
            uncertain_mutation=True,
            reconciliation_required=True,
        )
        transport_reconcile = AcpTransportError(
            "builder disconnected mid-edit",
            uncertain_mutation=True,
            reconciliation_required=True,
        )
        for err in (timeout_reconcile, transport_reconcile):
            with self.subTest(error_code=err.code):
                proj = AcpTelemetryProjector(
                    job_id=JOB_ID,
                    repository=REPO,
                    role="builder",
                    provenance=self._provenance("builder"),
                    started_at=t0,
                )
                ev = proj.project_completion(error=err, timestamp=t0 + timedelta(seconds=5))
                assert ev is not None
                self.assertTrue(proj.reconciliation_required)
                self.assertTrue(ev["acp_telemetry"]["activity"]["reconciliation_required"])
                obs = proj.to_board_run_observation(
                    run_id="acp-err-reconcile",
                    session_id="a" * 32,
                    work_id="work-err-reconcile",
                    worktree_id="sha256:" + ("b" * 64),
                    observed_at=t0 + timedelta(seconds=5),
                )
                self.assertEqual(obs["lifecycle"]["state"], "failed")
                self.assertEqual(obs["lifecycle"]["reason"], "reconcile_dispatch")
                cloud = proj.to_cloud_event(observed_at=t0 + timedelta(seconds=5))
                validate_cloud_event(cloud)
                self.assertTrue(cloud["dimensions"]["reconciliation_required"])

        # Ordinary failure with reconciliation_required=False keeps session_failed / False.
        proj_plain = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev_plain = proj_plain.project_completion(
            error=AcpTransportError("clean disconnect before mutation", reconciliation_required=False),
            timestamp=t0 + timedelta(seconds=3),
        )
        assert ev_plain is not None
        self.assertFalse(proj_plain.reconciliation_required)
        self.assertFalse(ev_plain["acp_telemetry"]["activity"]["reconciliation_required"])
        obs_plain = proj_plain.to_board_run_observation(
            run_id="acp-err-plain",
            session_id="a" * 32,
            work_id="work-err-plain",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=3),
        )
        self.assertEqual(obs_plain["lifecycle"]["reason"], "session_failed")
        self.assertFalse(proj_plain.to_cloud_event()["dimensions"]["reconciliation_required"])

        # Validated non-cancelled failure with reconciliation_required=True also propagates
        # reconcile_dispatch and cloud dimension reconciliation_required=True!
        val_timeout = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            error=timeout_reconcile,
            agent_product="devin",
        )
        self.assertTrue(val_timeout.reconciliation_required)
        proj_val = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev_val = proj_val.project_completion(validated_result=val_timeout, timestamp=t0 + timedelta(seconds=6))
        assert ev_val is not None
        self.assertTrue(proj_val.reconciliation_required)
        self.assertTrue(ev_val["acp_telemetry"]["activity"]["reconciliation_required"])
        obs_val = proj_val.to_board_run_observation(
            run_id="acp-val-reconcile",
            session_id="a" * 32,
            work_id="work-val-reconcile",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=6),
        )
        self.assertEqual(obs_val["lifecycle"]["reason"], "reconcile_dispatch")
        cloud_val = proj_val.to_cloud_event(observed_at=t0 + timedelta(seconds=6))
        validate_cloud_event(cloud_val)
        self.assertTrue(cloud_val["dimensions"]["reconciliation_required"])

    def test_lone_unicode_surrogates_never_crash_telemetry_or_validation(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        surrogate_job = "job-\ud800-surrogate"
        proj = AcpTelemetryProjector(
            job_id=surrogate_job,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        self.assertTrue(proj.telemetry_job_id.startswith("acp-job-"))

        # Distinct lone surrogates in toolCallId produce distinct tool calls without crashing.
        ev_t1 = proj.project_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-\ud800",
                "kind": "read",
                "status": "completed",
                "title": "raw-\ud800",
            },
            timestamp=t0 + timedelta(seconds=1),
        )
        ev_t2 = proj.project_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-\ud801",
                "kind": "execute",
                "status": "completed",
            },
            timestamp=t0 + timedelta(seconds=2),
        )
        ev_usage = proj.project_update(
            {
                "sessionUpdate": "usage_update",
                "used": 5000,
                "size": 100000,
                "cost": {"amount": 0.05, "currency": "USD"},
                "raw_note": "surrogate-\ud800",
            },
            timestamp=t0 + timedelta(seconds=3),
        )
        ev_perm = proj.project_permission_wait(
            tool_category="execute",
            tool_call_id="perm-\ud800",
            timestamp=t0 + timedelta(seconds=4),
        )
        ev_end = proj.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=5))
        for ev in (ev_t1, ev_t2, ev_usage, ev_perm, ev_end):
            self.assertIsNotNone(ev)
        assert ev_end is not None
        self.assertEqual(ev_end["acp_telemetry"]["counts"]["tool_calls_started"], 2)
        self.assertEqual(ev_end["acp_telemetry"]["counts"]["tool_calls_completed"], 2)
        self.assertEqual(ev_end["acp_telemetry"]["counts"]["permission_waits"], 1)

        cloud = proj.to_cloud_event(observed_at=t0 + timedelta(seconds=5))
        validate_cloud_event(cloud)
        self.assertEqual(cloud["dimensions"]["job_id"], proj.telemetry_job_id)

        # Validation fails closed (never raises UnicodeEncodeError) when a payload has surrogates.
        val_surrogate = validate_acp_review_verdict(
            job_id=surrogate_job,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            payload={"schema": "code_mower.acpReviewResult.v1", "summary": "bad-\ud800"},
            agent_product="devin",
        )
        self.assertFalse(val_surrogate.accepted)
        self.assertEqual(val_surrogate.reason, "malformed_result")

    def test_deduplicated_permission_wait_and_validated_pause_preserve_reconciliation_required(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)

        # Case 1: Live permission wait (reconciliation_required=False) followed by
        # deduplicated project_completion(validated_result=...(reconciliation_required=True))
        # MUST keep permission_waits == 1 while flipping reconciliation_required -> True!
        proj_val = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev_wait = proj_val.project_permission_wait(
            tool_category="execute",
            tool_call_id="tc-reconcile-pause",
            reconciliation_required=False,
            timestamp=t0 + timedelta(seconds=1),
        )
        assert ev_wait is not None
        self.assertFalse(proj_val.reconciliation_required)
        self.assertEqual(ev_wait["acp_telemetry"]["counts"]["permission_waits"], 1)

        paused_reconcile = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            error=AcpPermissionPausedError(
                "owner approval required after mutation",
                session_id="sess",
                tool_call={"toolCallId": "tc-reconcile-pause", "kind": "execute"},
                uncertain_mutation=True,
                reconciliation_required=True,
            ),
            agent_product="devin",
        )
        self.assertTrue(paused_reconcile.reconciliation_required)
        self.assertIsNone(
            proj_val.project_completion(
                validated_result=paused_reconcile,
                timestamp=t0 + timedelta(seconds=2),
            )
        )
        self.assertTrue(proj_val.reconciliation_required)
        cloud_val = proj_val.to_cloud_event(observed_at=t0 + timedelta(seconds=2))
        validate_cloud_event(cloud_val)
        self.assertEqual(cloud_val["metrics"]["permission_waits"], 1)
        self.assertTrue(cloud_val["dimensions"]["reconciliation_required"])
        obs_val = proj_val.to_board_run_observation(
            run_id="acp-dedupe-pause-val",
            session_id="a" * 32,
            work_id="work-dedupe-pause-val",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=2),
        )
        self.assertEqual(obs_val["lifecycle"]["state"], "waiting_for_approval")
        self.assertEqual(obs_val["lifecycle"]["reason"], "reconcile_dispatch")

        # Case 2: Duplicate project_permission_wait(..., reconciliation_required=True)
        # MUST keep permission_waits == 1 while preserving reconciliation_required=True!
        proj_dup = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        self.assertIsNotNone(
            proj_dup.project_permission_wait(
                tool_category="execute",
                tool_call_id="tc-dup-rec",
                reconciliation_required=False,
                timestamp=t0 + timedelta(seconds=1),
            )
        )
        self.assertIsNone(
            proj_dup.project_permission_wait(
                tool_category="execute",
                tool_call_id="tc-dup-rec",
                reconciliation_required=True,
                timestamp=t0 + timedelta(seconds=2),
            )
        )
        self.assertTrue(proj_dup.reconciliation_required)
        cloud_dup = proj_dup.to_cloud_event(observed_at=t0 + timedelta(seconds=2))
        validate_cloud_event(cloud_dup)
        self.assertEqual(cloud_dup["metrics"]["permission_waits"], 1)
        self.assertTrue(cloud_dup["dimensions"]["reconciliation_required"])
        obs_dup = proj_dup.to_board_run_observation(
            run_id="acp-dedupe-pause-dup",
            session_id="a" * 32,
            work_id="work-dedupe-pause-dup",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=2),
        )
        self.assertEqual(obs_dup["lifecycle"]["state"], "waiting_for_approval")
        self.assertEqual(obs_dup["lifecycle"]["reason"], "reconcile_dispatch")

    def test_retained_prefix_cost_anomalies_propagate_provider_reset_currency_change_and_invalid_cost(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        live_20_usd = {
            "sessionUpdate": "usage_update",
            "used": 30000,
            "size": 200000,
            "cost": {"amount": 0.20, "currency": "USD"},
        }

        # Case 1: Live unsequenced $0.20 USD -> retained [seq=1 $0.50 USD, seq=2 $0.20 USD]
        # detects provider_reset and marks cost unknown!
        proj_reset = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        proj_reset.project_update(live_20_usd, timestamp=t0 + timedelta(seconds=2))
        prompt_reset = _prompt_result(
            elapsed_s=3.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 20000,
                        "size": 200000,
                        "cost": {"amount": 0.50, "currency": "USD"},
                    },
                ),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="usage_update", payload=live_20_usd),
            ),
        )
        proj_reset.project_prompt_result(prompt_reset, completed_at=t0 + timedelta(seconds=3))
        snap_reset = proj_reset.cost_tracker.snapshot()
        self.assertEqual(snap_reset["status"], "unknown")
        self.assertIsNone(snap_reset["cumulative_amount"])
        self.assertTrue(snap_reset["provider_reset_detected"])
        self.assertIn("provider_reset", snap_reset["anomalies"])
        self.assertNotIn("cost_usd", proj_reset.to_cloud_event()["metrics"])

        # Case 2: Live unsequenced $0.20 USD -> retained [seq=1 $0.10 EUR, seq=2 $0.20 USD]
        # detects currency_changed and marks cost unknown!
        proj_curr = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        proj_curr.project_update(live_20_usd, timestamp=t0 + timedelta(seconds=2))
        prompt_curr = _prompt_result(
            elapsed_s=3.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 10000,
                        "size": 200000,
                        "cost": {"amount": 0.10, "currency": "EUR"},
                    },
                ),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="usage_update", payload=live_20_usd),
            ),
        )
        proj_curr.project_prompt_result(prompt_curr, completed_at=t0 + timedelta(seconds=3))
        snap_curr = proj_curr.cost_tracker.snapshot()
        self.assertEqual(snap_curr["status"], "unknown")
        self.assertIsNone(snap_curr["currency"])
        self.assertIsNone(snap_curr["cumulative_amount"])
        self.assertTrue(snap_curr["currency_changed"])
        self.assertIn("currency_changed", snap_curr["anomalies"])

        # Case 3: Live unsequenced $0.20 USD -> retained [seq=1 malformed cost, seq=2 $0.20 USD]
        # propagates malformed_cost -> unknown!
        proj_bad = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        proj_bad.project_update(live_20_usd, timestamp=t0 + timedelta(seconds=2))
        prompt_bad = _prompt_result(
            elapsed_s=3.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={"sessionUpdate": "usage_update", "cost": "corrupt"},
                ),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="usage_update", payload=live_20_usd),
            ),
        )
        proj_bad.project_prompt_result(prompt_bad, completed_at=t0 + timedelta(seconds=3))
        snap_bad = proj_bad.cost_tracker.snapshot()
        self.assertEqual(snap_bad["status"], "unknown")
        self.assertIn("malformed_cost", snap_bad["anomalies"])

        # Case 4: Live sequenced seq=5 $0.20 USD -> retained [seq=1 $0.50 USD] (without seq=5)
        # detects provider_reset against live total!
        proj_seq = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        proj_seq.project_update(
            AcpUpdateEvent(sequence=5, session_id="sess", kind="usage_update", payload=live_20_usd),
            timestamp=t0 + timedelta(seconds=2),
        )
        prompt_seq = _prompt_result(
            elapsed_s=3.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 10000,
                        "size": 200000,
                        "cost": {"amount": 0.50, "currency": "USD"},
                    },
                ),
            ),
        )
        proj_seq.project_prompt_result(prompt_seq, completed_at=t0 + timedelta(seconds=3))
        snap_seq = proj_seq.cost_tracker.snapshot()
        self.assertEqual(snap_seq["status"], "unknown")
        self.assertTrue(snap_seq["provider_reset_detected"])

    def test_extreme_timestamp_utc_overflow_falls_back_to_unavailable_timing(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        overflow_timestamps: tuple[str | datetime, ...] = (
            "0001-01-01T00:00:00+05:00",
            "9999-12-31T23:59:59-05:00",
            datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=5))),
            datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-5))),
        )
        prompt = _prompt_result(elapsed_s=1.5)
        for bad_ts in overflow_timestamps:
            with self.subTest(bad_ts=str(bad_ts)):
                proj = AcpTelemetryProjector.from_prompt_result(
                    prompt,
                    repository=REPO,
                    started_at=t0,
                    completed_at=bad_ts,
                    clock=lambda: t0 + timedelta(seconds=50),
                )
                emitted = proj.project_prompt_result(prompt)
                self.assertEqual(len(emitted), 1)
                self.assertIsNone(emitted[0]["acp_telemetry"]["latency_ms"])
                self.assertFalse(emitted[0]["acp_telemetry"]["latency_available"])
                self.assertEqual(
                    proj.to_board_measurements()["elapsed_seconds"]["coverage"],
                    "unavailable",
                )
                cloud = proj.to_cloud_event()
                validate_cloud_event(cloud)
                self.assertNotIn("wall_seconds", cloud["metrics"])
                self.assertFalse(cloud["dimensions"]["timing_available"])

                # Also verify direct __init__(started_at=overflow_dt) never raises OverflowError.
                proj_start = AcpTelemetryProjector(
                    job_id=JOB_ID,
                    repository=REPO,
                    role="reviewer",
                    provenance=self._provenance("reviewer"),
                    started_at=bad_ts if isinstance(bad_ts, datetime) else None,
                    clock=lambda: t0,
                )
                ev = proj_start.project_completion(stop_reason="end_turn", timestamp=bad_ts)
                assert ev is not None
                self.assertIsNone(ev["acp_telemetry"]["latency_ms"])

    def test_truncated_updates_omit_non_settled_cost_usd_but_preserve_settled_or_untruncated(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=4)

        # Case 1: Truncated/dropped updates with non-settled "observed" $0.10 USD ->
        # to_cloud_event() MUST omit metrics["cost_usd"] and set cost_status="unknown",
        # and to_board_measurements() MUST report cost_usd unavailable!
        trunc_observed_prompt = _prompt_result(
            elapsed_s=4.0,
            updates_truncated=True,
            dropped_updates=5,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 12000,
                        "size": 200000,
                        "cost": {
                            "amount": 0.10,
                            "currency": "USD",
                            "scope": "run",
                            "settlement": "observed",
                        },
                    },
                ),
            ),
        )
        proj_trunc = AcpTelemetryProjector.from_prompt_result(
            trunc_observed_prompt,
            repository=REPO,
            started_at=t0,
            completed_at=t1,
        )
        proj_trunc.project_prompt_result(trunc_observed_prompt)
        cloud_trunc = proj_trunc.to_cloud_event()
        validate_cloud_event(cloud_trunc)
        self.assertNotIn("cost_usd", cloud_trunc["metrics"])
        self.assertEqual(cloud_trunc["dimensions"]["cost_status"], "unknown")
        self.assertTrue(cloud_trunc["dimensions"]["updates_truncated"])
        self.assertEqual(cloud_trunc["metrics"]["dropped_updates_reported"], 5)

        meas_trunc = proj_trunc.to_board_measurements()
        self.assertIsNone(meas_trunc["cost_usd"]["value"])
        self.assertEqual(meas_trunc["cost_usd"]["coverage"], "unavailable")

        # Case 2: Truncated/dropped updates WITH authoritative settled (provider_settled)
        # final cost still exports cost_usd cleanly!
        trunc_settled_prompt = _prompt_result(
            elapsed_s=4.0,
            updates_truncated=True,
            dropped_updates=5,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 24000,
                        "size": 200000,
                        "cost": {
                            "amount": 0.42,
                            "currency": "USD",
                            "scope": "run",
                            "settlement": "settled",
                            "provenance": "provider_settled",
                        },
                    },
                ),
            ),
        )
        proj_settled = AcpTelemetryProjector.from_prompt_result(
            trunc_settled_prompt,
            repository=REPO,
            started_at=t0,
            completed_at=t1,
        )
        proj_settled.project_prompt_result(trunc_settled_prompt)
        cloud_settled = proj_settled.to_cloud_event()
        validate_cloud_event(cloud_settled)
        self.assertAlmostEqual(cloud_settled["metrics"]["cost_usd"], 0.42, places=6)
        self.assertEqual(cloud_settled["dimensions"]["cost_status"], "settled")
        self.assertEqual(cloud_settled["dimensions"]["cost_provenance"], "provider_settled")
        meas_settled = proj_settled.to_board_measurements()
        self.assertAlmostEqual(meas_settled["cost_usd"]["value"], 0.42, places=6)
        self.assertEqual(meas_settled["cost_usd"]["coverage"], "complete")

        # Case 3: Untruncated stream with observed $0.10 USD still exports cost_usd normally.
        clean_prompt = _prompt_result(
            elapsed_s=4.0,
            updates_truncated=False,
            dropped_updates=0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 12000,
                        "size": 200000,
                        "cost": {
                            "amount": 0.10,
                            "currency": "USD",
                            "scope": "run",
                            "settlement": "observed",
                        },
                    },
                ),
            ),
        )
        proj_clean = AcpTelemetryProjector.from_prompt_result(
            clean_prompt,
            repository=REPO,
            started_at=t0,
            completed_at=t1,
        )
        proj_clean.project_prompt_result(clean_prompt)
        cloud_clean = proj_clean.to_cloud_event()
        validate_cloud_event(cloud_clean)
        self.assertAlmostEqual(cloud_clean["metrics"]["cost_usd"], 0.10, places=6)
        self.assertEqual(cloud_clean["dimensions"]["cost_status"], "observed")
        meas_clean = proj_clean.to_board_measurements()
        self.assertAlmostEqual(meas_clean["cost_usd"]["value"], 0.10, places=6)
        self.assertEqual(meas_clean["cost_usd"]["coverage"], "partial")

    def test_sub_micro_cumulative_cost_decrease_triggers_provider_reset_before_rounding(
        self,
    ) -> None:
        # Keyed sub-micro decrease 0.1000004 -> 0.1000001 MUST flag provider_reset!
        tracker_keyed = AcpCostTracker(default_scope="run")
        r1 = tracker_keyed.record_usage_update(
            {"cost": {"amount": "0.1000004", "currency": "USD"}},
            sequence=1,
        )
        self.assertTrue(r1.recorded)
        r2 = tracker_keyed.record_usage_update(
            {"cost": {"amount": "0.1000001", "currency": "USD"}},
            sequence=2,
        )
        self.assertFalse(r2.recorded)
        self.assertFalse(r2.deduplicated)
        self.assertEqual(r2.anomaly, "provider_reset")
        snap_keyed = tracker_keyed.snapshot()
        self.assertEqual(snap_keyed["status"], "unknown")
        self.assertIsNone(snap_keyed["cumulative_amount"])
        self.assertTrue(snap_keyed["provider_reset_detected"])

        # Unkeyed sub-micro decrease 0.1000004 -> 0.1000001 MUST NOT collide in digest or
        # round to equal — it MUST also flag provider_reset!
        tracker_unkeyed = AcpCostTracker(default_scope="run")
        tracker_unkeyed.record_usage_update({"cost": {"amount": "0.1000004", "currency": "USD"}})
        r_drop = tracker_unkeyed.record_usage_update(
            {"cost": {"amount": "0.1000001", "currency": "USD"}}
        )
        self.assertFalse(r_drop.recorded)
        self.assertFalse(r_drop.deduplicated)
        self.assertEqual(r_drop.anomaly, "provider_reset")
        self.assertTrue(tracker_unkeyed.snapshot()["provider_reset_detected"])

        # Genuine sub-micro increase 0.1000001 -> 0.1000004 succeeds monotonically, and
        # final monetary output is rounded to 6 decimal places only in snapshot().
        tracker_up = AcpCostTracker(default_scope="run")
        tracker_up.record_usage_update({"cost": {"amount": "0.1000001", "currency": "USD"}}, sequence=1)
        r_up = tracker_up.record_usage_update(
            {"cost": {"amount": "0.1000004", "currency": "USD"}},
            sequence=2,
        )
        self.assertTrue(r_up.recorded)
        self.assertEqual(r_up.delta, Decimal("0.0000003"))
        self.assertEqual(tracker_up.snapshot()["status"], "observed")
        self.assertAlmostEqual(tracker_up.snapshot()["cumulative_amount"], 0.100000, places=6)

    def test_validated_non_success_outcome_refines_transport_stop_without_double_counting(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        for stop_reason in ("max_tokens", "max_turn_requests"):
            with self.subTest(stop_reason=stop_reason):
                prompt = _prompt_result(stop_reason=stop_reason, elapsed_s=3.0)
                val_incomplete = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=prompt,
                    observed_head_sha=BASE_SHA,
                    changed_files=["src/app.py"],
                    excluded_contributors=["codex"],
                )
                self.assertFalse(val_incomplete.accepted)
                self.assertEqual(val_incomplete.outcome, "incomplete")

                proj = AcpTelemetryProjector.from_prompt_result(
                    prompt,
                    repository=REPO,
                    started_at=t0,
                    completed_at=t0 + timedelta(seconds=3),
                )
                emitted = proj.project_prompt_result(prompt)
                self.assertEqual(len(emitted), 1)
                self.assertEqual(emitted[0]["acp_telemetry"]["phase"], "failed")
                self.assertEqual(emitted[0]["acp_telemetry"]["counts"]["completions"], 0)
                event_count_before = len(proj.events)

                # First project_completion(validated_result=...) refines the cloud outcome to
                # "incomplete" without emitting a duplicate completion event or inflating duration!
                self.assertIsNone(
                    proj.project_completion(
                        validated_result=val_incomplete,
                        timestamp=t0 + timedelta(seconds=45),
                    )
                )
                self.assertEqual(len(proj.events), event_count_before)
                cloud = proj.to_cloud_event()
                validate_cloud_event(cloud)
                self.assertEqual(cloud["status"], "incomplete")
                self.assertAlmostEqual(cloud["metrics"]["wall_seconds"], 3.0, places=3)
                self.assertFalse(cloud["dimensions"]["validated"])

                # Second duplicate project_completion(validated_result=...) is a strict no-op!
                val_other = validate_acp_review_verdict(
                    job_id=JOB_ID,
                    repository=REPO,
                    expected_head_sha=BASE_SHA,
                    prompt_result=_prompt_result(stop_reason="refusal"),
                    observed_head_sha=BASE_SHA,
                    changed_files=["src/app.py"],
                    excluded_contributors=["codex"],
                )
                self.assertIsNone(
                    proj.project_completion(
                        validated_result=val_other,
                        timestamp=t0 + timedelta(seconds=60),
                    )
                )
                self.assertEqual(proj.to_cloud_event()["status"], "incomplete")
                self.assertEqual(len(proj.events), event_count_before)

        # Direct to_cloud_event(validated_result=...) after max_tokens also reports "incomplete",
        # while an unmeasured transport stop keeps timing unavailable even after refinement.
        prompt_unmeasured = _prompt_result(stop_reason="max_tokens", elapsed_s=3.0)
        val_inc = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt_unmeasured,
        )
        proj_unm = AcpTelemetryProjector.from_prompt_result(
            prompt_unmeasured,
            repository=REPO,
            started_at=t0,
            completed_at="not-a-timestamp",
        )
        proj_unm.project_prompt_result(prompt_unmeasured)
        cloud_direct = proj_unm.to_cloud_event(validated_result=val_inc)
        validate_cloud_event(cloud_direct)
        self.assertEqual(cloud_direct["status"], "incomplete")
        self.assertNotIn("wall_seconds", cloud_direct["metrics"])
        self.assertFalse(cloud_direct["dimensions"]["timing_available"])

        proj_unm.project_completion(validated_result=val_inc, timestamp=t0 + timedelta(seconds=50))
        cloud_after = proj_unm.to_cloud_event()
        self.assertEqual(cloud_after["status"], "incomplete")
        self.assertNotIn("wall_seconds", cloud_after["metrics"])
        self.assertFalse(cloud_after["dimensions"]["timing_available"])

    def test_provider_provenance_free_form_text_is_sanitized_in_telemetry_while_valid_tokens_pass(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        prose_prov = AcpProvenance(
            role="reviewer",
            agent_product="codex",
            agent_name="Codex Agent running secret user prompt",
            agent_version="v1.2.3 (internal build note)",
            model_id="gpt-5.4 with extra prose",
            adapter_name="https://evil.example/adapter",
            adapter_version="bad version text",
            transport="acp",
            transport_wire="custom_unapproved_wire",
            protocol_version=1,
        )
        proj_prose = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=prose_prov,
            started_at=t0,
        )
        ev = proj_prose.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=2))
        assert ev is not None
        emitted_prov = ev["acp_telemetry"]["provenance"]
        self.assertEqual(emitted_prov["agent_product"], "codex")
        self.assertEqual(emitted_prov["agent_name"], "unknown")
        self.assertEqual(emitted_prov["agent_version"], "unknown")
        self.assertEqual(emitted_prov["model_id"], "unknown")
        self.assertEqual(emitted_prov["adapter_name"], "unknown")
        self.assertEqual(emitted_prov["adapter_version"], "unknown")
        self.assertEqual(emitted_prov["transport"], "acp")
        self.assertEqual(emitted_prov["transport_wire"], "unknown")

        obs = proj_prose.to_board_run_observation(
            run_id="acp-prov-sanitize",
            session_id="a" * 32,
            work_id="work-prov-sanitize",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=2),
        )
        cloud = proj_prose.to_cloud_event(observed_at=t0 + timedelta(seconds=2))
        validate_cloud_event(cloud)
        self.assertEqual(cloud["provider"], "codex")
        self.assertEqual(cloud["dimensions"]["adapter_version"], "unknown")
        self.assertEqual(cloud["tool"]["model"], "")
        self.assertEqual(cloud["tool"]["tool_name"], "unknown")

        bundle = json.dumps({"event": ev, "obs": obs, "cloud": cloud}, sort_keys=True)
        for leak in (
            "secret user prompt",
            "internal build note",
            "extra prose",
            "evil.example",
            "bad version text",
            "custom_unapproved_wire",
        ):
            self.assertNotIn(leak, bundle)

        # Valid compact identifier/version/model tokens pass through cleanly.
        clean_prov = AcpProvenance(
            role="reviewer",
            agent_product="codex",
            agent_name="codex-acp",
            agent_version="1.2.3",
            model_id="gpt-5.4",
            adapter_name="code-mower-acp",
            adapter_version=__version__,
            transport="acp",
            transport_wire="acp_stdio",
            protocol_version=1,
        )
        proj_clean = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=clean_prov,
            started_at=t0,
        )
        ev_clean = proj_clean.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=2))
        assert ev_clean is not None
        cp = ev_clean["acp_telemetry"]["provenance"]
        self.assertEqual(cp["agent_name"], "codex-acp")
        self.assertEqual(cp["agent_version"], "1.2.3")
        self.assertEqual(cp["model_id"], "gpt-5.4")
        self.assertEqual(cp["adapter_name"], "code-mower-acp")
        self.assertEqual(cp["adapter_version"], __version__)
        self.assertEqual(cp["transport_wire"], "acp_stdio")
        cloud_clean = proj_clean.to_cloud_event(observed_at=t0 + timedelta(seconds=2))
        validate_cloud_event(cloud_clean)
        self.assertEqual(cloud_clean["tool"]["tool_name"], "codex-acp")
        self.assertEqual(cloud_clean["tool"]["model"], "gpt-5.4")
        self.assertEqual(cloud_clean["dimensions"]["adapter_version"], __version__)

    def test_recurring_live_unsequenced_notifications_refresh_heartbeat_without_double_counting(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        usage_payload = {
            "sessionUpdate": "usage_update",
            "used": 15000,
            "size": 200000,
            "cost": {"amount": 0.10, "currency": "USD"},
        }
        plan_payload = {
            "sessionUpdate": "plan",
            "entries": [{"content": "Inspect diff", "status": "in_progress"}],
        }

        self.assertIsNotNone(proj.project_update(usage_payload, timestamp=t0 + timedelta(seconds=10)))
        self.assertEqual(proj.last_event_at, t0 + timedelta(seconds=10))

        # Identical recurring live unsequenced usage snapshot refreshes heartbeat at t0+40s
        # without double-counting cost or updates_observed!
        self.assertIsNone(proj.project_update(usage_payload, timestamp=t0 + timedelta(seconds=40)))
        self.assertEqual(proj.last_event_at, t0 + timedelta(seconds=40))
        self.assertAlmostEqual(proj.cost_tracker.snapshot()["cumulative_amount"], 0.10, places=6)
        self.assertEqual(proj.cost_tracker.snapshot()["updates_observed"], 1)

        # Identical recurring live unsequenced plan notification refreshes heartbeat at t0+70s
        # without double-counting plan_updates!
        self.assertIsNotNone(proj.project_update(plan_payload, timestamp=t0 + timedelta(seconds=50)))
        self.assertIsNone(proj.project_update(plan_payload, timestamp=t0 + timedelta(seconds=70)))
        self.assertEqual(proj.last_event_at, t0 + timedelta(seconds=70))

        obs = proj.to_board_run_observation(
            run_id="acp-live-hb",
            session_id="a" * 32,
            work_id="work-live-hb",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=75),
        )
        self.assertEqual(obs["heartbeat_at"], "2026-12-08T10:01:10Z")

        # Subsequent prompt_result replay MUST NOT advance live heartbeat or double-count!
        prompt = _prompt_result(
            elapsed_s=70.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="usage_update", payload=usage_payload),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="usage_update", payload=usage_payload),
                AcpUpdateEvent(sequence=3, session_id="sess", kind="plan", payload=plan_payload),
                AcpUpdateEvent(sequence=4, session_id="sess", kind="plan", payload=plan_payload),
            ),
        )
        emitted = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=70))
        self.assertEqual(len(emitted), 1)
        self.assertEqual(proj.last_event_at, t0 + timedelta(seconds=70))
        self.assertEqual(emitted[0]["acp_telemetry"]["counts"]["plan_updates"], 1)
        self.assertEqual(proj.cost_tracker.snapshot()["updates_observed"], 1)

    def test_explicit_provenance_overrides_succeed_end_to_end_while_underlying_conflicts_fail_closed(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=5)
        bld_payload = _valid_builder_payload()
        prompt = _prompt_result(
            role="builder",
            agent_id="acp-bridge",
            model_id="unknown",
            adapter_version=__version__,
            elapsed_s=5.0,
            output_text=json.dumps(bld_payload),
        )
        validated = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt,
            observed_head_sha=NEW_SHA,
            agent_product="codex",
            model_id="gpt-5.4",
            adapter_version="1.2.3",
        )
        self.assertTrue(validated.accepted)
        self.assertTrue(validated.delivered)

        projector = AcpTelemetryProjector.from_prompt_result(
            prompt,
            repository=REPO,
            started_at=t0,
            completed_at=t1,
            agent_product="codex",
            model_id="gpt-5.4",
            adapter_version="1.2.3",
        )
        emitted_prompt = projector.project_prompt_result(prompt)
        self.assertEqual(len(emitted_prompt), 1)
        ev_comp = projector.project_completion(validated_result=validated, timestamp=t1)
        assert ev_comp is not None
        self.assertEqual(ev_comp["acp_telemetry"]["provenance"]["agent_product"], "codex")
        self.assertEqual(ev_comp["acp_telemetry"]["provenance"]["model_id"], "gpt-5.4")
        self.assertEqual(ev_comp["acp_telemetry"]["provenance"]["adapter_version"], "1.2.3")

        cloud = projector.to_cloud_event(observed_at=t1)
        validate_cloud_event(cloud)
        self.assertEqual(cloud["provider"], "codex")
        self.assertEqual(cloud["tool"]["model"], "gpt-5.4")
        self.assertEqual(cloud["dimensions"]["adapter_version"], "1.2.3")
        self.assertEqual(cloud["status"], "delivered")

        # Conflicting underlying prompt_result (different agent_id/agent_name/agent_version)
        # or conflicting validated_result override STILL fails closed with ValueError!
        other_prompt = _prompt_result(
            role="builder",
            agent_id="claude-bridge",
            model_id="claude-sonnet-4",
            adapter_version=__version__,
            output_text=json.dumps(bld_payload),
        )
        with self.assertRaises(ValueError):
            projector.project_prompt_result(other_prompt)

        other_validated = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=prompt,
            observed_head_sha=NEW_SHA,
            agent_product="codex",
            model_id="gpt-5.4-mini",
            adapter_version="1.2.3",
        )
        with self.assertRaises(ValueError):
            projector.to_cloud_event(validated_result=other_validated, observed_at=t1)

    def test_polling_idle_projector_keeps_initial_heartbeat_anchored_at_started_at(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=30)
        t2 = t0 + timedelta(seconds=120)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        obs1 = proj.to_board_run_observation(
            run_id="acp-idle-1",
            session_id="a" * 32,
            work_id="work-idle",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t1,
        )
        obs2 = proj.to_board_run_observation(
            run_id="acp-idle-1",
            session_id="a" * 32,
            work_id="work-idle",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t2,
        )
        self.assertEqual(obs1["observed_at"], "2026-12-08T10:00:30Z")
        self.assertEqual(obs2["observed_at"], "2026-12-08T10:02:00Z")
        self.assertEqual(obs1["heartbeat_at"], "2026-12-08T10:00:00Z")
        self.assertEqual(obs2["heartbeat_at"], "2026-12-08T10:00:00Z")
        self.assertIsNone(obs1["event_at"])
        self.assertIsNone(obs2["event_at"])

    def test_nested_params_notification_id_and_timestamp_deduplicate_repeated_chunks(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
        )
        msg_envelope = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "notification_id": "nested-msg-1",
                "timestamp": "2026-12-08T10:00:05Z",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "hello"},
                },
            },
        }
        thought_envelope = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "notificationId": "nested-thought-1",
                "timestamp": "2026-12-08T10:00:08Z",
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "thinking"},
                },
            },
        }
        # First delivery of each nested envelope is counted once; repeated delivery is deduplicated!
        proj.project_update(msg_envelope)
        proj.project_update(msg_envelope)
        proj.project_update(thought_envelope)
        proj.project_update(thought_envelope)

        self.assertEqual(proj.last_event_at, t0 + timedelta(seconds=8))
        ev_end = proj.project_completion(stop_reason="end_turn", timestamp=t0 + timedelta(seconds=10))
        assert ev_end is not None
        counts = ev_end["acp_telemetry"]["counts"]
        self.assertEqual(counts["message_chunks_discarded"], 1)
        self.assertEqual(counts["thought_chunks_discarded"], 1)
        self.assertEqual(counts["updates_deduplicated"], 2)

    def test_reconciling_retained_prefix_promotes_missed_settled_cost_metadata(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=5)
        observed_10 = {
            "sessionUpdate": "usage_update",
            "used": 22000,
            "size": 200000,
            "cost": {
                "amount": 0.10,
                "currency": "USD",
                "scope": "run",
                "settlement": "observed",
                "provenance": "acp_usage_update",
            },
        }
        settled_10 = {
            "sessionUpdate": "usage_update",
            "used": 20000,
            "size": 200000,
            "cost": {
                "amount": 0.10,
                "currency": "USD",
                "scope": "run",
                "settlement": "settled",
                "provenance": "provider_settled",
            },
        }
        for truncated in (False, True):
            with self.subTest(updates_truncated=truncated):
                proj = AcpTelemetryProjector(
                    job_id=JOB_ID,
                    repository=REPO,
                    role="reviewer",
                    provenance=self._provenance("reviewer"),
                    started_at=t0,
                    cost_scope="run",
                )
                # Live stream missed the settled notification and only saw observed($0.10).
                self.assertIsNotNone(proj.project_update(observed_10, timestamp=t0 + timedelta(seconds=3)))
                self.assertEqual(proj.cost_tracker.snapshot()["status"], "observed")
                self.assertEqual(proj.cost_tracker.snapshot()["provenance"], "acp_usage_update")

                # Prompt replay supplies [settled($0.10, provider_settled), observed($0.10)]
                # -> MUST promote status="settled" & provenance="provider_settled" and export
                # complete settled cost_usd (even when updates_truncated=True)!
                prompt = _prompt_result(
                    elapsed_s=5.0,
                    updates_truncated=truncated,
                    dropped_updates=3 if truncated else 0,
                    updates=(
                        AcpUpdateEvent(sequence=1, session_id="sess", kind="usage_update", payload=settled_10),
                        AcpUpdateEvent(sequence=2, session_id="sess", kind="usage_update", payload=observed_10),
                    ),
                )
                proj.project_prompt_result(prompt, completed_at=t1)
                snap = proj.cost_tracker.snapshot()
                self.assertEqual(snap["status"], "settled")
                self.assertEqual(snap["settlement"], "settled")
                self.assertEqual(snap["provenance"], "provider_settled")
                self.assertAlmostEqual(snap["cumulative_amount"], 0.10, places=6)

                cloud = proj.to_cloud_event(observed_at=t1)
                validate_cloud_event(cloud)
                self.assertAlmostEqual(cloud["metrics"]["cost_usd"], 0.10, places=6)
                self.assertEqual(cloud["dimensions"]["cost_status"], "settled")
                self.assertEqual(cloud["dimensions"]["cost_provenance"], "provider_settled")

                meas = proj.to_board_measurements(observed_at=t1)
                self.assertAlmostEqual(meas["cost_usd"]["value"], 0.10, places=6)
                self.assertEqual(meas["cost_usd"]["coverage"], "complete")

    def test_unseen_earlier_plan_update_counted_during_replay_without_regressing_stage(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        # Live telemetry misses plan(seq=1), receives plan(seq=3), then tool execute(seq=4)
        # advancing reported_stage to "testing".
        self.assertIsNotNone(
            proj.project_update(
                AcpUpdateEvent(
                    sequence=3,
                    session_id="sess",
                    kind="plan",
                    payload={"sessionUpdate": "plan", "entries": [{"content": "Later plan", "status": "in_progress"}]},
                ),
                timestamp=t0 + timedelta(seconds=3),
            )
        )
        ev_tool = proj.project_update(
            AcpUpdateEvent(
                sequence=4,
                session_id="sess",
                kind="tool_call",
                payload={"sessionUpdate": "tool_call", "toolCallId": "tc-test", "kind": "execute", "status": "in_progress"},
            ),
            timestamp=t0 + timedelta(seconds=4),
        )
        assert ev_tool is not None
        self.assertEqual(ev_tool["acp_telemetry"]["reported_stage"], "testing")

        # Prompt replay supplies [plan(seq=1), plan(seq=3), tool_call(seq=4)]:
        # - plan(seq=1) is unseen -> plan_updates becomes 2 (NOT updates_deduplicated!)
        # - plan(seq=3) and tool_call(seq=4) are duplicates -> updates_deduplicated == 2
        # - reported_stage stays "testing" (NOT regressed back to "planning")!
        prompt = _prompt_result(
            role="builder",
            elapsed_s=5.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="plan",
                    payload={"sessionUpdate": "plan", "entries": [{"content": "Initial plan", "status": "pending"}]},
                ),
                AcpUpdateEvent(
                    sequence=3,
                    session_id="sess",
                    kind="plan",
                    payload={"sessionUpdate": "plan", "entries": [{"content": "Later plan", "status": "in_progress"}]},
                ),
                AcpUpdateEvent(
                    sequence=4,
                    session_id="sess",
                    kind="tool_call",
                    payload={"sessionUpdate": "tool_call", "toolCallId": "tc-test", "kind": "execute", "status": "in_progress"},
                ),
            ),
        )
        emitted = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=5))
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["acp_telemetry"]["reported_stage"], "testing")
        counts = emitted[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts["plan_updates"], 2)
        self.assertEqual(counts["updates_deduplicated"], 2)

        # Second replay is 100% deduplicated (plan_updates stays 2).
        self.assertEqual(proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=5)), ())
        self.assertEqual(proj._plan_updates, 2)

    def test_historical_plan_before_live_sequenced_or_unsequenced_tool_preserves_reported_stage(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        tool_payload = {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-exec-stage",
            "kind": "execute",
            "status": "in_progress",
        }
        plan_payload = {
            "sessionUpdate": "plan",
            "entries": [{"content": "Initial plan", "status": "pending"}],
        }
        prompt = _prompt_result(
            role="builder",
            elapsed_s=4.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="plan", payload=plan_payload),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="tool_call", payload=tool_payload),
            ),
        )

        # Case 1: Live sequenced tool_call(seq=2, execute) -> replay [plan(seq=1), tool_call(seq=2)]
        # counts plan_updates == 1 while preserving reported_stage == "testing"!
        proj_seq = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev_live_seq = proj_seq.project_update(
            AcpUpdateEvent(sequence=2, session_id="sess", kind="tool_call", payload=tool_payload),
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev_live_seq is not None
        self.assertEqual(ev_live_seq["acp_telemetry"]["reported_stage"], "testing")
        emitted_seq = proj_seq.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=4))
        self.assertEqual(len(emitted_seq), 1)
        self.assertEqual(emitted_seq[0]["acp_telemetry"]["reported_stage"], "testing")
        self.assertEqual(emitted_seq[0]["acp_telemetry"]["counts"]["plan_updates"], 1)

        # Case 2: Live unsequenced tool_call(execute) -> replay [plan(seq=1), tool_call(seq=2)]
        # counts plan_updates == 1 while preserving reported_stage == "testing"!
        proj_unseq = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev_live_unseq = proj_unseq.project_update(tool_payload, timestamp=t0 + timedelta(seconds=2))
        assert ev_live_unseq is not None
        self.assertEqual(ev_live_unseq["acp_telemetry"]["reported_stage"], "testing")
        emitted_unseq = proj_unseq.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=4))
        self.assertEqual(len(emitted_unseq), 1)
        self.assertEqual(emitted_unseq[0]["acp_telemetry"]["reported_stage"], "testing")
        self.assertEqual(emitted_unseq[0]["acp_telemetry"]["counts"]["plan_updates"], 1)

        # Case 3: Live unsequenced completed tool_call -> replay [plan(seq=1), tool_call(seq=2, pending)]
        # (different status digest, same toolCallId already terminal) still suppresses stale plan stage!
        proj_term = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        ev_live_term = proj_term.project_update(
            {**tool_payload, "status": "completed"},
            timestamp=t0 + timedelta(seconds=2),
        )
        assert ev_live_term is not None
        self.assertEqual(ev_live_term["acp_telemetry"]["reported_stage"], "testing")
        prompt_earlier_status = _prompt_result(
            role="builder",
            elapsed_s=4.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="plan", payload=plan_payload),
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="tool_call",
                    payload={**tool_payload, "status": "pending"},
                ),
            ),
        )
        emitted_term = proj_term.project_prompt_result(
            prompt_earlier_status,
            completed_at=t0 + timedelta(seconds=4),
        )
        self.assertEqual(len(emitted_term), 1)
        self.assertEqual(emitted_term[0]["acp_telemetry"]["reported_stage"], "testing")
        self.assertEqual(emitted_term[0]["acp_telemetry"]["counts"]["plan_updates"], 1)

        # Case 4: Genuinely newer plan AFTER live tool_call(seq=1) still advances stage to "planning"
        # even if followed by a redundant in_progress update(seq=3) on the same toolCallId!
        proj_newer = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
        )
        proj_newer.project_update(
            AcpUpdateEvent(sequence=1, session_id="sess", kind="tool_call", payload=tool_payload),
            timestamp=t0 + timedelta(seconds=1),
        )
        prompt_newer = _prompt_result(
            role="builder",
            elapsed_s=4.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="tool_call", payload=tool_payload),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="plan", payload=plan_payload),
                AcpUpdateEvent(
                    sequence=3,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={**tool_payload, "sessionUpdate": "tool_call_update"},
                ),
            ),
        )
        emitted_newer = proj_newer.project_prompt_result(
            prompt_newer,
            completed_at=t0 + timedelta(seconds=4),
        )
        self.assertEqual(emitted_newer[-1]["acp_telemetry"]["reported_stage"], "planning")
        self.assertEqual(emitted_newer[-1]["acp_telemetry"]["counts"]["plan_updates"], 1)

    def test_live_projector_adopts_bound_pr_number_from_prompt_result_and_rejects_conflicts(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            pr_number=None,
        )
        self.assertIsNone(proj.pr_number)

        base_prompt = _prompt_result(role="reviewer", elapsed_s=2.0)
        prompt_pr42 = AcpPromptResult(
            session_id="sess-pr42",
            stop_reason=base_prompt.stop_reason,
            output_text=base_prompt.output_text,
            updates=base_prompt.updates,
            dropped_updates=base_prompt.dropped_updates,
            permission_events=base_prompt.permission_events,
            negotiated=base_prompt.negotiated,
            binding_summary={
                **base_prompt.binding_summary,
                "repository": REPO,
                "pr_number": 42,
            },
            provenance=base_prompt.provenance,
            elapsed_s=2.0,
            stderr_excerpt="",
            stderr_truncated=False,
        )
        proj.project_prompt_result(prompt_pr42, completed_at=t0 + timedelta(seconds=2))
        self.assertEqual(proj.pr_number, 42)

        cloud = proj.to_cloud_event(observed_at=t0 + timedelta(seconds=2))
        self.assertEqual(cloud["dimensions"]["pr_number"], 42)

        # Caller-supplied conflicting pr_number in to_cloud_event() fails closed.
        with self.assertRaises(ValueError):
            proj.to_cloud_event(observed_at=t0 + timedelta(seconds=2), pr_number=99)

        # Subsequent prompt_result with conflicting pr_number fails closed.
        prompt_pr99 = AcpPromptResult(
            session_id="sess-pr99",
            stop_reason=base_prompt.stop_reason,
            output_text=base_prompt.output_text,
            updates=base_prompt.updates,
            dropped_updates=base_prompt.dropped_updates,
            permission_events=base_prompt.permission_events,
            negotiated=base_prompt.negotiated,
            binding_summary={
                **base_prompt.binding_summary,
                "repository": REPO,
                "pr_number": 99,
            },
            provenance=base_prompt.provenance,
            elapsed_s=2.0,
            stderr_excerpt="",
            stderr_truncated=False,
        )
        with self.assertRaises(ValueError):
            proj.project_prompt_result(prompt_pr99, completed_at=t0 + timedelta(seconds=3))

        # from_prompt_result with conflicting explicit pr_number fails closed.
        with self.assertRaises(ValueError):
            AcpTelemetryProjector.from_prompt_result(
                prompt_pr42,
                repository=REPO,
                pr_number=99,
            )

        # Unbound live projector rejects prompt_result(pr=42) paired with validated_result(pr=99).
        proj_mismatch = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            pr_number=None,
        )
        validated_pr99 = validate_acp_review_verdict(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            pr_number=99,
            prompt_result=prompt_pr99,
            payload=_valid_review_payload(verdict="PASS"),
            observed_head_sha=BASE_SHA,
            changed_files=["src/app.py"],
            excluded_contributors=["codex"],
        )
        with self.assertRaises(ValueError):
            proj_mismatch.project_prompt_result(
                prompt_pr42,
                validated_result=validated_pr99,
                completed_at=t0 + timedelta(seconds=2),
            )
        self.assertIsNone(proj_mismatch.pr_number)

    def test_superseded_usage_prefix_preserves_missed_observation_and_missing_cost_counts(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        u1_payload = {
            "sessionUpdate": "usage_update",
            "used": 10000,
            "size": 200000,
            "cost": {"amount": 0.10, "currency": "USD"},
        }
        u2_missing_payload = {
            "sessionUpdate": "usage_update",
            "used": 20000,
            "size": 200000,
        }
        u3_payload = {
            "sessionUpdate": "usage_update",
            "used": 30000,
            "size": 200000,
            "cost": {"amount": 0.20, "currency": "USD"},
        }

        # Case 1: Live seq=3 ($0.20) followed by replay [seq=1 ($0.10), seq=2 (missing), seq=3 ($0.20)].
        proj_seq = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        ev_live = proj_seq.project_update(
            AcpUpdateEvent(sequence=3, session_id="sess", kind="usage_update", payload=dict(u3_payload)),
            timestamp=t0 + timedelta(seconds=3),
        )
        assert ev_live is not None
        self.assertEqual(proj_seq.cost_tracker.snapshot()["updates_observed"], 1)

        prompt_seq = _prompt_result(
            elapsed_s=5.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="usage_update", payload=dict(u1_payload)),
                AcpUpdateEvent(
                    sequence=2,
                    session_id="sess",
                    kind="usage_update",
                    payload=dict(u2_missing_payload),
                ),
                AcpUpdateEvent(sequence=3, session_id="sess", kind="usage_update", payload=dict(u3_payload)),
            ),
        )
        emitted_seq = proj_seq.project_prompt_result(prompt_seq, completed_at=t0 + timedelta(seconds=5))
        self.assertEqual(len(emitted_seq), 1)
        snap_seq = proj_seq.cost_tracker.snapshot()
        self.assertEqual(snap_seq["updates_observed"], 2)
        self.assertEqual(snap_seq["missing_cost_updates"], 1)
        self.assertAlmostEqual(snap_seq["cumulative_amount"], 0.20, places=6)
        self.assertFalse(snap_seq["provider_reset_detected"])
        self.assertEqual(proj_seq.cost_tracker.context_window_snapshot()["used"], 30000)
        counts_seq = emitted_seq[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts_seq["updates_processed"], 3)
        self.assertEqual(counts_seq["updates_deduplicated"], 1)

        # Replaying a second time is fully idempotent (all 3 sequences now seen).
        self.assertEqual(proj_seq.project_prompt_result(prompt_seq, completed_at=t0 + timedelta(seconds=5)), ())
        snap_seq_again = proj_seq.cost_tracker.snapshot()
        self.assertEqual(snap_seq_again["updates_observed"], 2)
        self.assertEqual(snap_seq_again["missing_cost_updates"], 1)
        self.assertEqual(proj_seq._updates_processed, 3)

        # Case 2: Live unsequenced $0.20 followed by replay [seq=1 ($0.10), seq=2 ($0.20)].
        proj_unseq = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        self.assertIsNotNone(proj_unseq.project_update(dict(u3_payload), timestamp=t0 + timedelta(seconds=2)))
        prompt_unseq = _prompt_result(
            elapsed_s=4.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="usage_update", payload=dict(u1_payload)),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="usage_update", payload=dict(u3_payload)),
            ),
        )
        emitted_unseq = proj_unseq.project_prompt_result(
            prompt_unseq,
            completed_at=t0 + timedelta(seconds=4),
        )
        self.assertEqual(len(emitted_unseq), 1)
        snap_unseq = proj_unseq.cost_tracker.snapshot()
        self.assertEqual(snap_unseq["updates_observed"], 2)
        self.assertEqual(snap_unseq["missing_cost_updates"], 0)
        self.assertAlmostEqual(snap_unseq["cumulative_amount"], 0.20, places=6)
        self.assertFalse(snap_unseq["provider_reset_detected"])
        self.assertEqual(proj_unseq.cost_tracker.context_window_snapshot()["used"], 30000)
        counts_unseq = emitted_unseq[0]["acp_telemetry"]["counts"]
        self.assertEqual(counts_unseq["updates_processed"], 2)
        self.assertEqual(counts_unseq["updates_deduplicated"], 1)

    def test_live_streaming_bounds_retained_events_and_internal_tracking_tables(self) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        for bad_limit in (0, -5, True, "16"):
            with self.assertRaises(ValueError):
                AcpTelemetryProjector(
                    job_id=JOB_ID,
                    repository=REPO,
                    role="builder",
                    provenance=self._provenance("builder"),
                    started_at=t0,
                    max_retained_events=bad_limit,  # type: ignore[arg-type]
                )
            with self.assertRaises(ValueError):
                AcpTelemetryProjector.from_prompt_result(
                    _prompt_result(role="builder"),
                    repository=REPO,
                    max_retained_events=bad_limit,  # type: ignore[arg-type]
                )
            with self.assertRaises(ValueError):
                AcpCostTracker(max_tracked_keys=bad_limit)  # type: ignore[arg-type]

        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
            cost_scope="run",
            max_retained_events=16,
        )
        for idx in range(1, 61):
            ev = proj.project_update(
                AcpUpdateEvent(
                    sequence=idx,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": f"tc-burst-{idx}",
                        "kind": "read" if idx % 2 else "execute",
                        "status": "completed",
                    },
                ),
                timestamp=t0 + timedelta(seconds=idx),
            )
            self.assertIsNotNone(ev)

        self.assertEqual(len(proj.events), 16)
        self.assertEqual(proj.events_emitted, 60)
        self.assertEqual(proj.events_dropped_from_history, 44)
        latest_counts = proj.events[-1]["acp_telemetry"]["counts"]
        self.assertEqual(latest_counts["events_emitted"], 60)
        self.assertEqual(latest_counts["events_dropped_from_history"], 44)
        self.assertEqual(latest_counts["updates_processed"], 60)
        self.assertEqual(latest_counts["tool_calls_started"], 60)
        self.assertEqual(latest_counts["tool_calls_completed"], 60)
        self.assertEqual(latest_counts["tool_category_counts"], {"execute": 30, "read": 30})

        # Latest terminal completion event is always preserved at the tail of the deque.
        validated = validate_acp_builder_result(
            job_id=JOB_ID,
            repository=REPO,
            expected_head_sha=BASE_SHA,
            prompt_result=_prompt_result(role="builder", output_text=json.dumps(_valid_builder_payload())),
            observed_head_sha=NEW_SHA,
        )
        final_ev = proj.project_completion(
            validated_result=validated,
            timestamp=t0 + timedelta(seconds=61),
        )
        assert final_ev is not None
        self.assertEqual(len(proj.events), 16)
        self.assertEqual(proj.events[-1], final_ev)
        self.assertEqual(proj.events_emitted, 61)
        self.assertEqual(proj.events_dropped_from_history, 45)

        obs = proj.to_board_run_observation(
            run_id="acp-bounded",
            session_id="a" * 32,
            work_id="work-bounded",
            worktree_id="sha256:" + ("b" * 64),
            observed_at=t0 + timedelta(seconds=61),
        )
        self.assertEqual(obs["phase"], "implementation_complete")
        cloud = proj.to_cloud_event(observed_at=t0 + timedelta(seconds=61))
        self.assertEqual(cloud["metrics"]["tool_calls_started"], 60)
        self.assertEqual(cloud["metrics"]["tool_calls_completed"], 60)

        # High-volume stream beyond DEFAULT_MAX_TRACKED_KEYS (4096) keeps internal tables bounded
        # AND preserves ZERO double-counting when project_prompt_result() replays the first 1,000
        # head-retained updates (both sequenced AND unsequenced live streams)!
        heavy_proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
            cost_scope="run",
            max_retained_events=8,
        )
        retained_head_seq: list[AcpUpdateEvent] = []
        expected_tools = 0
        expected_plans = 0
        expected_cost_obs = 0
        running_cents = 0
        for idx in range(1, 4201):
            if idx % 20 == 1:
                ev_obj = AcpUpdateEvent(
                    sequence=idx,
                    session_id="sess",
                    kind="plan",
                    payload={"sessionUpdate": "plan", "entries": [{"content": f"Step {idx}", "status": "in_progress"}]},
                )
                expected_plans += 1
            elif idx % 20 == 2:
                running_cents += 1
                ev_obj = AcpUpdateEvent(
                    sequence=idx,
                    session_id="sess",
                    kind="usage_update",
                    payload={
                        "sessionUpdate": "usage_update",
                        "used": 1000 + idx,
                        "size": 200000,
                        "cost": {"amount": round(running_cents / 100.0, 2), "currency": "USD"},
                    },
                )
                expected_cost_obs += 1
            else:
                ev_obj = AcpUpdateEvent(
                    sequence=idx,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": f"tc-heavy-{idx}",
                        "kind": "read",
                        "status": "completed",
                    },
                )
                expected_tools += 1
            if idx <= 1000:
                retained_head_seq.append(ev_obj)
            heavy_proj.project_update(ev_obj, timestamp=t0 + timedelta(milliseconds=idx))

        self.assertEqual(len(heavy_proj.events), 8)
        self.assertEqual(heavy_proj.events_emitted, 4200)
        self.assertEqual(heavy_proj.events_dropped_from_history, 4192)
        self.assertEqual(len(heavy_proj._seen_sequences), 1)
        self.assertLessEqual(len(heavy_proj._tool_calls), heavy_proj._max_tracked_keys)

        heavy_prompt = _prompt_result(
            role="builder",
            elapsed_s=5.0,
            updates=tuple(retained_head_seq),
            updates_truncated=True,
            dropped_retained_updates=3200,
        )
        heavy_emitted = heavy_proj.project_prompt_result(
            heavy_prompt,
            completed_at=t0 + timedelta(seconds=5),
        )
        self.assertEqual(len(heavy_emitted), 1)
        heavy_counts = heavy_emitted[0]["acp_telemetry"]["counts"]
        self.assertEqual(heavy_counts["tool_calls_started"], expected_tools)
        self.assertEqual(heavy_counts["tool_calls_completed"], expected_tools)
        self.assertEqual(heavy_counts["plan_updates"], expected_plans)
        self.assertEqual(heavy_counts["updates_processed"], 4200)
        self.assertEqual(heavy_counts["updates_deduplicated"], 1000)
        heavy_cost = heavy_proj.cost_tracker.snapshot()
        self.assertEqual(heavy_cost["updates_observed"], expected_cost_obs)
        self.assertAlmostEqual(heavy_cost["cumulative_amount"], round(running_cents / 100.0, 2), places=6)
        self.assertFalse(heavy_cost["provider_reset_detected"])

        # Same 4,200-update stream delivered UNSEQUENCED live -> replayed as sequenced head 1,000!
        unseq_proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
            cost_scope="run",
            max_retained_events=8,
        )
        retained_head_unseq: list[AcpUpdateEvent] = []
        running_cents_u = 0
        for idx in range(1, 4201):
            if idx % 20 == 1:
                kind_u = "plan"
                raw_u: dict[str, object] = {
                    "sessionUpdate": "plan",
                    "entries": [{"content": f"Step {idx}", "status": "in_progress"}],
                }
            elif idx % 20 == 2:
                running_cents_u += 1
                kind_u = "usage_update"
                raw_u = {
                    "sessionUpdate": "usage_update",
                    "used": 1000 + idx,
                    "size": 200000,
                    "cost": {"amount": round(running_cents_u / 100.0, 2), "currency": "USD"},
                }
            else:
                kind_u = "tool_call"
                raw_u = {
                    "sessionUpdate": "tool_call",
                    "toolCallId": f"tc-unseq-{idx}",
                    "kind": "read",
                    "status": "completed",
                }
            unseq_proj.project_update(raw_u, timestamp=t0 + timedelta(milliseconds=idx))
            if idx <= 1000:
                retained_head_unseq.append(
                    AcpUpdateEvent(sequence=idx, session_id="sess", kind=kind_u, payload=dict(raw_u))
                )

        self.assertLessEqual(len(unseq_proj._tool_calls), unseq_proj._max_tracked_keys)
        self.assertLessEqual(len(unseq_proj._unkeyed_envelope_counts), unseq_proj._max_tracked_keys)
        self.assertLessEqual(
            len(unseq_proj.cost_tracker._unkeyed_usage_payload_counts),
            unseq_proj._max_tracked_keys,
        )
        unseq_prompt = _prompt_result(
            role="builder",
            elapsed_s=5.0,
            updates=tuple(retained_head_unseq),
            updates_truncated=True,
            dropped_retained_updates=3200,
        )
        unseq_emitted = unseq_proj.project_prompt_result(
            unseq_prompt,
            completed_at=t0 + timedelta(seconds=5),
        )
        self.assertEqual(len(unseq_emitted), 1)
        unseq_counts = unseq_emitted[0]["acp_telemetry"]["counts"]
        self.assertEqual(unseq_counts["tool_calls_started"], expected_tools)
        self.assertEqual(unseq_counts["tool_calls_completed"], expected_tools)
        self.assertEqual(unseq_counts["plan_updates"], expected_plans)
        self.assertEqual(unseq_counts["updates_processed"], 4200)
        self.assertEqual(unseq_counts["updates_deduplicated"], 1000)
        unseq_cost = unseq_proj.cost_tracker.snapshot()
        self.assertEqual(unseq_cost["updates_observed"], expected_cost_obs)
        self.assertAlmostEqual(
            unseq_cost["cumulative_amount"], round(running_cents_u / 100.0, 2), places=6
        )
        self.assertFalse(unseq_cost["provider_reset_detected"])

    def test_recurring_unsequenced_context_occupancy_updates_without_double_counting_cost(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        snap_a = {
            "sessionUpdate": "usage_update",
            "used": 10000,
            "size": 200000,
            "cost": {"amount": 0.10, "currency": "USD"},
        }
        snap_b = {
            "sessionUpdate": "usage_update",
            "used": 25000,
            "size": 200000,
            "cost": {"amount": 0.10, "currency": "USD"},
        }
        snap_c = {
            "sessionUpdate": "usage_update",
            "used": 40000,
            "size": 200000,
            "cost": {"amount": 0.20, "currency": "USD"},
        }

        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=self._provenance("reviewer"),
            started_at=t0,
            cost_scope="run",
        )
        ev1 = proj.project_update(dict(snap_a), timestamp=t0 + timedelta(seconds=1))
        assert ev1 is not None
        self.assertEqual(ev1["acp_telemetry"]["context_window"]["used"], 10000)

        ev2 = proj.project_update(dict(snap_b), timestamp=t0 + timedelta(seconds=2))
        assert ev2 is not None
        self.assertEqual(ev2["acp_telemetry"]["context_window"]["used"], 25000)
        obs_before_recur = proj.cost_tracker.snapshot()["updates_observed"]

        # Context occupancy returns to A (e.g. after compaction) with unchanged cumulative cost.
        ev3 = proj.project_update(dict(snap_a), timestamp=t0 + timedelta(seconds=3))
        assert ev3 is not None
        self.assertEqual(ev3["acp_telemetry"]["context_window"]["used"], 10000)
        self.assertEqual(proj.cost_tracker.context_window_snapshot()["used"], 10000)
        self.assertFalse(ev3["acp_telemetry"]["activity"]["cost_recorded"])
        self.assertAlmostEqual(proj.cost_tracker.snapshot()["cumulative_amount"], 0.10, places=6)
        self.assertEqual(proj.cost_tracker.snapshot()["updates_observed"], obs_before_recur)

        # Immediate consecutive identical A -> A stays deduplicated.
        self.assertIsNone(proj.project_update(dict(snap_a), timestamp=t0 + timedelta(seconds=4)))

        # Replaying [A, B, A] as sequenced prompt_result stays 100% idempotent.
        prompt = _prompt_result(
            elapsed_s=5.0,
            updates=(
                AcpUpdateEvent(sequence=1, session_id="sess", kind="usage_update", payload=dict(snap_a)),
                AcpUpdateEvent(sequence=2, session_id="sess", kind="usage_update", payload=dict(snap_b)),
                AcpUpdateEvent(sequence=3, session_id="sess", kind="usage_update", payload=dict(snap_a)),
            ),
        )
        emitted = proj.project_prompt_result(prompt, completed_at=t0 + timedelta(seconds=5))
        self.assertEqual(len(emitted), 1)
        self.assertEqual(proj.cost_tracker.context_window_snapshot()["used"], 10000)
        self.assertAlmostEqual(proj.cost_tracker.snapshot()["cumulative_amount"], 0.10, places=6)
        self.assertEqual(proj.cost_tracker.snapshot()["updates_observed"], obs_before_recur)

        # Direct AcpCostTracker check: lower-cost stale replay A ($0.10) after C ($0.20)
        # still stays deduplicated without regressing context_window or flagging provider_reset.
        tracker = AcpCostTracker(default_scope="run")
        tracker.record_usage_update(dict(snap_a))
        tracker.record_usage_update(dict(snap_b))
        recur_res = tracker.record_usage_update(dict(snap_a))
        self.assertFalse(recur_res.deduplicated)
        self.assertFalse(recur_res.recorded)
        self.assertEqual(tracker.context_window_snapshot()["used"], 10000)
        tracker.record_usage_update(dict(snap_c))
        stale_res = tracker.record_usage_update(dict(snap_a))
        self.assertTrue(stale_res.deduplicated)
        self.assertEqual(tracker.context_window_snapshot()["used"], 40000)
        self.assertAlmostEqual(tracker.snapshot()["cumulative_amount"], 0.20, places=6)
        self.assertFalse(tracker.snapshot()["provider_reset_detected"])

    def test_post_eviction_tool_call_updates_preserve_accounting_and_flag_active_evictions_incomplete(
        self,
    ) -> None:
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        # Case 1: Evicting completed tool calls (>4,096) deduplicates subsequent late/replayed
        # updates for evicted call IDs without inflating started or completed counts.
        proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
            max_retained_events=8,
        )
        for idx in range(1, 4201):
            proj.project_update(
                AcpUpdateEvent(
                    sequence=idx,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": f"tc-term-{idx}",
                        "kind": "read",
                        "status": "completed",
                    },
                ),
                timestamp=t0 + timedelta(milliseconds=idx),
            )
        self.assertTrue(proj._tool_call_state_evicted)
        self.assertGreaterEqual(proj._tool_call_states_evicted_count, 104)
        self.assertTrue(proj._tool_call_counts_incomplete)
        self.assertTrue(proj.events[-1]["acp_telemetry"]["counts"]["tool_call_counts_incomplete"])
        self.assertEqual(proj._tool_calls_started, 4200)
        self.assertEqual(proj._tool_calls_completed, 4200)

        # Late sequenced update + unsequenced duplicate for evicted call tc-term-1025 are both
        # deduplicated with zero inflation of started, completed, or category counts, while cloud
        # export explicitly flags tool_call_counts_incomplete and omits partial tool_calls_* metrics.
        self.assertIsNone(
            proj.project_update(
                AcpUpdateEvent(
                    sequence=9999,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-term-1025",
                        "kind": "read",
                        "status": "completed",
                    },
                ),
                timestamp=t0 + timedelta(seconds=10),
            )
        )
        self.assertIsNone(
            proj.project_update(
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-term-1025",
                    "kind": "read",
                    "status": "completed",
                },
                timestamp=t0 + timedelta(seconds=11),
            )
        )
        self.assertEqual(proj._tool_calls_started, 4200)
        self.assertEqual(proj._tool_calls_completed, 4200)
        self.assertEqual(proj._tool_category_counts, {"read": 4200})
        evicted_cloud = proj.to_cloud_event(observed_at=t0 + timedelta(seconds=12))
        self.assertTrue(evicted_cloud["dimensions"]["tool_call_counts_incomplete"])
        self.assertNotIn("tool_calls_started", evicted_cloud["metrics"])
        self.assertNotIn("tool_calls_completed", evicted_cloud["metrics"])

        # Case 2: Evicting active (non-terminal) tool calls explicitly marks tool-call accounting
        # incomplete and omits incomplete tool-call counts from cloud metrics while still preventing
        # started-count inflation and duplicate completions for evicted active calls.
        active_proj = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="builder",
            provenance=self._provenance("builder"),
            started_at=t0,
            max_retained_events=8,
        )
        for idx in range(1, 4151):
            active_proj.project_update(
                AcpUpdateEvent(
                    sequence=idx,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": f"tc-active-{idx}",
                        "kind": "execute",
                        "status": "in_progress",
                    },
                ),
                timestamp=t0 + timedelta(milliseconds=idx),
            )
        self.assertTrue(active_proj._tool_call_state_evicted)
        self.assertTrue(active_proj._tool_call_counts_incomplete)
        self.assertEqual(active_proj._tool_calls_started, 4150)
        self.assertEqual(active_proj._tool_calls_completed, 0)

        # Completing an evicted active call does NOT double-count started, records completion once,
        # and deduplicates a second completion for the same evicted call.
        late_done = active_proj.project_update(
            AcpUpdateEvent(
                sequence=9001,
                session_id="sess",
                kind="tool_call_update",
                payload={
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-active-1025",
                    "kind": "execute",
                    "status": "completed",
                },
            ),
            timestamp=t0 + timedelta(seconds=10),
        )
        assert late_done is not None
        self.assertTrue(late_done["acp_telemetry"]["counts"]["tool_call_counts_incomplete"])
        self.assertEqual(active_proj._tool_calls_started, 4150)
        self.assertEqual(active_proj._tool_calls_completed, 1)

        self.assertIsNone(
            active_proj.project_update(
                AcpUpdateEvent(
                    sequence=9002,
                    session_id="sess",
                    kind="tool_call_update",
                    payload={
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-active-1025",
                        "kind": "execute",
                        "status": "completed",
                    },
                ),
                timestamp=t0 + timedelta(seconds=11),
            )
        )
        self.assertEqual(active_proj._tool_calls_started, 4150)
        self.assertEqual(active_proj._tool_calls_completed, 1)

        cloud = active_proj.to_cloud_event(observed_at=t0 + timedelta(seconds=12))
        self.assertTrue(cloud["dimensions"]["tool_call_counts_incomplete"])
        self.assertNotIn("tool_calls_started", cloud["metrics"])
        self.assertNotIn("tool_calls_completed", cloud["metrics"])

        # Case 3: Dropped or truncated ACP stream updates ALSO mark tool-call counts incomplete
        # in Board counts and cloud dimensions and omit partial tool_calls_* from cloud metrics.
        trunc_prompt = _prompt_result(
            role="builder",
            elapsed_s=3.0,
            updates=(
                AcpUpdateEvent(
                    sequence=1,
                    session_id="sess",
                    kind="tool_call",
                    payload={
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-partial-1",
                        "kind": "read",
                        "status": "completed",
                    },
                ),
            ),
            dropped_updates=4,
            updates_truncated=True,
        )
        trunc_proj = AcpTelemetryProjector.from_prompt_result(
            trunc_prompt,
            repository=REPO,
            started_at=t0,
            completed_at=t0 + timedelta(seconds=3),
        )
        trunc_emitted = trunc_proj.project_prompt_result(
            trunc_prompt,
            completed_at=t0 + timedelta(seconds=3),
        )
        self.assertTrue(trunc_emitted[-1]["acp_telemetry"]["counts"]["tool_call_counts_incomplete"])
        trunc_cloud = trunc_proj.to_cloud_event(observed_at=t0 + timedelta(seconds=3))
        self.assertTrue(trunc_cloud["dimensions"]["updates_truncated"])
        self.assertTrue(trunc_cloud["dimensions"]["tool_call_counts_incomplete"])
        self.assertNotIn("tool_calls_started", trunc_cloud["metrics"])
        self.assertNotIn("tool_calls_completed", trunc_cloud["metrics"])
        self.assertNotIn("tool_calls_failed", trunc_cloud["metrics"])
        self.assertNotIn("tool_calls_cancelled", trunc_cloud["metrics"])


class AcpTelemetryPrivacyTests(unittest.TestCase):
    def test_synthetic_secrets_paths_messages_source_and_diffs_never_enter_telemetry(self) -> None:
        # Build synthetic canary strings dynamically so the repo's privacy scanner stays clean.
        fake_gh_token = "ghp_" + "SyntheticSecretToken1234567890"
        fake_api_key = "sk-" + "SyntheticProviderKey9876543210abcd"
        fake_private_key = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvAIBADANBgkqhki\n-----END PRIVATE KEY-----"
        fake_personal_path = "/" + "Users" + "/alice/secrets/client-repo/auth.py"
        fake_linux_path = "/home/bob/private-workspace/payroll.py"
        fake_message = "CANARY_CHAT_MESSAGE_DO_NOT_LEAK_42"
        fake_thought = "CANARY_INTERNAL_REASONING_CHAIN_99"
        fake_tool_title = f"Read {fake_personal_path} with {fake_api_key}"
        fake_source = "def transfer_secret_funds(account_pin=987654): return account_pin"
        fake_diff = (
            "diff --git a/src/secret.py b/src/secret.py\n"
            "@@ -1,2 +1,2 @@\n"
            f"-API = '{fake_api_key}'\n"
            f"+API = '{fake_gh_token}'\n"
        )
        fake_session_id = "CANARY_RAW_ACP_SESSION_ID_XYZ"

        canaries = (
            fake_gh_token,
            fake_api_key,
            "PRIVATE KEY",
            fake_personal_path,
            fake_linux_path,
            "alice",
            "bob",
            fake_message,
            fake_thought,
            "transfer_secret_funds",
            "diff --git",
            fake_session_id,
            "Read /",
            "payroll.py",
        )

        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
        provenance = extract_acp_provenance(
            _prompt_result(role="reviewer"),
            role="reviewer",
            agent_product="devin",
            model_id="devin-review-v2",
            adapter_version=__version__,
        )
        projector = AcpTelemetryProjector(
            job_id=JOB_ID,
            repository=REPO,
            role="reviewer",
            provenance=provenance,
            started_at=t0,
        )

        raw_updates = (
            AcpUpdateEvent(
                sequence=1,
                session_id=fake_session_id,
                kind="agent_thought_chunk",
                payload={
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": f"{fake_thought} {fake_gh_token}"},
                },
            ),
            AcpUpdateEvent(
                sequence=2,
                session_id=fake_session_id,
                kind="agent_message_chunk",
                payload={
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"{fake_message}\n{fake_source}\n{fake_diff}"},
                },
            ),
            AcpUpdateEvent(
                sequence=3,
                session_id=fake_session_id,
                kind="tool_call",
                payload={
                    "sessionUpdate": "tool_call",
                    "toolCallId": f"call-{fake_personal_path}",
                    "title": fake_tool_title,
                    "kind": "arbitrary_custom_tool_with_" + fake_api_key,
                    "status": "in_progress",
                    "rawInput": {
                        "path": fake_personal_path,
                        "token": fake_gh_token,
                        "source": fake_source,
                    },
                    "locations": [{"path": fake_linux_path, "line": 12}],
                },
            ),
            AcpUpdateEvent(
                sequence=4,
                session_id=fake_session_id,
                kind="tool_call_update",
                payload={
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": f"call-{fake_personal_path}",
                    "title": fake_tool_title,
                    "status": "completed",
                    "rawOutput": {"diff": fake_diff, "key": fake_private_key},
                },
            ),
            AcpUpdateEvent(
                sequence=5,
                session_id=fake_session_id,
                kind="plan",
                payload={
                    "sessionUpdate": "plan",
                    "entries": [
                        {"content": f"Inspect {fake_personal_path} and {fake_gh_token}", "status": "in_progress"},
                        {"content": fake_source, "status": "pending"},
                    ],
                },
            ),
            AcpUpdateEvent(
                sequence=6,
                session_id=fake_session_id,
                kind="usage_update",
                payload={
                    "sessionUpdate": "usage_update",
                    "used": 10000,
                    "size": 100000,
                    "cost": {"amount": 0.11, "currency": "USD"},
                    "raw_stdout": fake_diff,
                },
            ),
        )

        emitted: list[dict] = []
        for idx, upd in enumerate(raw_updates, start=1):
            ev = projector.project_update(upd, timestamp=t0 + timedelta(seconds=idx))
            if ev is not None:
                emitted.append(ev)

        perm_ev = projector.project_permission_wait(
            tool_category=f"custom_{fake_personal_path}",
            tool_call_id=f"perm-{fake_gh_token}",
            timestamp=t0 + timedelta(seconds=10),
        )
        assert perm_ev is not None
        emitted.append(perm_ev)

        comp_ev = projector.project_completion(
            stop_reason="end_turn",
            timestamp=t0 + timedelta(seconds=12),
        )
        assert comp_ev is not None
        emitted.append(comp_ev)

        cloud_event = projector.to_cloud_event(observed_at=t0 + timedelta(seconds=12))
        measurements = projector.to_board_measurements(observed_at=t0 + timedelta(seconds=12))

        serialized_bundle = json.dumps(
            {
                "board_events": emitted,
                "cloud_event": cloud_event,
                "measurements": measurements,
            },
            sort_keys=True,
        )
        for canary in canaries:
            self.assertNotIn(canary, serialized_bundle, f"privacy canary leaked into telemetry: {canary!r}")

        # Verify arbitrary tool kind was clamped to allowlisted "other" and chunks were discarded.
        tool_events = [e for e in emitted if e["acp_telemetry"]["activity"]["event_kind"] == "tool_activity"]
        self.assertEqual(len(tool_events), 2)
        self.assertEqual(tool_events[0]["acp_telemetry"]["activity"]["tool_category"], "other")
        self.assertEqual(comp_ev["acp_telemetry"]["counts"]["message_chunks_discarded"], 1)
        self.assertEqual(comp_ev["acp_telemetry"]["counts"]["thought_chunks_discarded"], 1)

    def test_defense_in_depth_privacy_assertion_rejects_unsafe_payloads(self) -> None:
        with self.assertRaises(CloudBundleError):
            assert_sanitized_telemetry_payload({"session_id": "raw-123"})
        with self.assertRaises(AcpTelemetryPrivacyError):
            assert_sanitized_telemetry_payload({"note": "/" + "Users" + "/alice/secret"})
        with self.assertRaises(AcpTelemetryPrivacyError):
            assert_sanitized_telemetry_payload({"note": "diff --git a/x.py b/x.py"})


if __name__ == "__main__":
    unittest.main()
