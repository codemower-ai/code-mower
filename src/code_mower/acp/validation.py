"""Validated result boundary for ACP builder deliveries and review verdicts.

ACP v1 defines transport-level turn completion (`stopReason: "end_turn"`) and
streaming tool updates, not Code Mower delivery evidence or PASS/BLOCKED review
verdicts. This module enforces a strict fail-closed validation boundary:

- Transport completion (`end_turn`), completed tool calls, and passing protocol
  probes NEVER produce a `PASS` review verdict or a `delivered` builder outcome
  on their own.
- Every accepted review verdict or builder delivery requires exact expected
  `job_id`, `repository`, `expected_head_sha`, supported result schema,
  `"completed"` status, and required independent evidence.
- Refusal, limits, cancellation, permission pause, timeout, disconnect,
  malformed payloads, missing/mismatched commits, and incomplete output map to
  explicit non-success outcomes (`unknown` / `incomplete` / `failed`) with
  `gate_signal=None`.
- Actual agent product, model, adapter, and transport lineage are preserved for
  contributor exclusion and reviewer independence.
- Code Mower retains exclusive ownership of audit verdict artifacts and
  publication; raw ACP transcripts are never published or embedded.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import re
from typing import Any

from .. import __version__ as CODE_MOWER_VERSION
from .. import builder_lineage
from ..audit_publication import (
    MARKER as AUDIT_PUBLICATION_MARKER,
    extract_sanitized_findings_with_metadata,
    metadata as parse_audit_publication_metadata,
)
from ..decisions import stable_finding_id
from ..lane_delivery import (
    DECLARED_OUTCOMES,
    DELIVERING_TRANSITIONS,
    SUPERVISION_COMPLETED,
    TRANSITION_HEAD_ADVANCED,
    TRANSITION_NONE,
    TRANSITION_PR_OPENED,
    TRANSITION_UNKNOWN,
    DeliveryOutcome,
    LaneDeliveryError,
    TargetState,
    classify_delivery,
)
from ..participants import ALIASES as PARTICIPANT_ALIASES
from ..provider_registry import REFERENCE_PROVIDERS
from ..provider_runners.text_schema import clip_text, require_exact_keys
from ..provider_runners.verdict_artifacts import (
    VERDICT_ARTIFACT_SCHEMA,
    is_fixture_structured_verdict,
    validate_audit_verdict_artifact_payload,
)
from ..providers.provenance import normalize_tool_provenance
from .errors import (
    AcpAuthRequiredError,
    AcpCancelledError,
    AcpError,
    AcpPermissionPausedError,
    AcpProtocolError,
    AcpTimeoutError,
    AcpTransportError,
)
from .models import ACP_PROTOCOL_VERSION, AcpPromptResult

ACP_REVIEW_RESULT_SCHEMA = "code_mower.acpReviewResult.v1"
ACP_BUILDER_RESULT_SCHEMA = "code_mower.acpBuilderResult.v1"

SUPPORTED_ACP_REVIEW_SCHEMAS = frozenset({ACP_REVIEW_RESULT_SCHEMA})
SUPPORTED_ACP_BUILDER_SCHEMAS = frozenset({ACP_BUILDER_RESULT_SCHEMA})

VALID_REVIEW_OUTCOMES = frozenset({"PASS", "BLOCKED", "unknown", "incomplete", "failed"})
VALID_BUILDER_OUTCOMES = frozenset({"delivered", "unknown", "incomplete", "failed"})
VALID_FINDING_SEVERITIES = frozenset({"P0", "P1", "P2", "P3"})
BLOCKER_SEVERITIES = frozenset({"P0", "P1", "P2"})

_REVIEW_REQUIRED_KEYS = frozenset(
    {
        "schema",
        "job_id",
        "repository",
        "head_sha",
        "status",
        "verdict",
        "summary",
        "findings",
        "evidence",
    }
)
_REVIEW_OPTIONAL_KEYS = frozenset({"pr_number"})
_FINDING_KEYS = frozenset({"severity", "title", "file", "line", "detail"})

_BUILDER_REQUIRED_KEYS = frozenset(
    {
        "schema",
        "job_id",
        "repository",
        "expected_head_sha",
        "status",
        "summary",
        "evidence",
    }
)
_BUILDER_OPTIONAL_KEYS = frozenset({"declared_outcome"})

MAX_RESULT_PAYLOAD_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_RESULT_PAYLOAD_DEPTH = 64
MAX_FINDINGS = 50
MAX_SUMMARY_CHARS = 4_000
MAX_FINDING_TITLE_CHARS = 300
MAX_FINDING_DETAIL_CHARS = 4_000
MAX_EVIDENCE_FILES = 500

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]*[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

# Explicit ACP stopReason -> (outcome, reason) mapping for non-end_turn states.
_STOP_REASON_MAP: dict[str, tuple[str, str]] = {
    "cancelled": ("incomplete", "cancelled"),
    "canceled": ("incomplete", "cancelled"),
    "refusal": ("failed", "refusal"),
    "refused": ("failed", "refusal"),
    "max_tokens": ("incomplete", "limit_reached"),
    "max_turn_requests": ("incomplete", "limit_reached"),
    "max_turns": ("incomplete", "limit_reached"),
    "rate_limit": ("incomplete", "limit_reached"),
    "budget_exceeded": ("incomplete", "limit_reached"),
    "disconnect": ("unknown", "disconnected"),
    "disconnected": ("unknown", "disconnected"),
    "eof": ("unknown", "disconnected"),
    "timeout": ("unknown", "timeout"),
    "error": ("failed", "agent_error"),
}

_NON_SUCCESS_RESULT_STATUS_MAP: dict[str, tuple[str, str]] = {
    "incomplete": ("incomplete", "result_incomplete"),
    "partial": ("incomplete", "result_incomplete"),
    "cancelled": ("incomplete", "cancelled"),
    "canceled": ("incomplete", "cancelled"),
    "refused": ("failed", "refusal"),
    "refusal": ("failed", "refusal"),
    "limit_reached": ("incomplete", "limit_reached"),
    "max_tokens": ("incomplete", "limit_reached"),
    "failed": ("failed", "result_failed"),
    "error": ("failed", "result_failed"),
    "disconnected": ("unknown", "disconnected"),
    "timeout": ("unknown", "timeout"),
    "unknown": ("unknown", "result_unknown"),
}


def _normalize_repo(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _REPO_RE.fullmatch(text):
        return None
    return text.lower()


def _parse_positive_int_like(value: Any) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str):
        clean = value.strip()
        if clean and clean.isascii() and clean.isdigit():
            try:
                parsed = int(clean)
            except ValueError:
                return None
            return parsed if parsed > 0 else None
    return None


def _normalize_sha(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _SHA_RE.fullmatch(text):
        return None
    return text


def _normalize_slug(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", value.strip().lower()).strip("-_")
    if not cleaned or not _SLUG_RE.fullmatch(cleaned):
        return ""
    return cleaned


def _safe_text(value: Any, *, max_length: int = 180) -> str:
    if not isinstance(value, str):
        return ""
    collapsed = " ".join(value.strip().split())
    return collapsed[:max_length]


def _normalize_relative_repo_path(
    value: Any,
    *,
    strip_diff_prefix: bool = False,
) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value
    if not raw or not raw.strip() or len(raw) > 500:
        return None
    if "\x00" in raw or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    if raw.startswith(("/", "~")):
        return None
    normalized = raw
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if strip_diff_prefix and normalized.startswith(("a/", "b/")):
        normalized = normalized[2:]
    parts = normalized.split("/")
    if not normalized or any(part in {"", ".", ".."} for part in parts):
        return None
    if re.match(r"^[A-Za-z]:", normalized):
        return None
    return normalized


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _has_invalid_structure(value: Any, *, max_depth: int = MAX_RESULT_PAYLOAD_DEPTH) -> bool:
    """Return True if `value` exceeds `max_depth`, has cycles, or has non-string mapping keys."""

    stack: list[tuple[Any, int, bool]] = [(value, 0, False)]
    active_ancestors: set[int] = set()
    while stack:
        current, depth, exiting = stack.pop()
        if exiting:
            active_ancestors.discard(id(current))
            continue
        if depth > max_depth:
            return True
        if isinstance(current, (Mapping, list, tuple)):
            obj_id = id(current)
            if obj_id in active_ancestors:
                return True
            active_ancestors.add(obj_id)
            stack.append((current, depth, True))
            if isinstance(current, Mapping):
                for key, child in current.items():
                    if not isinstance(key, str):
                        return True
                    if isinstance(child, (Mapping, list, tuple)):
                        stack.append((child, depth + 1, False))
            else:
                for child in current:
                    if isinstance(child, (Mapping, list, tuple)):
                        stack.append((child, depth + 1, False))
    return False


def _parse_structured_payload(
    raw: Mapping[str, Any] | str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse and size-bound a structured ACP JSON payload without fallback."""

    if raw is None:
        return None, "missing_structured_result"
    if isinstance(raw, Mapping):
        if _has_invalid_structure(raw):
            return None, "malformed_result"
        try:
            encoded = json.dumps(dict(raw), allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError, OverflowError, UnicodeError):
            return None, "malformed_result"
        if len(encoded) > MAX_RESULT_PAYLOAD_BYTES:
            return None, "result_too_large"
        return dict(raw), None
    if not isinstance(raw, str):
        return None, "malformed_result"
    text = raw.strip()
    if not text:
        return None, "missing_structured_result"
    try:
        text_bytes = text.encode("utf-8")
    except UnicodeError:
        return None, "malformed_result"
    if len(text_bytes) > MAX_RESULT_PAYLOAD_BYTES:
        return None, "result_too_large"

    candidate = text
    if not candidate.startswith("{"):
        matches = list(_FENCED_JSON_RE.finditer(text))
        if len(matches) != 1:
            return None, "missing_structured_result"
        candidate = matches[0].group(1).strip()

    try:
        parsed = json.loads(
            candidate,
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError):
        return None, "malformed_result"
    if not isinstance(parsed, dict) or _has_invalid_structure(parsed):
        return None, "malformed_result"
    try:
        encoded_parsed = json.dumps(parsed, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError, OverflowError, UnicodeError):
        return None, "malformed_result"
    if len(encoded_parsed) > MAX_RESULT_PAYLOAD_BYTES:
        return None, "result_too_large"
    return parsed, None


