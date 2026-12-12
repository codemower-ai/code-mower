"""Immutable audit envelope and fail-closed delta-audit eligibility gate (#1250)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from . import audit_publication

SCHEMA_VERSION = "code_mower.deltaEnvelope.v1"
POLICY_DIGEST_SCHEMA = "code_mower.deltaPolicyDigest.v1"
ENVELOPE_MARKER_NAME = "CODE_MOWER_DELTA_ENVELOPE"

DEFAULT_MAX_DELTA_BYTES, DEFAULT_MAX_DELTA_FILES = 60_000, 25
MAX_FINDING_IDS, MAX_MARKER_TOKEN_BYTES, MAX_DECODED_PAYLOAD_BYTES = 100, 32 * 1024, 24 * 1024
VALID_VERDICTS = frozenset({"PASS", "BLOCKED"})
SEVERITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
ENVELOPE_FIELDS = frozenset({"schema_version", "base_sha", "head_sha", "policy_digest", "lane", "blocker_severities", "finding_ids", "findings_complete", "verdict", "created_at"})

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
LANE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
FINDING_ID_RE = audit_publication.FINDING_ID_RE
ANY_ENVELOPE_MARKER_RE = re.compile(r"<!--\s*CODE_MOWER_DELTA_ENVELOPE\b[^>]*-->", flags=re.IGNORECASE)
STRICT_ENVELOPE_MARKER_RE = re.compile(r"^<!--\s*CODE_MOWER_DELTA_ENVELOPE:\s*([A-Za-z0-9_\-=]+)\.([0-9a-f]{64})\s*-->$")


def _require_match(value: object, pattern: re.Pattern[str], message: str) -> str:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise ValueError(message)
    return value


def _require_blocker_severities(values: object, *, allow_list: bool) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple) if allow_list else tuple) or not values:
        raise ValueError("blocker_severities must be a non-empty sequence of severities")
    seen: set[str] = set()
    for idx, raw in enumerate(values):
        if type(raw) is not str or raw not in SEVERITY_RANK or raw in seen:
            raise ValueError(f"invalid or duplicate blocker_severities[{idx}]")
        seen.add(raw)
    return tuple(sorted(seen, key=SEVERITY_RANK.__getitem__))


def _require_finding_ids(values: object, *, allow_list: bool) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple) if allow_list else tuple) or len(values) > MAX_FINDING_IDS:
        raise ValueError(f"finding_ids must contain at most {MAX_FINDING_IDS} finding IDs")
    seen: set[str] = set()
    items: list[str] = []
    for idx, raw in enumerate(values):
        if (
            type(raw) is not str
            or FINDING_ID_RE.fullmatch(raw) is None
            or audit_publication.contains_unsafe_finding_text(raw, check_high_entropy=False)
            or raw in seen
        ):
            raise ValueError(f"invalid or duplicate finding_ids[{idx}]")
        seen.add(raw)
        items.append(raw)
    return tuple(items)


def _require_created_at(value: object) -> str:
    if type(value) is not str or not (1 <= len(value) <= 64) or "T" not in value or any(ch.isspace() for ch in value):
        raise ValueError("invalid created_at: expected compact ISO-8601 timestamp with timezone")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("invalid created_at: not a valid ISO-8601 timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("invalid created_at: timezone offset is required")
    return value


def _canonicalize_json(value: Any, *, depth: int = 0) -> Any:
    if depth > 16:
        raise ValueError("audit_config nesting depth exceeds limit")
    if value is None or type(value) in (bool, int, float, str):
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if type(k) is not str:
                raise ValueError("audit_config keys must be strings")
            out[k] = _canonicalize_json(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_canonicalize_json(item, depth=depth + 1) for item in value]
    raise ValueError(f"unsupported audit_config value type: {type(value).__name__}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = val
    return obj


def _reject_json_constant(token: str) -> Any:
    raise ValueError("disallowed JSON constant")


def _is_non_negative_int(value: object) -> bool:
    return type(value) is int and value >= 0


def compute_policy_digest(
    *,
    blocker_severities: Iterable[str],
    policy_version: str,
    prompt_version: str = "",
    audit_config: Mapping[str, Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 hex digest over audit policy inputs."""
    if isinstance(blocker_severities, (str, bytes)):
        raise ValueError("blocker_severities must be an iterable of severity strings")
    sevs: set[str] = set()
    for idx, item in enumerate(blocker_severities):
        if type(item) is not str or item.strip().upper() not in SEVERITY_RANK:
            raise ValueError(f"invalid blocker_severities[{idx}]")
        sevs.add(item.strip().upper())
    if not sevs:
        raise ValueError("blocker_severities must not be empty")
    if type(policy_version) is not str or not policy_version.strip():
        raise ValueError("policy_version must be a non-empty string")
    if type(prompt_version) is not str:
        raise ValueError("prompt_version must be a string")
    if audit_config is not None and not isinstance(audit_config, Mapping):
        raise ValueError("audit_config must be a mapping or None")
    payload = {
        "schema": POLICY_DIGEST_SCHEMA,
        "blocker_severities": sorted(sevs, key=SEVERITY_RANK.__getitem__),
        "policy_version": policy_version.strip(),
        "prompt_version": prompt_version.strip(),
        "audit_config": _canonicalize_json(audit_config or {}),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuditEnvelope:
    """Immutable audit envelope binding a verdict to (base_sha, head_sha, policy_digest)."""

    base_sha: str
    head_sha: str
    policy_digest: str
    lane: str
    blocker_severities: tuple[str, ...]
    finding_ids: tuple[str, ...]
    findings_complete: bool
    verdict: str
    created_at: str
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if type(self.schema_version) is not str or self.schema_version != SCHEMA_VERSION:
            raise ValueError("unsupported schema_version")
        _require_match(self.base_sha, SHA_RE, "invalid base_sha")
        _require_match(self.head_sha, SHA_RE, "invalid head_sha")
        _require_match(self.policy_digest, SHA256_RE, "invalid policy_digest")
        _require_match(self.lane, LANE_RE, "invalid lane identifier")
        object.__setattr__(self, "blocker_severities", _require_blocker_severities(self.blocker_severities, allow_list=False))
        _require_finding_ids(self.finding_ids, allow_list=False)
        if type(self.findings_complete) is not bool:
            raise ValueError("findings_complete must be a boolean")
        if type(self.verdict) is not str or self.verdict not in VALID_VERDICTS:
            raise ValueError("invalid verdict")
        _require_created_at(self.created_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version, "base_sha": self.base_sha, "head_sha": self.head_sha,
            "policy_digest": self.policy_digest, "lane": self.lane,
            "blocker_severities": list(self.blocker_severities), "finding_ids": list(self.finding_ids),
            "findings_complete": self.findings_complete, "verdict": self.verdict, "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> AuditEnvelope:
        if not isinstance(data, Mapping):
            raise ValueError("envelope payload must be a JSON object")
        keys = frozenset(data.keys())
        if keys != ENVELOPE_FIELDS:
            raise ValueError(f"envelope fields mismatch (missing={sorted(ENVELOPE_FIELDS - keys)}, unexpected_count={len(keys - ENVELOPE_FIELDS)})")
        return cls(
            schema_version=data["schema_version"], base_sha=data["base_sha"], head_sha=data["head_sha"],
            policy_digest=data["policy_digest"], lane=data["lane"],
            blocker_severities=_require_blocker_severities(data["blocker_severities"], allow_list=True),
            finding_ids=_require_finding_ids(data["finding_ids"], allow_list=True),
            findings_complete=data["findings_complete"], verdict=data["verdict"], created_at=data["created_at"],
        )


def _is_valid_envelope(envelope: object) -> bool:
    if not isinstance(envelope, AuditEnvelope):
        return False
    try:
        return (
            isinstance(envelope.blocker_severities, tuple)
            and isinstance(envelope.finding_ids, tuple)
            and AuditEnvelope.from_dict(envelope.to_dict()) == envelope
        )
    except (ValueError, TypeError, AttributeError):
        return False


def format_envelope_marker(envelope: AuditEnvelope) -> str:
    """Render an embeddable HTML comment marker with an integrity digest."""
    if not _is_valid_envelope(envelope):
        raise ValueError("envelope must be a valid AuditEnvelope instance")
    raw = json.dumps(envelope.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    if len(raw) > MAX_DECODED_PAYLOAD_BYTES:
        raise ValueError("serialized envelope exceeds payload size limit")
    token = base64.urlsafe_b64encode(raw).decode("ascii")
    return f"<!-- {ENVELOPE_MARKER_NAME}: {token}.{hashlib.sha256(raw).hexdigest()} -->"


def parse_envelope_marker(text: str) -> AuditEnvelope | None:
    """Extract and strictly validate a single envelope marker; fail closed to None."""
    if type(text) is not str or not text or text.upper().count(ENVELOPE_MARKER_NAME) != 1:
        return None
    matches = list(ANY_ENVELOPE_MARKER_RE.finditer(text))
    strict = STRICT_ENVELOPE_MARKER_RE.fullmatch(matches[0].group(0)) if len(matches) == 1 else None
    if strict is None or not (1 <= len(strict.group(1)) <= MAX_MARKER_TOKEN_BYTES):
        return None
    token, expected_digest = strict.group(1), strict.group(2)
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        if len(raw) > MAX_DECODED_PAYLOAD_BYTES or base64.urlsafe_b64encode(raw).decode("ascii") != token:
            return None
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_digest):
            return None
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_json_constant)
        return AuditEnvelope.from_dict(payload)
    except (binascii.Error, UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return None


@dataclass(frozen=True)
class DeltaEligibility:
    """Result of the fail-closed delta-audit eligibility gate."""

    mode: Literal["delta", "full"]
    reason: str
    reason_code: str
    prior_head_sha: str | None = None
    prior_finding_ids: tuple[str, ...] = ()

    @property
    def is_delta(self) -> bool:
        return self.mode == "delta"


def _full(reason_code: str, reason: str) -> DeltaEligibility:
    return DeltaEligibility(mode="full", reason=reason, reason_code=reason_code)


def evaluate_delta_eligibility(
    *, prior_envelope: AuditEnvelope | None, current_base_sha: str, current_head_sha: str,
    current_policy_digest: str, current_blocker_severities: Sequence[str], expected_lane: str,
    delta_bytes: int, delta_files: int, is_ancestor: bool,
    max_delta_bytes: int = DEFAULT_MAX_DELTA_BYTES, max_delta_files: int = DEFAULT_MAX_DELTA_FILES,
) -> DeltaEligibility:
    """Evaluate whether a fix-round audit may soundly run in delta mode (fail-closed)."""
    if prior_envelope is None:
        return _full("MISSING_PRIOR_ENVELOPE", "no prior audit envelope available; running full audit")
    if not _is_valid_envelope(prior_envelope):
        return _full("MALFORMED_PRIOR_ENVELOPE", "prior audit envelope is malformed; running full audit")
    if (
        type(current_base_sha) is not str or SHA_RE.fullmatch(current_base_sha) is None
        or type(current_head_sha) is not str or SHA_RE.fullmatch(current_head_sha) is None
        or type(current_policy_digest) is not str or SHA256_RE.fullmatch(current_policy_digest) is None
    ):
        return _full("INVALID_CURRENT_INPUT", "current revision or policy digest is invalid; running full audit")
    if not (_is_non_negative_int(max_delta_bytes) and _is_non_negative_int(max_delta_files)):
        return _full("INVALID_THRESHOLDS", "delta thresholds must be non-negative integers; running full audit")
    if type(expected_lane) is not str or LANE_RE.fullmatch(expected_lane) is None:
        return _full("INVALID_LANE", "expected reviewer lane is missing or invalid; running full audit")
    if prior_envelope.lane != expected_lane:
        return _full("LANE_MISMATCH", "prior audit envelope lane does not match current lane; running full audit")
    try:
        normalized_severities = _require_blocker_severities(current_blocker_severities, allow_list=True)
    except ValueError:
        return _full("INVALID_BLOCKER_SEVERITIES", "current blocker severities are missing or invalid; running full audit")
    if prior_envelope.verdict != "BLOCKED":
        return _full("PRIOR_VERDICT_NOT_BLOCKED", f"prior audit verdict is {prior_envelope.verdict}; only BLOCKED audits qualify for delta mode")
    if prior_envelope.base_sha != current_base_sha:
        return _full("BASE_SHA_CHANGED", "base_sha changed (rebase or base branch update); running full audit")
    if prior_envelope.policy_digest != current_policy_digest:
        return _full("POLICY_DIGEST_CHANGED", "policy_digest changed (policy or config update); running full audit")
    if prior_envelope.blocker_severities != normalized_severities:
        return _full("BLOCKER_SEVERITIES_CHANGED", "blocker_severities changed from prior audit; running full audit")
    if prior_envelope.head_sha == current_head_sha:
        return _full("SAME_HEAD_SHA", "head_sha is unchanged from prior audit; running full audit")
    if is_ancestor is not True:
        return _full("HISTORY_NOT_ANCESTOR", "prior head_sha is not an ancestor of current head_sha (force-push or rewrite); running full audit")
    if not (_is_non_negative_int(delta_bytes) and _is_non_negative_int(delta_files)):
        return _full("INVALID_DELTA_METRICS", "delta_bytes and delta_files must be non-negative integers; running full audit")
    if delta_bytes > max_delta_bytes:
        return _full("DELTA_BYTES_EXCEEDED", f"delta_bytes ({delta_bytes}) exceeds limit ({max_delta_bytes}); running full audit")
    if delta_files > max_delta_files:
        return _full("DELTA_FILES_EXCEEDED", f"delta_files ({delta_files}) exceeds limit ({max_delta_files}); running full audit")
    if prior_envelope.findings_complete is not True:
        return _full("INCOMPLETE_PRIOR_FINDINGS", "prior envelope findings are truncated or incomplete; running full audit")
    if not prior_envelope.finding_ids:
        return _full("EMPTY_PRIOR_FINDINGS", "prior envelope has no blocking finding IDs; running full audit")
    return DeltaEligibility(
        mode="delta",
        reason=f"eligible for delta fix-round audit from {prior_envelope.head_sha[:12]} to {current_head_sha[:12]} ({len(prior_envelope.finding_ids)} prior finding(s))",
        reason_code="ELIGIBLE_DELTA",
        prior_head_sha=prior_envelope.head_sha,
        prior_finding_ids=prior_envelope.finding_ids,
    )
