"""HMAC-SHA256 signed managed review evidence envelopes with strict replay window."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import hashlib
import hmac
import json
import re
import time
from typing import Any

from code_mower.managed_reviewer.adapters import (
    BLOCKING_SEVERITIES, MAX_FINDINGS, VALID_VERDICTS, ManagedReviewResult, validate_finding_item,
)
from code_mower.managed_reviewer.diff_collector import CollectedDiff, is_strict_int, redact_secrets
from code_mower.managed_reviewer.routing import PROVIDER_LANES, VALID_EVALUATION_KINDS

EVIDENCE_SCHEMA = "codeMower.managedReviewEvidence.v1"
MAX_ENVELOPE_AGE_SECONDS = 60

_SHA_RE = re.compile(r"[0-9a-fA-F]{7,64}")
_FULL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_REASON_RE = re.compile(r"[a-z][a-z0-9_:-]{0,63}")
_FORBIDDEN_KEYS = frozenset({"patch", "diff", "raw_diff", "source_snippet", "snippet", "prompt", "raw_response"})
_REQUIRED_BINDINGS = (
    "tenant_id", "installation_id", "repository_id", "pr_number",
    "head_sha", "diff_identity", "lane", "evaluation_kind",
)
_REPLAY_BINDINGS = frozenset({"replay_run_id", "base_sha"})
_ALLOWED_ENVELOPE_KEYS = frozenset(
    {
        "schema", *_REQUIRED_BINDINGS, *_REPLAY_BINDINGS, "provenance_status", "status",
        "verdict", "reason", "skipped_files", "findings", "issued_at",
    }
)


def _hmac_hex(secret: str | bytes, payload: Mapping[str, Any]) -> str:
    if isinstance(secret, str):
        secret_bytes = secret.encode("utf-8")
    elif isinstance(secret, (bytes, bytearray)):
        secret_bytes = bytes(secret)
    else:
        raise ValueError("secret must be str or bytes")
    if not secret_bytes:
        raise ValueError("secret must be non-empty")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()


def _valid_entity_id(value: Any) -> bool:
    return (is_strict_int(value) and value > 0) or (isinstance(value, str) and bool(value.strip()))


def _validate_envelope_payload(payload: Mapping[str, Any]) -> str | None:
    if any(k in _FORBIDDEN_KEYS for k in payload):
        return "forbidden_raw_content"
    if missing := next((f"missing_binding:{k}" for k in _REQUIRED_BINDINGS if k not in payload), None):
        return missing
    if not set(payload.keys()).issubset(_ALLOWED_ENVELOPE_KEYS):
        return "unexpected_envelope_key"
    verdict, status, findings = payload.get("verdict"), payload.get("status"), payload.get("findings")
    lane, eval_kind, prov = payload["lane"], payload["evaluation_kind"], payload.get("provenance_status")
    skipped, reason = payload.get("skipped_files", 0), payload.get("reason")
    validated = [validate_finding_item(f) for f in findings] if isinstance(findings, list) else None
    has_blocking = bool(validated and any(f is not None and f.severity in BLOCKING_SEVERITIES for f in validated))
    findings_clean = (
        validated is not None
        and len(validated) <= MAX_FINDINGS
        and all(f is not None and redact_secrets(f.file_path)[1] == 0 for f in validated)
    )
    checks = (
        (payload.get("schema") == EVIDENCE_SCHEMA, "invalid_schema"),
        (isinstance(payload["tenant_id"], str) and bool(payload["tenant_id"].strip()), "invalid_binding:tenant_id"),
        (_valid_entity_id(payload["installation_id"]), "invalid_binding:installation_id"),
        (_valid_entity_id(payload["repository_id"]), "invalid_binding:repository_id"),
        (is_strict_int(payload["pr_number"]) and payload["pr_number"] > 0, "invalid_binding:pr_number"),
        (isinstance(payload["head_sha"], str) and bool((_FULL_SHA_RE if eval_kind == "historical_replay" else _SHA_RE).fullmatch(payload["head_sha"])), "invalid_binding:head_sha"),
        (isinstance(payload["diff_identity"], str) and bool(_SHA256_RE.fullmatch(payload["diff_identity"])), "invalid_binding:diff_identity"),
        (isinstance(lane, str) and lane in PROVIDER_LANES, "invalid_binding:lane"),
        (isinstance(eval_kind, str) and eval_kind in VALID_EVALUATION_KINDS, "invalid_binding:evaluation_kind"),
        (
            (isinstance(payload.get("replay_run_id"), str) and bool(_UUID_RE.fullmatch(payload["replay_run_id"])) and isinstance(payload.get("base_sha"), str) and bool(_FULL_SHA_RE.fullmatch(payload["base_sha"])))
            if eval_kind == "historical_replay"
            else ("replay_run_id" not in payload and "base_sha" not in payload),
            "invalid_binding:replay",
        ),
        (isinstance(prov, str) and prov in {"verified", "unverified"}, "invalid_binding:provenance_status"),
        (isinstance(status, str) and status in {"ok", "incomplete", "error"}, "invalid_status"),
        (is_strict_int(skipped) and skipped >= 0, "invalid_skipped_files"),
        (reason is None or (isinstance(reason, str) and bool(_REASON_RE.fullmatch(reason))), "invalid_reason"),
        ((status == "ok" and isinstance(verdict, str) and verdict in VALID_VERDICTS) or (status != "ok" and verdict is None), "invalid_verdict"),
        (findings_clean, "invalid_findings"),
        (not (verdict == "PASS" and has_blocking) and not (verdict == "BLOCKED" and not has_blocking), "inconsistent_verdict"),
    )
    return next((err for ok, err in checks if not ok), None)


def sign_evidence_envelope(
    *, tenant_id: str, installation_id: int | str, repository_id: int | str, pr_number: int,
    head_sha: str, diff_identity: str, lane: str, evaluation_kind: str, provenance_status: str,
    result: ManagedReviewResult, secret: str | bytes, now: int | None = None,
    skipped_files: int = 0, collected_diff: CollectedDiff | None = None,
    replay_run_id: str | None = None, base_sha: str | None = None,
) -> dict[str, Any]:
    """Create a canonical JSON + HMAC-SHA256 signed evidence envelope with zero raw diff text."""
    if result.lane != lane:
        raise ValueError("lane_mismatch")
    if (result.head_sha is not None and result.head_sha != head_sha) or (result.diff_identity is not None and result.diff_identity != diff_identity):
        raise ValueError("result_diff_mismatch")
    if result.status == "ok" and (result.head_sha != head_sha or result.diff_identity != diff_identity):
        raise ValueError("result_diff_mismatch")
    if collected_diff is not None and (
        collected_diff.status != "complete" or collected_diff.head_sha != head_sha
        or collected_diff.diff_identity != diff_identity or collected_diff.skipped_files != skipped_files
        or (evaluation_kind == "historical_replay" and collected_diff.base_sha != base_sha)
    ):
        raise ValueError("collected_diff_mismatch")
    if evaluation_kind != "historical_replay" and (replay_run_id is not None or base_sha is not None):
        raise ValueError("unexpected_replay_binding")
    payload: dict[str, Any] = {
        "schema": EVIDENCE_SCHEMA, "tenant_id": tenant_id, "installation_id": installation_id,
        "repository_id": repository_id, "pr_number": pr_number, "head_sha": head_sha,
        "diff_identity": diff_identity, "lane": lane, "evaluation_kind": evaluation_kind,
        "provenance_status": provenance_status, "status": result.status,
        "verdict": result.verdict if result.status == "ok" else None, "reason": result.reason,
        "skipped_files": skipped_files, "findings": [asdict(f) for f in result.findings],
        "issued_at": int(time.time()) if now is None else int(now),
        **({"replay_run_id": replay_run_id, "base_sha": base_sha} if evaluation_kind == "historical_replay" else {}),
    }
    if err := _validate_envelope_payload(payload):
        raise ValueError(err)
    return {"algorithm": "hmac-sha256", "payload": payload, "signature": _hmac_hex(secret, payload)}


def verify_evidence_envelope(
    envelope: Mapping[str, Any], secret: str | bytes, *, now: int | None = None,
    max_age_seconds: int = MAX_ENVELOPE_AGE_SECONDS, max_future_skew_seconds: int = 5,
    expected_bindings: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Verify HMAC-SHA256 signature, strict <=60s replay window, and binding integrity."""
    payload = envelope.get("payload") if isinstance(envelope, Mapping) else None
    sig = envelope.get("signature") if isinstance(envelope, Mapping) else None
    if not isinstance(envelope, Mapping) or envelope.get("algorithm") != "hmac-sha256" or not isinstance(payload, Mapping) or not isinstance(sig, str):
        return False, "invalid_envelope"
    if err := _validate_envelope_payload(payload):
        return False, err
    if not _SHA256_RE.fullmatch(sig):
        return False, "invalid_signature"
    try:
        expected_sig = _hmac_hex(secret, payload)
    except ValueError:
        return False, "invalid_envelope"
    if not hmac.compare_digest(sig.encode("ascii"), expected_sig.encode("ascii")):
        return False, "invalid_signature"
    issued_at = payload.get("issued_at")
    if not is_strict_int(issued_at):
        return False, "invalid_issued_at"
    if not is_strict_int(max_age_seconds) or not (0 <= max_age_seconds <= MAX_ENVELOPE_AGE_SECONDS) or not is_strict_int(max_future_skew_seconds) or max_future_skew_seconds < 0:
        return False, "invalid_replay_window"
    current = int(time.time()) if now is None else int(now)
    if current - issued_at > max_age_seconds:
        return False, "envelope_expired"
    if issued_at - current > max_future_skew_seconds:
        return False, "envelope_future_dated"
    mismatch = next((f"binding_mismatch:{k}" for k, v in (expected_bindings or {}).items() if payload.get(k) != v), None)
    return (False, mismatch) if mismatch else (True, None)