@dataclass(frozen=True)
class AcpProvenance:
    """Preserved agent product/model/adapter/transport lineage for ACP runs.

    Retains actual provider identity for contributor exclusion and reviewer
    independence without recording prompts, diffs, session IDs, or secrets.
    """

    role: str
    agent_product: str
    agent_name: str
    agent_version: str
    model_id: str
    adapter_name: str
    adapter_version: str
    transport: str = "acp"
    transport_wire: str = "acp_stdio"
    protocol_version: int = ACP_PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "agent_product": self.agent_product,
            "agent_name": self.agent_name,
            "agent_version": self.agent_version,
            "model_id": self.model_id,
            "adapter_name": self.adapter_name,
            "adapter_version": self.adapter_version,
            "transport": self.transport,
            "transport_wire": self.transport_wire,
            "protocol_version": self.protocol_version,
        }

    def to_tool_provenance(
        self,
        *,
        lens: str = "",
        source: str = "acp",
    ) -> dict[str, str]:
        """Convert to Code Mower's `code_mower.toolProvenance.v1` shape."""

        return normalize_tool_provenance(
            {
                "role": self.role,
                "tool_name": self.agent_name or self.agent_product,
                "tool_version": self.agent_version,
                "provider": self.agent_product,
                "model": "" if self.model_id == "unknown" else self.model_id,
                "model_source": "acp_descriptor" if self.model_id != "unknown" else "missing",
                "version_source": "acp_initialize" if self.agent_version != "unknown" else "missing",
                "integration": self.transport,
                "lens": lens,
                "source": source,
            }
        )


def extract_acp_provenance(
    prompt_result: AcpPromptResult | Mapping[str, Any] | None = None,
    *,
    role: str,
    agent_product: str | None = None,
    model_id: str | None = None,
    adapter_name: str | None = None,
    adapter_version: str | None = None,
) -> AcpProvenance:
    """Extract normalized provenance from an `AcpPromptResult` or mapping."""

    raw_prov: Mapping[str, Any] = {}
    if isinstance(prompt_result, AcpPromptResult):
        raw_prov = prompt_result.provenance
    elif isinstance(prompt_result, Mapping):
        candidate = prompt_result.get("provenance")
        raw_prov = candidate if isinstance(candidate, Mapping) else prompt_result

    raw_product = (
        agent_product
        or raw_prov.get("agent_product")
        or raw_prov.get("agent_id")
        or raw_prov.get("agent_name")
        or "unknown"
    )
    normalized_product = _normalize_slug(str(raw_product)) or "unknown"
    resolved_agent_name = (
        _safe_text(raw_prov.get("agent_name"))
        or _safe_text(raw_prov.get("agent_id"))
        or normalized_product
    )
    resolved_agent_version = _safe_text(raw_prov.get("agent_version")) or "unknown"
    resolved_model = _safe_text(model_id or raw_prov.get("model_id")) or "unknown"
    resolved_adapter_name = (
        _safe_text(adapter_name or raw_prov.get("adapter_name")) or "code-mower-acp"
    )
    resolved_adapter_version = (
        _safe_text(adapter_version or raw_prov.get("adapter_version")) or CODE_MOWER_VERSION
    )
    wire = _safe_text(raw_prov.get("transport")) or "acp_stdio"
    raw_version = raw_prov.get("protocol_version")
    protocol_version = (
        raw_version if type(raw_version) is int and raw_version > 0 else ACP_PROTOCOL_VERSION
    )
    return AcpProvenance(
        role=role,
        agent_product=normalized_product,
        agent_name=resolved_agent_name,
        agent_version=resolved_agent_version,
        model_id=resolved_model,
        adapter_name=resolved_adapter_name,
        adapter_version=resolved_adapter_version,
        transport="acp",
        transport_wire=wire,
        protocol_version=protocol_version,
    )


@dataclass(frozen=True)
class AcpValidatedReviewResult:
    """Result of validating an ACP reviewer run against Code Mower's contract.

    `gate_signal` is strictly `None` unless `accepted` is `True` and `outcome`
    is `"PASS"` or `"BLOCKED"`. `grants_merge_authority` and
    `publication_authorized` are always `False`: Code Mower's policy and
    publication layers retain exclusive authority.
    """

    accepted: bool
    outcome: str
    gate_signal: str | None
    reason: str
    job_id: str
    repository: str
    expected_head_sha: str
    provenance: AcpProvenance
    schema: str = ""
    pr_number: int | None = None
    summary: str = ""
    findings: tuple[dict[str, Any], ...] = ()
    p0_count: int = 0
    p1_count: int = 0
    p2_count: int = 0
    p3_count: int = 0
    stop_reason: str = ""
    reconciliation_required: bool = False
    diagnostics: tuple[str, ...] = ()
    publication_authorized: bool = False
    grants_merge_authority: bool = False

    def __post_init__(self) -> None:
        if self.outcome not in VALID_REVIEW_OUTCOMES:
            raise ValueError(f"invalid review outcome: {self.outcome!r}")
        if self.grants_merge_authority or self.publication_authorized:
            raise ValueError(
                "ACP result validation cannot self-grant merge or publication authority"
            )
        if self.accepted:
            if self.outcome not in {"PASS", "BLOCKED"} or self.gate_signal != self.outcome:
                raise ValueError("accepted review result must carry matching PASS/BLOCKED gate_signal")
        elif self.gate_signal is not None:
            raise ValueError("non-accepted review result must never carry a gate_signal")

    def to_metadata_dict(self) -> dict[str, Any]:
        """Return a metadata-only representation safe for local/Board diagnostics."""

        return {
            "accepted": self.accepted,
            "outcome": self.outcome,
            "gate_signal": self.gate_signal,
            "reason": self.reason,
            "job_id": self.job_id,
            "repository": self.repository,
            "expected_head_sha": self.expected_head_sha,
            "pr_number": self.pr_number,
            "schema": self.schema,
            "finding_counts": {
                "p0": self.p0_count,
                "p1": self.p1_count,
                "p2": self.p2_count,
                "p3": self.p3_count,
            },
            "stop_reason": self.stop_reason,
            "reconciliation_required": self.reconciliation_required,
            "provenance": self.provenance.to_dict(),
            "publication_authorized": False,
            "grants_merge_authority": False,
        }


@dataclass(frozen=True)
class AcpValidatedBuilderResult:
    """Result of validating an ACP builder run against Code Mower's contract.

    Builder results NEVER produce a review or merge gate signal.
    """

    accepted: bool
    delivered: bool
    outcome: str
    reason: str
    transition: str
    job_id: str
    repository: str
    expected_head_sha: str
    resulting_head_sha: str | None
    provenance: AcpProvenance
    schema: str = ""
    summary: str = ""
    stop_reason: str = ""
    reconciliation_required: bool = False
    delivery_outcome: DeliveryOutcome | None = None
    diagnostics: tuple[str, ...] = ()
    gate_signal: None = None
    grants_merge_authority: bool = False

    def __post_init__(self) -> None:
        if self.outcome not in VALID_BUILDER_OUTCOMES:
            raise ValueError(f"invalid builder outcome: {self.outcome!r}")
        if self.gate_signal is not None or self.grants_merge_authority:
            raise ValueError("ACP builder validation can never produce a gate signal or merge authority")
        if self.accepted != (self.outcome == "delivered" and self.delivered):
            raise ValueError("accepted builder result requires delivered=True and outcome='delivered'")

    def to_metadata_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "delivered": self.delivered,
            "outcome": self.outcome,
            "reason": self.reason,
            "transition": self.transition,
            "job_id": self.job_id,
            "repository": self.repository,
            "expected_head_sha": self.expected_head_sha,
            "resulting_head_sha": self.resulting_head_sha,
            "schema": self.schema,
            "stop_reason": self.stop_reason,
            "reconciliation_required": self.reconciliation_required,
            "provenance": self.provenance.to_dict(),
            "gate_signal": None,
            "grants_merge_authority": False,
        }


def _classify_error(
    error: BaseException | Mapping[str, Any],
) -> tuple[str, str, bool]:
    """Map an ACP runtime/transport error to (outcome, reason, reconciliation_required)."""

    if isinstance(error, AcpCancelledError):
        return "incomplete", "cancelled", bool(error.reconciliation_required)
    if isinstance(error, AcpPermissionPausedError):
        return "incomplete", "permission_paused", bool(error.reconciliation_required)
    if isinstance(error, AcpTimeoutError):
        return "unknown", "timeout", bool(error.reconciliation_required)
    if isinstance(error, AcpAuthRequiredError):
        return "failed", "auth_required", False
    if isinstance(error, AcpProtocolError):
        return "unknown", "protocol_error", bool(error.reconciliation_required)
    if isinstance(error, AcpTransportError):
        return "unknown", "disconnected", bool(error.reconciliation_required)
    if isinstance(error, AcpError):
        return "failed", error.code or "acp_error", bool(error.reconciliation_required)
    if isinstance(error, Mapping):
        code = _safe_text(error.get("code"), max_length=64).lower()
        reconcile = bool(error.get("reconciliation_required"))
        if "cancel" in code:
            return "incomplete", "cancelled", reconcile
        if "permission" in code:
            return "incomplete", "permission_paused", reconcile
        if "timeout" in code:
            return "unknown", "timeout", reconcile
        if "auth" in code:
            return "failed", "auth_required", reconcile
        if "protocol" in code:
            return "unknown", "protocol_error", reconcile
        if "transport" in code or "disconnect" in code or "eof" in code:
            return "unknown", "disconnected", reconcile
        return "failed", code or "runtime_error", reconcile
    return "failed", "runtime_error", False


def _prompt_field(
    prompt_result: AcpPromptResult | Mapping[str, Any] | None,
    name: str,
    default: Any = None,
) -> Any:
    if prompt_result is None:
        return default
    if isinstance(prompt_result, AcpPromptResult):
        return getattr(prompt_result, name, default)
    if isinstance(prompt_result, Mapping):
        return prompt_result.get(name, default)
    return default


_PROVIDER_SUFFIXES = (
    "-acp",
    "-cli",
    "-audit",
    "-review",
    "-build",
    "-code",
    "-cloud",
    "-bot",
)


def _canonical_provider_family(value: Any) -> str:
    """Resolve a provider/lane slug to its canonical vendor/product family."""

    slug = _normalize_slug(value)
    if not slug or slug == "unknown":
        return ""
    hyphen = slug.replace("_", "-")
    underscore = slug.replace("-", "_")

    if hyphen in PARTICIPANT_ALIASES:
        return _normalize_slug(PARTICIPANT_ALIASES[hyphen]).replace("_", "-")
    for key in (underscore, hyphen):
        lane = REFERENCE_PROVIDERS.get(key)
        if lane is not None:
            provider = _normalize_slug(getattr(lane, "provider", "")).replace("_", "-")
            if provider:
                return PARTICIPANT_ALIASES.get(provider, provider)

    candidate = hyphen
    changed = True
    while changed:
        changed = False
        if candidate in PARTICIPANT_ALIASES:
            candidate = _normalize_slug(PARTICIPANT_ALIASES[candidate]).replace("_", "-")
            changed = True
            continue
        for suffix in _PROVIDER_SUFFIXES:
            if candidate.endswith(suffix) and len(candidate) > len(suffix):
                candidate = candidate[: -len(suffix)]
                changed = True
                break
    return candidate


def _check_prompt_binding_and_stop_reason(
    prompt_result: AcpPromptResult | Mapping[str, Any] | None,
    *,
    expected_role: str,
    expected_job_id: str,
    expected_repository: str,
    expected_head_sha: str,
    expected_pr_number: int | None = None,
) -> tuple[str, str | None, str | None]:
    """Validate `binding_summary`, `stop_reason`, and stream truncation flags.

    Returns ``(stop_reason, failure_outcome, failure_reason)``.
    """

    if prompt_result is None:
        return "", None, None

    binding_summary = _prompt_field(prompt_result, "binding_summary")
    if binding_summary is None and isinstance(prompt_result, Mapping):
        binding_summary = prompt_result.get("binding")
    if binding_summary is not None and not isinstance(binding_summary, Mapping):
        return "", "failed", "invalid_prompt_binding"
    if isinstance(binding_summary, Mapping):
        raw_bound_role = binding_summary.get("role")
        if raw_bound_role is not None:
            if not isinstance(raw_bound_role, str):
                return "", "failed", "role_mismatch"
            bound_role = raw_bound_role.strip()
            if bound_role and bound_role != expected_role:
                return "", "failed", "role_mismatch"
        raw_bound_job_id = binding_summary.get("job_id")
        if raw_bound_job_id is not None:
            if not isinstance(raw_bound_job_id, str):
                return "", "failed", "job_id_mismatch"
            bound_job_id = raw_bound_job_id.strip()
            if bound_job_id and bound_job_id != expected_job_id:
                return "", "failed", "job_id_mismatch"
        for repo_key in ("repository", "repo"):
            if repo_key in binding_summary and binding_summary[repo_key] is not None:
                raw_bound_repo = binding_summary[repo_key]
                if not isinstance(raw_bound_repo, str):
                    return "", "failed", "repository_mismatch"
                if raw_bound_repo.strip():
                    norm_bound_repo = _normalize_repo(raw_bound_repo)
                    if norm_bound_repo is None or norm_bound_repo != expected_repository:
                        return "", "failed", "repository_mismatch"
        raw_bound_head = binding_summary.get("expected_head_sha")
        if raw_bound_head is not None:
            if not isinstance(raw_bound_head, str):
                return "", "failed", "head_sha_mismatch"
            bound_head = raw_bound_head.strip()
            if bound_head and bound_head != expected_head_sha:
                return "", "failed", "head_sha_mismatch"
        if "pr_number" in binding_summary and binding_summary["pr_number"] is not None:
            raw_bound_pr = binding_summary["pr_number"]
            if type(raw_bound_pr) is not int or raw_bound_pr <= 0:
                return "", "failed", "pr_number_mismatch"
            if expected_pr_number is not None and raw_bound_pr != expected_pr_number:
                return "", "failed", "pr_number_mismatch"

    raw_stop = _prompt_field(prompt_result, "stop_reason")
    stop_reason = raw_stop.strip().lower() if isinstance(raw_stop, str) else ""
    if not stop_reason:
        return "", "unknown", "missing_stop_reason"
    if stop_reason != "end_turn":
        mapped = _STOP_REASON_MAP.get(stop_reason)
        if mapped is not None:
            return stop_reason, mapped[0], mapped[1]
        return _safe_text(stop_reason, max_length=64), "unknown", "unsupported_stop_reason"

    dropped = _prompt_field(prompt_result, "dropped_updates", 0)
    if (
        isinstance(dropped, int)
        and not isinstance(dropped, bool)
        and dropped > 0
    ):
        return stop_reason, "incomplete", "stream_updates_dropped"

    updates_truncated = _prompt_field(prompt_result, "updates_truncated", False)
    dropped_retained = _prompt_field(prompt_result, "dropped_retained_updates", 0)
    if (
        updates_truncated is True
        or (
            isinstance(dropped_retained, int)
            and not isinstance(dropped_retained, bool)
            and dropped_retained > 0
        )
    ):
        return stop_reason, "incomplete", "stream_updates_truncated"

    return stop_reason, None, None


def _validate_reviewer_independence(
    provenance: AcpProvenance,
    *,
    excluded_contributors: Collection[str] | None,
    lineage: Any | None,
) -> str | None:
    """Enforce contributor exclusion and builder-lineage admission fail-closed."""

    product = provenance.agent_product
    canonical_product = _canonical_provider_family(product)
    excluded_list = excluded_contributors if excluded_contributors is not None else ()
    normalized_excluded = {
        slug for item in excluded_list if (slug := _normalize_slug(item))
    }
    canonical_excluded = {
        fam for item in excluded_list if (fam := _canonical_provider_family(item))
    }

    if lineage is not None:
        if not isinstance(lineage, builder_lineage.Lineage):
            return "invalid_builder_lineage"
        if not product or product == "unknown":
            return "unknown_reviewer_identity"
        try:
            admitted_exact = builder_lineage.admit(lineage, product)
            admitted_canonical = (
                builder_lineage.admit(lineage, canonical_product)
                if canonical_product and canonical_product != product
                else True
            )
        except builder_lineage.ContractError:
            return "reviewer_not_independent"
        lineage_families = {
            fam for contrib in lineage.contributors if (fam := _canonical_provider_family(contrib))
        }
        if (
            not admitted_exact
            or not admitted_canonical
            or (canonical_product and canonical_product in lineage_families)
        ):
            return "reviewer_not_independent"

    if excluded_contributors is not None:
        if not product or product == "unknown":
            return "unknown_reviewer_identity"
        if product in normalized_excluded or (
            canonical_product and canonical_product in canonical_excluded
        ):
            return "contributor_excluded"

    return None


def _validate_review_findings(
    raw_findings: Any,
    *,
    changed_files: set[str] | None,
) -> tuple[tuple[dict[str, Any], ...], dict[str, int], str | None]:
    if not isinstance(raw_findings, list):
        return (), {}, "malformed_findings"
    if len(raw_findings) > MAX_FINDINGS:
        return (), {}, "too_many_findings"

    counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    validated: list[dict[str, Any]] = []
    for index, item in enumerate(raw_findings):
        if not isinstance(item, dict):
            return (), {}, f"malformed_finding_{index}"
        key_err = require_exact_keys(item, set(_FINDING_KEYS), f"finding[{index}]")
        if key_err is not None:
            return (), {}, "malformed_findings"
        severity = item.get("severity")
        if not isinstance(severity, str) or severity not in VALID_FINDING_SEVERITIES:
            return (), {}, "invalid_finding_severity"
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            return (), {}, "invalid_finding_title"
        file_path = _normalize_relative_repo_path(item.get("file"))
        if file_path is None:
            return (), {}, "invalid_finding_file"
        if changed_files is not None and file_path not in changed_files:
            return (), {}, "finding_outside_changed_files"
        line = item.get("line")
        if type(line) is not int or line < 1:
            return (), {}, "invalid_finding_line"
        detail = item.get("detail")
        if not isinstance(detail, str) or not detail.strip():
            return (), {}, "invalid_finding_detail"

        counts[severity] += 1
        validated.append(
            {
                "severity": severity,
                "title": clip_text(title, MAX_FINDING_TITLE_CHARS),
                "file": file_path,
                "line": line,
                "detail": clip_text(detail, MAX_FINDING_DETAIL_CHARS),
            }
        )
    return tuple(validated), counts, None


def _validate_review_evidence(
    evidence: Any,
    *,
    expected_head_sha: str,
    changed_files: set[str] | None,
    verdict: str,
) -> str | None:
    if not isinstance(evidence, Mapping) or not evidence:
        return "missing_review_evidence"
    reviewed_head = _normalize_sha(evidence.get("reviewed_head_sha"))
    if reviewed_head != expected_head_sha:
        return "evidence_head_sha_mismatch"

    reviewed_files = evidence.get("reviewed_files")
    if not isinstance(reviewed_files, list):
        return "missing_reviewed_files_evidence"
    if len(reviewed_files) > MAX_EVIDENCE_FILES:
        return "too_many_reviewed_files"

    normalized_files: list[str] = []
    for raw_path in reviewed_files:
        norm = _normalize_relative_repo_path(raw_path)
        if norm is None:
            return "invalid_reviewed_file_evidence"
        normalized_files.append(norm)

    if changed_files is None:
        if not normalized_files:
            return "empty_reviewed_files_evidence"
    else:
        if changed_files and not normalized_files:
            return "empty_reviewed_files_evidence"
        if any(path not in changed_files for path in normalized_files):
            return "reviewed_file_outside_changed_files"
        if verdict == "PASS" and not changed_files.issubset(set(normalized_files)):
            return "incomplete_changed_file_coverage"
    return None


def validate_acp_review_verdict(
    *,
    job_id: str,
    repository: str,
    expected_head_sha: str,
    prompt_result: AcpPromptResult | Mapping[str, Any] | None = None,
    error: BaseException | Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | str | None = None,
    observed_head_sha: str | None = None,
    changed_files: Collection[str] | None = None,
    excluded_contributors: Collection[str] | None = None,
    lineage: Any | None = None,
    agent_product: str | None = None,
    model_id: str | None = None,
    adapter_version: str | None = None,
    pr_number: int | None = None,
) -> AcpValidatedReviewResult:
    """Validate an ACP reviewer run before accepting `PASS` or `BLOCKED`.

    Never produces `PASS` or `BLOCKED` from protocol completion (`end_turn`),
    completed tool calls, or unverified output. Any refusal, limit, cancel,
    disconnect, missing/mismatched commit SHA, unsupported schema, missing
    evidence, fixture payload, or contributor conflict fails closed with
    `accepted=False` and `gate_signal=None`.
    """

    provenance = extract_acp_provenance(
        prompt_result,
        role="reviewer",
        agent_product=agent_product,
        model_id=model_id,
        adapter_version=adapter_version,
    )
    clean_job_id = job_id.strip() if isinstance(job_id, str) else ""
    clean_repo = _normalize_repo(repository)
    clean_sha = _normalize_sha(expected_head_sha)

    def _reject(
        outcome: str,
        reason: str,
        *,
        schema: str = "",
        stop_reason: str = "",
        reconciliation_required: bool = False,
        diagnostics: tuple[str, ...] = (),
    ) -> AcpValidatedReviewResult:
        return AcpValidatedReviewResult(
            accepted=False,
            outcome=outcome,
            gate_signal=None,
            reason=reason,
            job_id=clean_job_id,
            repository=clean_repo or "",
            expected_head_sha=clean_sha or "",
            provenance=provenance,
            schema=schema,
            stop_reason=stop_reason,
            reconciliation_required=reconciliation_required,
            diagnostics=diagnostics,
            publication_authorized=False,
            grants_merge_authority=False,
        )

    if not clean_job_id or clean_repo is None or clean_sha is None:
        return _reject("failed", "invalid_expected_binding")

    if error is not None:
        err_outcome, err_reason, reconcile = _classify_error(error)
        return _reject(err_outcome, err_reason, reconciliation_required=reconcile)

    if prompt_result is None and payload is None:
        return _reject("unknown", "missing_result")

    if pr_number is not None and (type(pr_number) is not int or pr_number <= 0):
        return _reject("failed", "invalid_pr_number")

    expected_review_pr = pr_number
    if expected_review_pr is None and prompt_result is not None:
        raw_binding = _prompt_field(prompt_result, "binding_summary")
        if raw_binding is None and isinstance(prompt_result, Mapping):
            raw_binding = prompt_result.get("binding")
        if isinstance(raw_binding, Mapping):
            raw_b_pr = raw_binding.get("pr_number")
            if type(raw_b_pr) is int and raw_b_pr > 0:
                expected_review_pr = raw_b_pr

    stop_reason, stop_outcome, stop_fail_reason = _check_prompt_binding_and_stop_reason(
        prompt_result,
        expected_role="reviewer",
        expected_job_id=clean_job_id,
        expected_repository=clean_repo,
        expected_head_sha=clean_sha,
        expected_pr_number=expected_review_pr,
    )
    if stop_outcome is not None and stop_fail_reason is not None:
        return _reject(stop_outcome, stop_fail_reason, stop_reason=stop_reason)

    if observed_head_sha is not None and (
        not isinstance(observed_head_sha, str) or observed_head_sha.strip() != ""
    ):
        if _normalize_sha(observed_head_sha) != clean_sha:
            return _reject("failed", "observed_head_sha_mismatch", stop_reason=stop_reason)

    independence_error = _validate_reviewer_independence(
        provenance,
        excluded_contributors=excluded_contributors,
        lineage=lineage,
    )
    if independence_error is not None:
        return _reject("failed", independence_error, stop_reason=stop_reason)

    normalized_changed: set[str] | None = None
    if changed_files is not None:
        normalized_changed = set()
        for raw_path in changed_files:
            norm = _normalize_relative_repo_path(raw_path)
            if norm is None:
                return _reject("failed", "invalid_changed_files_input", stop_reason=stop_reason)
            normalized_changed.add(norm)

    raw_source = (
        payload if payload is not None else _prompt_field(prompt_result, "output_text", None)
    )
    parsed, parse_err = _parse_structured_payload(raw_source)
    if parsed is None:
        outcome = "incomplete" if parse_err == "missing_structured_result" else "unknown"
        return _reject(outcome, parse_err or "malformed_result", stop_reason=stop_reason)

    schema = parsed.get("schema")
    if not isinstance(schema, str) or schema not in SUPPORTED_ACP_REVIEW_SCHEMAS:
        return _reject(
            "unknown",
            "unsupported_schema",
            schema=schema if isinstance(schema, str) else "",
            stop_reason=stop_reason,
        )

    allowed_keys = _REVIEW_REQUIRED_KEYS | _REVIEW_OPTIONAL_KEYS
    missing = sorted(_REVIEW_REQUIRED_KEYS - set(parsed.keys()))
    extra = sorted(set(parsed.keys()) - allowed_keys)
    if missing or extra:
        return _reject(
            "unknown",
            "schema_key_mismatch",
            schema=schema,
            stop_reason=stop_reason,
            diagnostics=tuple(
                [*(f"missing:{k}" for k in missing), *(f"extra:{k}" for k in extra)]
            ),
        )

    if not isinstance(parsed.get("job_id"), str) or parsed["job_id"].strip() != clean_job_id:
        return _reject("failed", "job_id_mismatch", schema=schema, stop_reason=stop_reason)

    if _normalize_repo(parsed.get("repository")) != clean_repo:
        return _reject("failed", "repository_mismatch", schema=schema, stop_reason=stop_reason)

    if _normalize_sha(parsed.get("head_sha")) != clean_sha:
        return _reject("failed", "head_sha_mismatch", schema=schema, stop_reason=stop_reason)

    verified_pr_number: int | None = None
    if expected_review_pr is not None:
        if "pr_number" in parsed:
            if type(parsed["pr_number"]) is not int or parsed["pr_number"] != expected_review_pr:
                return _reject("failed", "pr_number_mismatch", schema=schema, stop_reason=stop_reason)
        verified_pr_number = expected_review_pr
    elif "pr_number" in parsed:
        raw_pr = parsed["pr_number"]
        if type(raw_pr) is not int or raw_pr <= 0:
            return _reject("failed", "invalid_pr_number", schema=schema, stop_reason=stop_reason)
        verified_pr_number = raw_pr

    raw_status = parsed.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return _reject("incomplete", "missing_completion_status", schema=schema, stop_reason=stop_reason)
    status = raw_status.strip().lower()
    if status != "completed":
        mapped = _NON_SUCCESS_RESULT_STATUS_MAP.get(status, ("unknown", "incomplete_status"))
        return _reject(mapped[0], mapped[1], schema=schema, stop_reason=stop_reason)

    raw_verdict = parsed.get("verdict")
    if not isinstance(raw_verdict, str):
        return _reject("unknown", "invalid_verdict", schema=schema, stop_reason=stop_reason)
    verdict = raw_verdict.strip().upper()
    if verdict not in {"PASS", "BLOCKED"}:
        return _reject("unknown", "unsupported_verdict", schema=schema, stop_reason=stop_reason)

    summary = parsed.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return _reject("incomplete", "missing_summary", schema=schema, stop_reason=stop_reason)

    effective_changed = normalized_changed if normalized_changed else None
    evidence_err = _validate_review_evidence(
        parsed.get("evidence"),
        expected_head_sha=clean_sha,
        changed_files=effective_changed,
        verdict=verdict,
    )
    if evidence_err is not None:
        return _reject("incomplete", evidence_err, schema=schema, stop_reason=stop_reason)

    findings, counts, findings_err = _validate_review_findings(
        parsed.get("findings"),
        changed_files=effective_changed,
    )
    if findings_err is not None:
        return _reject("unknown", findings_err, schema=schema, stop_reason=stop_reason)

    if is_fixture_structured_verdict(summary, list(findings)):
        return _reject("failed", "fixture_verdict_rejected", schema=schema, stop_reason=stop_reason)

    blocker_count = counts["P0"] + counts["P1"] + counts["P2"]
    if verdict == "PASS" and blocker_count > 0:
        return _reject(
            "unknown",
            "verdict_findings_contradiction",
            schema=schema,
            stop_reason=stop_reason,
        )
    if verdict == "BLOCKED" and blocker_count == 0:
        return _reject(
            "unknown",
            "blocked_without_blocker_findings",
            schema=schema,
            stop_reason=stop_reason,
        )

    # Require independent repository/lineage verification inputs before accepting
    # any PASS or BLOCKED review verdict or emitting a gate signal.
    missing_independent_inputs: list[str] = []
    if observed_head_sha is None or (
        isinstance(observed_head_sha, str) and not observed_head_sha.strip()
    ):
        missing_independent_inputs.append("missing:observed_head_sha")
    if normalized_changed is None or not normalized_changed:
        missing_independent_inputs.append("missing:changed_files")
    if lineage is None and excluded_contributors is None:
        missing_independent_inputs.append("missing:independence_evidence")
    if missing_independent_inputs:
        return _reject(
            "incomplete",
            "unverified_review_evidence",
            schema=schema,
            stop_reason=stop_reason,
            diagnostics=tuple(missing_independent_inputs),
        )

    return AcpValidatedReviewResult(
        accepted=True,
        outcome=verdict,
        gate_signal=verdict,
        reason="validated_review_verdict",
        job_id=clean_job_id,
        repository=clean_repo,
        expected_head_sha=clean_sha,
        provenance=provenance,
        schema=schema,
        pr_number=verified_pr_number,
        summary=clip_text(summary, MAX_SUMMARY_CHARS),
        findings=findings,
        p0_count=counts["P0"],
        p1_count=counts["P1"],
        p2_count=counts["P2"],
        p3_count=counts["P3"],
        stop_reason=stop_reason,
        reconciliation_required=False,
        diagnostics=(),
        publication_authorized=False,
        grants_merge_authority=False,
    )


def validate_acp_builder_result(
    *,
    job_id: str,
    repository: str,
    expected_head_sha: str,
    prompt_result: AcpPromptResult | Mapping[str, Any] | None = None,
    error: BaseException | Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | str | None = None,
    before_state: TargetState | None = None,
    after_state: TargetState | None = None,
    observed_head_sha: str | None = None,
    agent_product: str | None = None,
    model_id: str | None = None,
    adapter_version: str | None = None,
    pr_number: int | None = None,
) -> AcpValidatedBuilderResult:
    """Validate an ACP builder delivery against Code Mower's delivery contract.

    Connects ACP builder output to `lane_delivery.classify_delivery` (or an
    independently observed resulting commit SHA). Transport `end_turn` or
    self-reported output without verified commit/state evidence never succeeds.
    """

    provenance = extract_acp_provenance(
        prompt_result,
        role="builder",
        agent_product=agent_product,
        model_id=model_id,
        adapter_version=adapter_version,
    )
    clean_job_id = job_id.strip() if isinstance(job_id, str) else ""
    clean_repo = _normalize_repo(repository)
    clean_sha = _normalize_sha(expected_head_sha)

    def _reject(
        outcome: str,
        reason: str,
        *,
        transition: str = TRANSITION_NONE,
        resulting_head_sha: str | None = None,
        schema: str = "",
        stop_reason: str = "",
        reconciliation_required: bool = False,
        delivery_outcome: DeliveryOutcome | None = None,
        diagnostics: tuple[str, ...] = (),
    ) -> AcpValidatedBuilderResult:
        return AcpValidatedBuilderResult(
            accepted=False,
            delivered=False,
            outcome=outcome,
            reason=reason,
            transition=transition,
            job_id=clean_job_id,
            repository=clean_repo or "",
            expected_head_sha=clean_sha or "",
            resulting_head_sha=resulting_head_sha,
            provenance=provenance,
            schema=schema,
            stop_reason=stop_reason,
            reconciliation_required=reconciliation_required,
            delivery_outcome=delivery_outcome,
            diagnostics=diagnostics,
            gate_signal=None,
            grants_merge_authority=False,
        )

    if not clean_job_id or clean_repo is None or clean_sha is None:
        return _reject("failed", "invalid_expected_binding")

    if error is not None:
        err_outcome, err_reason, reconcile = _classify_error(error)
        return _reject(err_outcome, err_reason, reconciliation_required=reconcile)

    if prompt_result is None and payload is None:
        return _reject("unknown", "missing_result")

    if pr_number is not None and (type(pr_number) is not int or pr_number <= 0):
        return _reject("failed", "invalid_pr_number")

    expected_builder_pr = pr_number
    if expected_builder_pr is None and prompt_result is not None:
        raw_binding = _prompt_field(prompt_result, "binding_summary")
        if raw_binding is None and isinstance(prompt_result, Mapping):
            raw_binding = prompt_result.get("binding")
        if isinstance(raw_binding, Mapping):
            raw_b_pr = raw_binding.get("pr_number")
            if type(raw_b_pr) is int and raw_b_pr > 0:
                expected_builder_pr = raw_b_pr
    if (
        expected_builder_pr is None
        and before_state is not None
        and before_state.pr_number is not None
    ):
        parsed_before_pr = _parse_positive_int_like(before_state.pr_number)
        if parsed_before_pr is not None:
            expected_builder_pr = parsed_before_pr

    stop_reason, stop_outcome, stop_fail_reason = _check_prompt_binding_and_stop_reason(
        prompt_result,
        expected_role="builder",
        expected_job_id=clean_job_id,
        expected_repository=clean_repo,
        expected_head_sha=clean_sha,
        expected_pr_number=expected_builder_pr,
    )
    if stop_outcome is not None and stop_fail_reason is not None:
        return _reject(stop_outcome, stop_fail_reason, stop_reason=stop_reason)

    raw_source = (
        payload if payload is not None else _prompt_field(prompt_result, "output_text", None)
    )
    parsed, parse_err = _parse_structured_payload(raw_source)
    if parsed is None:
        outcome = "incomplete" if parse_err == "missing_structured_result" else "unknown"
        return _reject(outcome, parse_err or "malformed_result", stop_reason=stop_reason)

    schema = parsed.get("schema")
    if not isinstance(schema, str) or schema not in SUPPORTED_ACP_BUILDER_SCHEMAS:
        return _reject(
            "unknown",
            "unsupported_schema",
            schema=schema if isinstance(schema, str) else "",
            stop_reason=stop_reason,
        )

    allowed_keys = _BUILDER_REQUIRED_KEYS | _BUILDER_OPTIONAL_KEYS
    missing = sorted(_BUILDER_REQUIRED_KEYS - set(parsed.keys()))
    extra = sorted(set(parsed.keys()) - allowed_keys)
    if missing or extra:
        return _reject(
            "unknown",
            "schema_key_mismatch",
            schema=schema,
            stop_reason=stop_reason,
            diagnostics=tuple(
                [*(f"missing:{k}" for k in missing), *(f"extra:{k}" for k in extra)]
            ),
        )

    if not isinstance(parsed.get("job_id"), str) or parsed["job_id"].strip() != clean_job_id:
        return _reject("failed", "job_id_mismatch", schema=schema, stop_reason=stop_reason)

    if _normalize_repo(parsed.get("repository")) != clean_repo:
        return _reject("failed", "repository_mismatch", schema=schema, stop_reason=stop_reason)

    if _normalize_sha(parsed.get("expected_head_sha")) != clean_sha:
        return _reject("failed", "head_sha_mismatch", schema=schema, stop_reason=stop_reason)

    raw_status = parsed.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        return _reject(
            "incomplete",
            "missing_completion_status",
            schema=schema,
            stop_reason=stop_reason,
        )
    status = raw_status.strip().lower()
    if status != "completed":
        mapped = _NON_SUCCESS_RESULT_STATUS_MAP.get(status, ("unknown", "incomplete_status"))
        return _reject(mapped[0], mapped[1], schema=schema, stop_reason=stop_reason)

    summary = parsed.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return _reject("incomplete", "missing_summary", schema=schema, stop_reason=stop_reason)

    evidence = parsed.get("evidence")
    if not isinstance(evidence, Mapping) or not evidence:
        return _reject(
            "incomplete",
            "missing_delivery_evidence",
            schema=schema,
            stop_reason=stop_reason,
        )

    declared_outcome = ""
    if "declared_outcome" in parsed and parsed["declared_outcome"] is not None:
        if not isinstance(parsed["declared_outcome"], str):
            return _reject(
                "unknown",
                "invalid_declared_outcome",
                schema=schema,
                stop_reason=stop_reason,
            )
        declared_outcome = parsed["declared_outcome"].strip()
        if declared_outcome not in DECLARED_OUTCOMES:
            return _reject(
                "unknown",
                "invalid_declared_outcome",
                schema=schema,
                stop_reason=stop_reason,
            )

    has_explicit_commit = "commit_sha" in evidence and evidence["commit_sha"] is not None
    claimed_commit = _normalize_sha(evidence.get("commit_sha")) if has_explicit_commit else None
    if has_explicit_commit and claimed_commit is None:
        return _reject(
            "failed",
            "invalid_commit_sha",
            schema=schema,
            stop_reason=stop_reason,
        )

    if before_state is not None or after_state is not None:
        if before_state is None or after_state is None:
            return _reject(
                "unknown",
                "incomplete_target_state_pair",
                transition=TRANSITION_UNKNOWN,
                schema=schema,
                stop_reason=stop_reason,
            )
        for state in (before_state, after_state):
            for repo_attr in ("repository", "repo"):
                raw_state_repo = getattr(state, repo_attr, None)
                if raw_state_repo is not None:
                    if not isinstance(raw_state_repo, str):
                        return _reject(
                            "failed",
                            "repository_mismatch",
                            schema=schema,
                            stop_reason=stop_reason,
                        )
                    if raw_state_repo.strip():
                        norm_state_repo = _normalize_repo(raw_state_repo)
                        if norm_state_repo is None or norm_state_repo != clean_repo:
                            return _reject(
                                "failed",
                                "repository_mismatch",
                                schema=schema,
                                stop_reason=stop_reason,
                            )
        if expected_builder_pr is not None:
            before_kind = str(getattr(before_state, "kind", "") or "").strip().lower()
            after_kind = str(getattr(after_state, "kind", "") or "").strip().lower()
            before_pr = _parse_positive_int_like(getattr(before_state, "pr_number", ""))
            after_pr = _parse_positive_int_like(getattr(after_state, "pr_number", ""))
            before_num = _parse_positive_int_like(getattr(before_state, "number", ""))
            after_num = _parse_positive_int_like(getattr(after_state, "number", ""))
            if before_kind == "pr":
                if before_pr != expected_builder_pr or (
                    before_num is not None and before_num != expected_builder_pr
                ):
                    return _reject(
                        "failed",
                        "pr_number_mismatch",
                        schema=schema,
                        stop_reason=stop_reason,
                    )
            elif str(getattr(before_state, "pr_number", "") or "").strip():
                if before_pr != expected_builder_pr:
                    return _reject(
                        "failed",
                        "pr_number_mismatch",
                        schema=schema,
                        stop_reason=stop_reason,
                    )
            if after_pr != expected_builder_pr or (
                after_kind == "pr" and after_num is not None and after_num != expected_builder_pr
            ):
                return _reject(
                    "failed",
                    "pr_number_mismatch",
                    schema=schema,
                    stop_reason=stop_reason,
                )
        if before_state.head_sha and _normalize_sha(before_state.head_sha) != clean_sha:
            return _reject(
                "failed",
                "before_state_head_sha_mismatch",
                schema=schema,
                stop_reason=stop_reason,
            )
        try:
            delivery = classify_delivery(
                before_state,
                after_state,
                provider_exit=0,
                declared_outcome=declared_outcome,
                supervision_reason=SUPERVISION_COMPLETED,
            )
        except LaneDeliveryError:
            return _reject(
                "failed",
                "invalid_delivery_transition_input",
                transition=TRANSITION_UNKNOWN,
                schema=schema,
                stop_reason=stop_reason,
            )

        if not delivery.delivered or delivery.transition not in DELIVERING_TRANSITIONS:
            outcome = "unknown" if delivery.transition == TRANSITION_UNKNOWN else "incomplete"
            return _reject(
                outcome,
                delivery.reason,
                transition=delivery.transition,
                schema=schema,
                stop_reason=stop_reason,
                delivery_outcome=delivery,
            )

        if delivery.transition in {TRANSITION_PR_OPENED, TRANSITION_HEAD_ADVANCED}:
            observed_after = _normalize_sha(after_state.head_sha)
            if observed_after is None or claimed_commit != observed_after:
                return _reject(
                    "failed",
                    "commit_sha_mismatch",
                    transition=delivery.transition,
                    resulting_head_sha=observed_after,
                    schema=schema,
                    stop_reason=stop_reason,
                    delivery_outcome=delivery,
                )
            if observed_head_sha is not None and _normalize_sha(observed_head_sha) != observed_after:
                return _reject(
                    "failed",
                    "observed_head_sha_mismatch",
                    transition=delivery.transition,
                    resulting_head_sha=observed_after,
                    schema=schema,
                    stop_reason=stop_reason,
                    delivery_outcome=delivery,
                )
            resulting = observed_after
        else:
            # Validated no_change / owner_action transition (runner-owned comment/label).
            if after_state.head_sha:
                normalized_after = _normalize_sha(after_state.head_sha)
                if normalized_after is None:
                    return _reject(
                        "failed",
                        "invalid_after_state_head_sha",
                        transition=delivery.transition,
                        schema=schema,
                        stop_reason=stop_reason,
                        delivery_outcome=delivery,
                    )
                resulting = normalized_after
            else:
                resulting = clean_sha
            if observed_head_sha is not None and _normalize_sha(observed_head_sha) != resulting:
                return _reject(
                    "failed",
                    "observed_head_sha_mismatch",
                    transition=delivery.transition,
                    resulting_head_sha=resulting,
                    schema=schema,
                    stop_reason=stop_reason,
                    delivery_outcome=delivery,
                )
            if claimed_commit is not None and claimed_commit != resulting:
                return _reject(
                    "failed",
                    "commit_sha_mismatch",
                    transition=delivery.transition,
                    resulting_head_sha=resulting,
                    schema=schema,
                    stop_reason=stop_reason,
                    delivery_outcome=delivery,
                )

        return AcpValidatedBuilderResult(
            accepted=True,
            delivered=True,
            outcome="delivered",
            reason=delivery.reason,
            transition=delivery.transition,
            job_id=clean_job_id,
            repository=clean_repo,
            expected_head_sha=clean_sha,
            resulting_head_sha=resulting,
            provenance=provenance,
            schema=schema,
            summary=clip_text(summary, MAX_SUMMARY_CHARS),
            stop_reason=stop_reason,
            reconciliation_required=False,
            delivery_outcome=delivery,
            diagnostics=(),
            gate_signal=None,
            grants_merge_authority=False,
        )

    # Without TargetState snapshots, require an independently observed new commit SHA.
    if observed_head_sha is None:
        return _reject(
            "unknown",
            "unverified_delivery_evidence",
            transition=TRANSITION_UNKNOWN,
            schema=schema,
            stop_reason=stop_reason,
        )

    clean_observed = _normalize_sha(observed_head_sha)
    if clean_observed is None or claimed_commit is None:
        return _reject(
            "incomplete",
            "missing_commit_sha",
            transition=TRANSITION_NONE,
            schema=schema,
            stop_reason=stop_reason,
        )
    if claimed_commit != clean_observed:
        return _reject(
            "failed",
            "commit_sha_mismatch",
            transition=TRANSITION_NONE,
            resulting_head_sha=clean_observed,
            schema=schema,
            stop_reason=stop_reason,
        )
    if clean_observed == clean_sha:
        return _reject(
            "incomplete",
            "head_not_advanced",
            transition=TRANSITION_NONE,
            resulting_head_sha=clean_observed,
            schema=schema,
            stop_reason=stop_reason,
        )

    return AcpValidatedBuilderResult(
        accepted=True,
        delivered=True,
        outcome="delivered",
        reason="observed_commit_advance",
        transition=TRANSITION_HEAD_ADVANCED,
        job_id=clean_job_id,
        repository=clean_repo,
        expected_head_sha=clean_sha,
        resulting_head_sha=clean_observed,
        provenance=provenance,
        schema=schema,
        summary=clip_text(summary, MAX_SUMMARY_CHARS),
        stop_reason=stop_reason,
        reconciliation_required=False,
        delivery_outcome=None,
        diagnostics=(),
        gate_signal=None,
        grants_merge_authority=False,
    )


_AUDIT_STATE_COMMENT_RE = re.compile(
    r"<!--[^>]*AUDIT_STATE[^>]*-->",
    flags=re.IGNORECASE,
)
_AUDIT_REQUEUE_COMMENT_RE = re.compile(
    r"<!--[^>]*CODE_MOWER_AUDIT_REQUEUE[^>]*-->",
    flags=re.IGNORECASE,
)
_HEAD_SHA_LINE_RE = re.compile(
    r"(?i)\bhead\s+sha\s*:\s*`?([^\s`]+)`?",
)
_VERDICT_LINE_RE = re.compile(
    r"(?im)^\s*(?:#{1,6}\s*)?(?:[*_]{1,2})?"
    r"(?:verdict\s*(?:[*_]{1,2})?\s*:\s*(?:[*_]{1,2})?|"
    r"(?:[a-z0-9][a-z0-9 _.-]{0,40}\s+)?audit(?:\s+result)?\s*(?:[*_]{1,2})?\s*(?::|[-—–])\s*(?:[*_]{1,2})?)"
    r"`?(PASS|BLOCKED|UNKNOWN|INCOMPLETE|FAILED|FAIL|DONE)`?\b",
)


def _canonical_audit_state_trailer(lane_for_id: str, verdict: str) -> str:
    state = "done" if verdict == "PASS" else "blocked"
    prefix = f"{lane_for_id.replace('-', '_').upper()}_AUDIT_STATE"
    return f"<!-- {prefix}: {lane_for_id}-audit-{state} -->"


def _validate_artifact_comment_and_trailer(
    *,
    validated: AcpValidatedReviewResult,
    lane_for_id: str,
    pr_number: int,
    trailer: str,
    comment_body: str,
) -> str:
    """Fail closed if artifact `trailer` or `comment_body` disagrees with `validated`."""

    expected_trailer = _canonical_audit_state_trailer(lane_for_id, validated.outcome)
    if not isinstance(trailer, str) or "\n" in trailer or "\r" in trailer:
        raise ValueError(
            f"verdict artifact trailer must be a single-line canonical trailer ({expected_trailer!r})"
        )
    if trailer.strip() != expected_trailer:
        raise ValueError(
            f"verdict artifact trailer ({trailer.strip()!r}) does not match "
            f"canonical trailer ({expected_trailer!r}) for lane={lane_for_id!r} verdict={validated.outcome!r}"
        )

    if not isinstance(comment_body, str) or not comment_body.strip():
        raise ValueError("verdict artifact comment_body must be a non-empty string")
    try:
        comment_body.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("verdict artifact comment_body contains invalid UTF-8 surrogates") from exc

    if _AUDIT_REQUEUE_COMMENT_RE.search(comment_body):
        raise ValueError(
            "verdict artifact comment_body must not contain requeue markers for an accepted verdict"
        )

    state_comments = _AUDIT_STATE_COMMENT_RE.findall(comment_body)
    if len(state_comments) != 1 or state_comments[0] != expected_trailer:
        raise ValueError(
            "verdict artifact comment_body must contain exactly one canonical audit-state trailer "
            f"({expected_trailer!r}) with no conflicting trailers"
        )
    if comment_body.count(expected_trailer) != 1:
        raise ValueError(
            f"verdict artifact comment_body must contain canonical trailer ({expected_trailer!r}) exactly once"
        )

    expected_sha = validated.expected_head_sha.strip().lower()
    if not re.search(rf"(?<![0-9a-f]){re.escape(expected_sha)}(?![0-9a-f])", comment_body, re.IGNORECASE):
        raise ValueError(
            f"verdict artifact comment_body must include exact validated head_sha ({expected_sha})"
        )
    for match in _HEAD_SHA_LINE_RE.finditer(comment_body):
        mentioned_sha = match.group(1).strip().rstrip(".,;:")
        if mentioned_sha.lower() != expected_sha:
            raise ValueError(
                f"verdict artifact comment_body Head SHA ({mentioned_sha!r}) does not match "
                f"validated head_sha ({expected_sha!r})"
            )

    for match in _VERDICT_LINE_RE.finditer(comment_body):
        mentioned_verdict = match.group(1).upper()
        if mentioned_verdict != validated.outcome:
            raise ValueError(
                f"verdict artifact comment_body declares conflicting verdict ({mentioned_verdict!r}) "
                f"for validated outcome ({validated.outcome!r})"
            )

    if AUDIT_PUBLICATION_MARKER in comment_body:
        try:
            pub_meta = parse_audit_publication_metadata(comment_body)
        except Exception as exc:
            raise ValueError(f"verdict artifact comment_body has invalid publication metadata: {exc}") from exc
        if str(pub_meta.get("verdict") or "") != validated.outcome:
            raise ValueError("verdict artifact publication metadata verdict does not match validated outcome")
        if str(pub_meta.get("lane") or "") != lane_for_id:
            raise ValueError("verdict artifact publication metadata lane does not match lane_id")
        if str(pub_meta.get("repo") or "").strip().lower() != validated.repository.strip().lower():
            raise ValueError("verdict artifact publication metadata repo does not match validated repository")
        if pub_meta.get("pr_number") != pr_number:
            raise ValueError("verdict artifact publication metadata pr_number does not match pr_number")
        if (
            str(pub_meta.get("head_sha_start") or "").strip().lower() != expected_sha
            or str(pub_meta.get("head_sha_end") or "").strip().lower() != expected_sha
        ):
            raise ValueError("verdict artifact publication metadata head_sha does not match validated head_sha")

    return expected_trailer


def build_acp_verdict_artifact_payload(
    validated: AcpValidatedReviewResult,
    *,
    lane_id: str,
    pr_number: int,
    trailer: str,
    comment_body: str,
    duration_seconds: float | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Construct a Code Mower `auditVerdictArtifact.v1` payload after validation.

    Code Mower owns artifact creation and downstream authorized publication.
    Refuses non-accepted verdicts, enforces exact trailer/comment/head-SHA
    consistency with `validated`, and never includes raw ACP conversations.
    """

    if not isinstance(validated, AcpValidatedReviewResult):
        raise ValueError("validated review result is required")
    if not validated.accepted or validated.outcome not in {"PASS", "BLOCKED"}:
        raise ValueError(
            "refusing to create verdict artifact for non-accepted ACP review result"
        )
    if validated.gate_signal != validated.outcome:
        raise ValueError("verdict artifact requires matching validated gate_signal")
    normalized_repo = _normalize_repo(validated.repository)
    if normalized_repo is None:
        raise ValueError("verdict artifact requires a valid validated repository")
    normalized_head = _normalize_sha(validated.expected_head_sha)
    if normalized_head is None:
        raise ValueError("verdict artifact requires a valid validated expected_head_sha")
    if (
        not isinstance(lane_id, str)
        or not lane_id
        or lane_id != lane_id.strip()
        or not _SLUG_RE.fullmatch(lane_id)
    ):
        raise ValueError("verdict artifact lane_id must be a valid lowercase slug")
    lane_for_id = lane_id[:-len("-audit")] if lane_id.endswith("-audit") else lane_id
    if not lane_for_id or not _SLUG_RE.fullmatch(lane_for_id):
        raise ValueError("verdict artifact lane_id must contain a non-empty lane slug")
    if type(pr_number) is not int or pr_number <= 0:
        raise ValueError("verdict artifact pr_number must be a positive integer")
    if validated.pr_number is not None and pr_number != validated.pr_number:
        raise ValueError(
            f"verdict artifact pr_number ({pr_number}) does not match "
            f"validated pr_number ({validated.pr_number})"
        )
    if duration_seconds is not None:
        if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, (int, float)):
            raise ValueError("verdict artifact duration_seconds must be numeric")
        if not math.isfinite(float(duration_seconds)) or float(duration_seconds) < 0:
            raise ValueError("verdict artifact duration_seconds must be finite and non-negative")
    if created_at is not None:
        if not isinstance(created_at, str) or not created_at.strip():
            raise ValueError("verdict artifact created_at must be a non-empty string")
        try:
            created_at.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("verdict artifact created_at contains invalid UTF-8 surrogates") from exc

    canonical_trailer = _validate_artifact_comment_and_trailer(
        validated=validated,
        lane_for_id=lane_for_id,
        pr_number=pr_number,
        trailer=trailer,
        comment_body=comment_body,
    )

    timestamp = (
        created_at
        or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    prepped_findings: list[dict[str, Any]] = []
    for item in validated.findings:
        if not isinstance(item, Mapping):
            continue
        entry = dict(item)
        raw_id = entry.get("finding_id")
        if not (isinstance(raw_id, str) and raw_id.strip()):
            fid = stable_finding_id(
                lane_for_id,
                str(entry.get("title") or ""),
                str(entry.get("file") or ""),
            )
            if fid:
                entry["finding_id"] = fid
        prepped_findings.append(entry)
    sanitized_findings, findings_total, findings_truncated = (
        extract_sanitized_findings_with_metadata(
            {
                "findings": prepped_findings,
                "verdict": validated.outcome,
                "comment_body": "",
            }
        )
    )
    payload: dict[str, Any] = {
        "schema": VERDICT_ARTIFACT_SCHEMA,
        "lane_id": lane_id,
        "repo": normalized_repo,
        "pr_number": pr_number,
        "head_sha_start": normalized_head,
        "head_sha_end": normalized_head,
        "verdict": validated.outcome,
        "trailer": canonical_trailer,
        "comment_body": comment_body,
        "created_at": timestamp,
        "posted_comment_url": None,
        "findings": sanitized_findings,
        "findings_total": findings_total,
        "findings_truncated": findings_truncated,
        "acp_provenance": validated.provenance.to_dict(),
    }
    if duration_seconds is not None:
        payload["duration_seconds"] = round(float(duration_seconds), 3)
    return validate_audit_verdict_artifact_payload(payload)


__all__ = [
    "ACP_BUILDER_RESULT_SCHEMA",
    "ACP_REVIEW_RESULT_SCHEMA",
    "BLOCKER_SEVERITIES",
    "SUPPORTED_ACP_BUILDER_SCHEMAS",
    "SUPPORTED_ACP_REVIEW_SCHEMAS",
    "VALID_BUILDER_OUTCOMES",
    "VALID_FINDING_SEVERITIES",
    "VALID_REVIEW_OUTCOMES",
    "AcpProvenance",
    "AcpValidatedBuilderResult",
    "AcpValidatedReviewResult",
    "build_acp_verdict_artifact_payload",
    "extract_acp_provenance",
    "validate_acp_builder_result",
    "validate_acp_review_verdict",
]
