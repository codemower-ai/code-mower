"""Sanitized Board telemetry projection and deduplicated cost tracking for ACP.

Projects raw ACP v1 `session/update` streams and lifecycle transitions into
Code Mower's existing metadata-only Board and cloud event shapes without
introducing uncoordinated schemas or leaking private workspace content.

Key guarantees:
- Strict allowlist projection: only allowlisted tool categories/statuses,
  waiting-for-permission, cancellation, completion, timestamps, counts, and
  measured latency leave this boundary.
- Zero-leak privacy: source code, diffs, arbitrary tool titles, chat messages,
  reasoning, raw tool arguments/output, personal paths, credentials, and raw
  provider session IDs are discarded and rejected by defense-in-depth checks.
- Idempotent deduplication: duplicate, partial, and replayed notifications
  never double-count completed tool calls, lifecycle events, or cost.
- Explicit cumulative cost semantics: requires declared currency, scope,
  provenance, and observed/settled status; tracks monotonic deltas rather than
  summing cumulative snapshots; explicitly flags missing values, currency
  changes, and provider resets as unknown; and never confuses context-window
  `used`/`size` with input/output billing usage.
"""

from __future__ import annotations

import bisect
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import re
import uuid
from typing import Any

from ..cloud_client.bundle import validate_metadata_payload
from ..cloud_client.events import EVENT_SCHEMA as CLOUD_EVENT_SCHEMA
from ..cloud_client.events import validate_cloud_event
from ..remote_session import public_projection as remote_lifecycle_projection
from .errors import AcpCancelledError, AcpError, AcpPermissionPausedError
from .models import SUPPORTED_STOP_REASONS, AcpPromptResult, AcpUpdateEvent
from .validation import (
    AcpProvenance,
    AcpValidatedBuilderResult,
    AcpValidatedReviewResult,
    extract_acp_provenance,
)

BOARD_EVENT_SCHEMA = "code_mower.boardEvent.v1"
BOARD_OBSERVATION_REASONS = frozenset(
    {
        "approval_required",
        "user_input_required",
        "source_unavailable",
        "identity_unlinked",
        "stale_observation",
        "provider_failed",
        "provider_suspended",
        "cancelled",
        "changes_requested",
        "update_required",
        "ci_failed",
        "gate_failed",
        "review_stale",
        "review_requested",
        "review_in_progress",
        "ci_pending",
        "gate_pending",
        "human_review_required",
        "ready_to_merge",
    }
)

ALLOWED_TOOL_CATEGORIES = frozenset(
    {
        "read",
        "edit",
        "delete",
        "move",
        "search",
        "execute",
        "think",
        "fetch",
        "switch_mode",
        "other",
    }
)
ALLOWED_TOOL_STATUSES = frozenset(
    {"pending", "in_progress", "completed", "failed", "cancelled"}
)
DEFAULT_MAX_RETAINED_EVENTS = 512
DEFAULT_MAX_TRACKED_KEYS = 4096
DEFAULT_HEAD_PIN_KEYS = 1024


class _BoundedSequenceSet:
    """Memory-bounded set of positive integer sequence numbers using merged intervals.

    Contiguous sequence runs collapse into a single `(start, end)` interval in
    O(1) memory without falsely marking unseen lower sequences as seen. If a
    non-contiguous stream exceeds `max_entries` intervals, the first `head_pin`
    intervals (matching `AcpClient`'s head-retained replay prefix) and recent
    tail intervals are retained while evicting the oldest post-head interval.
    """

    def __init__(self, max_entries: int = DEFAULT_MAX_TRACKED_KEYS) -> None:
        self._max_entries = max_entries
        self._head_pin = min(max_entries // 2, DEFAULT_HEAD_PIN_KEYS)
        self._intervals: list[tuple[int, int]] = []
        self._starts: list[int] = []

    def __len__(self) -> int:
        return len(self._intervals)

    def __contains__(self, value: object) -> bool:
        if type(value) is not int:
            return False
        idx = bisect.bisect_right(self._starts, value) - 1
        if idx < 0:
            return False
        start, end = self._intervals[idx]
        return start <= value <= end

    def add(self, value: int) -> None:
        if type(value) is not int:
            return
        idx = bisect.bisect_right(self._starts, value) - 1
        if idx >= 0:
            start, end = self._intervals[idx]
            if start <= value <= end:
                return
            if value == end + 1:
                new_end = value
                if idx + 1 < len(self._intervals) and self._intervals[idx + 1][0] == value + 1:
                    new_end = self._intervals[idx + 1][1]
                    del self._intervals[idx + 1]
                    del self._starts[idx + 1]
                self._intervals[idx] = (start, new_end)
                return
        next_idx = idx + 1
        if next_idx < len(self._intervals) and self._intervals[next_idx][0] == value + 1:
            self._intervals[next_idx] = (value, self._intervals[next_idx][1])
            self._starts[next_idx] = value
            return
        self._intervals.insert(next_idx, (value, value))
        self._starts.insert(next_idx, value)
        if len(self._intervals) > self._max_entries:
            evict_idx = self._head_pin if self._head_pin < len(self._intervals) - 1 else 0
            del self._intervals[evict_idx]
            del self._starts[evict_idx]


class _HeadPinnedKeySet:
    """Bounded membership set pinning the first `head_pin` keys plus an LRU tail."""

    def __init__(self, max_entries: int = DEFAULT_MAX_TRACKED_KEYS) -> None:
        self._max_entries = max_entries
        self._head_pin = min(max_entries // 2, DEFAULT_HEAD_PIN_KEYS)
        self._head: set[Any] = set()
        self._tail: OrderedDict[Any, None] = OrderedDict()

    def __len__(self) -> int:
        return len(self._head) + len(self._tail)

    def __contains__(self, key: object) -> bool:
        return key in self._head or key in self._tail

    def add(self, key: Any) -> None:
        if key in self._head:
            return
        if key in self._tail:
            self._tail.move_to_end(key)
            return
        if len(self._head) < self._head_pin:
            self._head.add(key)
            return
        tail_cap = max(0, self._max_entries - len(self._head))
        if tail_cap == 0:
            return
        self._tail[key] = None
        while len(self._tail) > tail_cap:
            self._tail.popitem(last=False)


class _HeadPinnedCountStore:
    """Bounded key->count map pinning the first `head_pin` unique keys plus an LRU tail."""

    def __init__(self, max_entries: int = DEFAULT_MAX_TRACKED_KEYS) -> None:
        self._max_entries = max_entries
        self._head_pin = min(max_entries // 2, DEFAULT_HEAD_PIN_KEYS)
        self._head_admitted: int = 0
        self._head: dict[Any, int] = {}
        self._tail: OrderedDict[Any, int] = OrderedDict()

    def __len__(self) -> int:
        return len(self._head) + len(self._tail)

    def get(self, key: Any, default: int = 0) -> int:
        if key in self._head:
            return self._head[key]
        return self._tail.get(key, default)

    def increment(self, key: Any) -> None:
        if key in self._head:
            self._head[key] += 1
            return
        if key in self._tail:
            self._tail[key] += 1
            self._tail.move_to_end(key)
            return
        if self._head_admitted < self._head_pin and len(self._head) < self._head_pin:
            self._head[key] = 1
            self._head_admitted += 1
            return
        tail_cap = max(0, self._max_entries - len(self._head))
        if tail_cap == 0:
            return
        self._tail[key] = 1
        while len(self._tail) > tail_cap:
            self._tail.popitem(last=False)

    def decrement(self, key: Any) -> bool:
        if key in self._head:
            remaining = self._head[key] - 1
            if remaining <= 0:
                del self._head[key]
            else:
                self._head[key] = remaining
            return True
        if key in self._tail:
            remaining = self._tail[key] - 1
            if remaining <= 0:
                del self._tail[key]
            else:
                self._tail[key] = remaining
            return True
        return False

    def snapshot_dict(self) -> dict[Any, int]:
        merged = dict(self._head)
        merged.update(self._tail)
        return merged


def _bounded_key_add(store: OrderedDict[Any, None], key: Any, max_size: int) -> None:
    if key in store:
        store.move_to_end(key)
        return
    store[key] = None
    while len(store) > max_size:
        store.popitem(last=False)


def _bounded_dict_set(store: OrderedDict[Any, Any], key: Any, value: Any, max_size: int) -> None:
    store[key] = value
    store.move_to_end(key)
    while len(store) > max_size:
        store.popitem(last=False)


class _CompactKeyBloomFilter:
    """Fixed-memory Bloom filter for evicted tool-call IDs (zero false negatives).

    Uses 32 KiB (262,144 bits) and 4 independent 32-bit slices from one
    SHA-256 digest: constant O(1) memory with < 0.03% false-positive rate
    up to 16,384 evicted keys and zero false negatives.
    """

    _BYTE_SIZE = 32_768
    _BIT_SIZE = _BYTE_SIZE * 8
    _BIT_MASK = _BIT_SIZE - 1
    _SAFE_CAPACITY = 16_384

    def __init__(self) -> None:
        self._bits = bytearray(self._BYTE_SIZE)
        self._count = 0

    @classmethod
    def _positions(cls, key: str) -> tuple[int, int, int, int]:
        digest = hashlib.sha256(_safe_utf8_bytes(key)).digest()
        return (
            int.from_bytes(digest[0:4], "big") & cls._BIT_MASK,
            int.from_bytes(digest[4:8], "big") & cls._BIT_MASK,
            int.from_bytes(digest[8:12], "big") & cls._BIT_MASK,
            int.from_bytes(digest[12:16], "big") & cls._BIT_MASK,
        )

    def add(self, key: str) -> None:
        for pos in self._positions(key):
            self._bits[pos >> 3] |= 1 << (pos & 7)
        self._count += 1

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return all(
            bool(self._bits[pos >> 3] & (1 << (pos & 7)))
            for pos in self._positions(key)
        )

    @property
    def saturated(self) -> bool:
        return self._count > self._SAFE_CAPACITY
TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_TOOL_STATUS_RANK: dict[str, int] = {
    "unknown": 0,
    "pending": 1,
    "in_progress": 2,
    "completed": 3,
    "failed": 3,
    "cancelled": 3,
}

ALLOWED_COST_SCOPES = frozenset({"session", "turn", "run"})
ALLOWED_COST_SETTLEMENTS = frozenset({"observed", "settled"})
ALLOWED_COST_PROVENANCES = frozenset(
    {"acp_usage_update", "provider_reported", "provider_settled"}
)
ALLOWED_TRANSPORT_WIRES = frozenset({"acp_stdio", "acp_http", "acp_ws", "acp"})
ALLOWED_STOP_REASONS = SUPPORTED_STOP_REASONS
ALLOWED_ERROR_CODES = frozenset(
    {
        "acp_error",
        "acp_config_error",
        "acp_transport_error",
        "acp_protocol_error",
        "acp_timeout_error",
        "acp_auth_required",
        "acp_unsupported_version",
        "acp_unsupported_capability",
        "acp_permission_paused",
        "acp_cancelled",
        "runtime_error",
    }
)
_TERMINAL_PHASES = frozenset({"implementation_complete", "failed", "cancelled"})
_TERMINAL_LIFECYCLE_STATES = frozenset({"complete", "failed", "terminated", "archived"})
_STREAM_CHUNK_KINDS = frozenset(
    {"agent_message_chunk", "user_message_chunk", "agent_thought_chunk", "reasoning_chunk"}
)
_COST_QUANTUM = Decimal("0.000001")
MAX_SUPPORTED_COST_AMOUNT = Decimal("1000000000")

# Active ISO-4217 circulating currency codes (excludes synthetic/test/unassigned
# codes such as ABC, ZZZ, XXX, XTS).
ISO_4217_CURRENCY_CODES = frozenset(
    {
        "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN",
        "BAM", "BBD", "BDT", "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BRL",
        "BSD", "BTN", "BWP", "BYN", "BZD", "CAD", "CDF", "CHF", "CLP", "CNY",
        "COP", "CRC", "CUP", "CVE", "CZK", "DJF", "DKK", "DOP", "DZD", "EGP",
        "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL", "GHS", "GIP", "GMD",
        "GNF", "GTQ", "GYD", "HKD", "HNL", "HTG", "HUF", "IDR", "ILS", "INR",
        "IQD", "IRR", "ISK", "JMD", "JOD", "JPY", "KES", "KGS", "KHR", "KMF",
        "KPW", "KRW", "KWD", "KYD", "KZT", "LAK", "LBP", "LKR", "LRD", "LSL",
        "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU", "MUR",
        "MVR", "MWK", "MXN", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK", "NPR",
        "NZD", "OMR", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG", "QAR",
        "RON", "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK", "SGD",
        "SHP", "SLE", "SOS", "SRD", "SSP", "STN", "SVC", "SYP", "SZL", "THB",
        "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "UGX",
        "USD", "UYU", "UZS", "VED", "VES", "VND", "VUV", "WST", "XAF", "XCD",
        "XCG", "XDR", "XOF", "XPF", "YER", "ZAR", "ZMW", "ZWG",
    }
)
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]*[A-Za-z0-9][A-Za-z0-9_.-]*$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,127}$")
_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")
_SAFE_PROVENANCE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+-]{0,63}$")

_PRIVACY_VALUE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("newline", re.compile(r"[\r\n]")),
    ("unix_home_path", re.compile(r"(?:^|\s|['\"])/(?:Users|home)/[^/\s]+", re.IGNORECASE)),
    ("private_tmp_path", re.compile("/private" + "/tmp/", re.IGNORECASE)),
    ("tilde_path", re.compile(r"(?:^|\s)~/\S+")),
    ("windows_path", re.compile(r"(?:^|\s)[A-Za-z]:\\")),
    ("diff_header", re.compile(r"diff --git ", re.IGNORECASE)),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b", re.IGNORECASE)),
)


class AcpTelemetryPrivacyError(ValueError):
    """Raised if a projected telemetry payload violates privacy invariants."""


def _utc_now(now: datetime | None = None) -> datetime:
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _try_parse_timestamp(value: datetime | str | None) -> datetime | None:
    if isinstance(value, datetime):
        try:
            return _utc_now(value)
        except (ValueError, OverflowError):
            return None
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return _utc_now(parsed)
        except (ValueError, OverflowError):
            return None
    return None


def _parse_timestamp(value: datetime | str | None, *, fallback: datetime | None = None) -> datetime:
    parsed = _try_parse_timestamp(value)
    if parsed is not None:
        return parsed
    return _utc_now(fallback)


def _normalize_tool_category(raw_kind: Any) -> str:
    if not isinstance(raw_kind, str):
        return "other"
    normalized = raw_kind.strip().lower().replace("-", "_").replace(" ", "_")
    return normalized if normalized in ALLOWED_TOOL_CATEGORIES else "other"


def _normalize_tool_status(raw_status: Any) -> str:
    if not isinstance(raw_status, str):
        return "unknown"
    normalized = raw_status.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized == "canceled":
        normalized = "cancelled"
    return normalized if normalized in ALLOWED_TOOL_STATUSES else "unknown"


def _normalize_stop_reason(raw_stop: Any) -> str:
    if not isinstance(raw_stop, str):
        return "unknown"
    normalized = raw_stop.strip().lower()
    if normalized == "canceled":
        normalized = "cancelled"
    return normalized if normalized in ALLOWED_STOP_REASONS else "unknown"


def _normalize_error_code(error: BaseException) -> str:
    if isinstance(error, AcpError):
        raw = error.code.strip().lower() if isinstance(error.code, str) else ""
        return raw if raw in ALLOWED_ERROR_CODES else "acp_error"
    return "runtime_error"


def _normalize_telemetry_identifier(value: Any, *, default: str = "unknown") -> str:
    if isinstance(value, str):
        clean = value.strip()
        if _IDENTIFIER_RE.fullmatch(clean):
            return clean
    return default


def _sanitize_provenance_token(value: Any, *, default: str = "unknown") -> str:
    """Allow only compact token/version/model identifiers in emitted telemetry."""

    if not isinstance(value, str):
        return default
    clean = value.strip()
    if (
        not clean
        or not _SAFE_PROVENANCE_TOKEN_RE.fullmatch(clean)
        or "://" in clean
        or ".." in clean
        or any(pattern.search(clean) for _, pattern in _PRIVACY_VALUE_RULES)
    ):
        return default
    return clean


def _safe_utf8_bytes(text: str) -> bytes:
    """Encode text for hashing without failing on lone Unicode surrogates."""

    return text.encode("utf-8", errors="backslashreplace")


def _sanitize_telemetry_job_id(exact_job_id: str) -> str:
    if _SAFE_JOB_ID_RE.fullmatch(exact_job_id) and not any(
        pattern.search(exact_job_id) for _, pattern in _PRIVACY_VALUE_RULES
    ):
        return exact_job_id
    digest = hashlib.sha256(_safe_utf8_bytes(exact_job_id)).hexdigest()[:32]
    return f"acp-job-{digest}"


def _parse_nonnegative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _parse_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        try:
            parsed = Decimal(str(value))
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, str) and value.strip():
        try:
            parsed = Decimal(value.strip())
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    return None


def _validate_supported_cost(amount: Decimal) -> Decimal | None:
    """Validate an unrounded Decimal cost amount while preserving full precision."""

    if not amount.is_finite() or amount < Decimal("0") or amount > MAX_SUPPORTED_COST_AMOUNT:
        return None
    if not math.isfinite(float(amount)):
        return None
    if _quantize_supported_cost(amount) is None:
        return None
    return Decimal("0") if amount == Decimal("0") else amount.normalize()


def _quantize_supported_cost(amount: Decimal) -> Decimal | None:
    if not amount.is_finite() or amount < Decimal("0") or amount > MAX_SUPPORTED_COST_AMOUNT:
        return None
    try:
        quantized = amount.quantize(_COST_QUANTUM)
    except InvalidOperation:
        return None
    if not quantized.is_finite() or not math.isfinite(float(quantized)):
        return None
    return quantized


def assert_sanitized_telemetry_payload(payload: Any) -> None:
    """Verify a projected telemetry dict obeys all Code Mower privacy rules."""

    validate_metadata_payload(payload)
    _scan_privacy_values(payload, path="$")


def _scan_privacy_values(value: Any, *, path: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            _scan_privacy_values(item, path=f"{path}.{key}")
        return
    if isinstance(value, list):
        for idx, item in enumerate(value):
            _scan_privacy_values(item, path=f"{path}[{idx}]")
        return
    if isinstance(value, str):
        for rule_name, pattern in _PRIVACY_VALUE_RULES:
            if pattern.search(value):
                raise AcpTelemetryPrivacyError(
                    f"projected telemetry failed privacy check {rule_name!r} at {path}"
                )


@dataclass(frozen=True)
class AcpCostObservationResult:
    """Outcome of recording a single ACP `usage_update` cost observation."""

    recorded: bool
    deduplicated: bool
    status: str
    currency: str | None
    cumulative_amount: Decimal | None
    delta: Decimal | None
    anomaly: str | None = None
    superseded: bool = False


class AcpCostTracker:
    """Explicit cumulative-cost tracker for ACP `usage_update` streams.

    Rules enforced:
    - Never sums cumulative cost snapshots across updates; tracks latest
      monotonic cumulative snapshot and computes per-update monotonic deltas.
    - Requires declared ISO-4217 `currency`, `scope`, `provenance`, and
      `settlement` (`observed` or `settled`).
    - Explicitly flags missing values, currency changes, and provider resets
      as `unknown` (`cumulative_amount=None`).
    - Tracks context-window `used`/`size` separately and NEVER conflates them
      with input/output billing usage.
    """

    def __init__(
        self,
        *,
        default_scope: str = "session",
        default_provenance: str = "acp_usage_update",
        default_settlement: str = "observed",
        max_tracked_keys: int = DEFAULT_MAX_TRACKED_KEYS,
    ) -> None:
        if default_scope not in ALLOWED_COST_SCOPES:
            raise ValueError(f"default_scope must be one of {sorted(ALLOWED_COST_SCOPES)}")
        if default_provenance not in ALLOWED_COST_PROVENANCES:
            raise ValueError(
                f"default_provenance must be one of {sorted(ALLOWED_COST_PROVENANCES)}"
            )
        if default_settlement not in ALLOWED_COST_SETTLEMENTS:
            raise ValueError(
                f"default_settlement must be one of {sorted(ALLOWED_COST_SETTLEMENTS)}"
            )
        if type(max_tracked_keys) is not int or max_tracked_keys <= 0:
            raise ValueError("max_tracked_keys must be a positive integer")
        self._default_scope = default_scope
        self._default_provenance = default_provenance
        self._default_settlement = default_settlement
        self._max_tracked_keys = max_tracked_keys

        self._status: str = "unknown"
        self._currency: str | None = None
        self._scope: str | None = None
        self._provenance: str | None = None
        self._settlement: str | None = None
        self._cumulative_amount: Decimal | None = None
        self._last_delta: Decimal | None = None
        self._delta_sum: Decimal = Decimal("0")
        self._updates_observed: int = 0
        self._missing_cost_updates: int = 0
        self._currency_changed: bool = False
        self._provider_reset_detected: bool = False
        self._corrupted: bool = False
        self._current_cost_missing: bool = False
        self._anomalies: list[str] = []
        self._seen_keys: _HeadPinnedKeySet = _HeadPinnedKeySet(max_tracked_keys)
        self._seen_notification_ids: _HeadPinnedKeySet = _HeadPinnedKeySet(max_tracked_keys)
        self._seen_sequences: _BoundedSequenceSet = _BoundedSequenceSet(max_tracked_keys)
        self._max_cost_sequence: int | None = None
        self._seen_usage_payload_digests: _HeadPinnedKeySet = _HeadPinnedKeySet(max_tracked_keys)
        self._unkeyed_usage_payload_counts: _HeadPinnedCountStore = _HeadPinnedCountStore(
            max_tracked_keys
        )

        self._context_window_used: int | None = None
        self._context_window_size: int | None = None

    def _merge_prefix_anomalies(self, prefix_tracker: "AcpCostTracker") -> None:
        """Propagate anomalies detected while validating a superseded replay prefix."""

        if prefix_tracker._corrupted:
            if prefix_tracker._currency_changed:
                self._currency_changed = True
                self._currency = None
            if prefix_tracker._provider_reset_detected:
                self._provider_reset_detected = True
            for code in prefix_tracker._anomalies or ("cost_unknown",):
                self._record_anomaly(code, corrupt_total=True)
            return

        if (
            prefix_tracker._currency is not None
            and self._currency is not None
            and prefix_tracker._currency != self._currency
        ):
            self._currency_changed = True
            self._currency = None
            self._record_anomaly("currency_changed", corrupt_total=True)
            return

        if (
            prefix_tracker._scope is not None
            and self._scope is not None
            and prefix_tracker._scope != self._scope
        ):
            self._record_anomaly("scope_changed", corrupt_total=True)
            return

        if (
            prefix_tracker._cumulative_amount is not None
            and self._cumulative_amount is not None
            and prefix_tracker._cumulative_amount > self._cumulative_amount
        ):
            self._provider_reset_detected = True
            self._record_anomaly("provider_reset", corrupt_total=True)
            return

        if (
            not self._corrupted
            and not self._current_cost_missing
            and not prefix_tracker._current_cost_missing
            and prefix_tracker._cumulative_amount is not None
            and self._cumulative_amount is not None
            and prefix_tracker._cumulative_amount == self._cumulative_amount
            and prefix_tracker._currency == self._currency
            and prefix_tracker._scope == self._scope
            and prefix_tracker._status == "settled"
        ):
            if self._status != "settled":
                self._status = "settled"
                self._settlement = "settled"
                self._provenance = prefix_tracker._provenance
            elif (
                prefix_tracker._provenance == "provider_settled"
                and self._provenance != "provider_settled"
            ):
                self._provenance = "provider_settled"

    def _record_anomaly(self, code: str, *, corrupt_total: bool = False) -> None:
        if code not in self._anomalies:
            self._anomalies.append(code)
        if corrupt_total:
            self._corrupted = True
            self._status = "unknown"
            self._cumulative_amount = None
            self._last_delta = None

    def _is_valid_cost_payload(
        self,
        raw_cost: Any,
        *,
        scope: str | None = None,
        provenance: str | None = None,
        settlement: str | None = None,
    ) -> bool:
        if not isinstance(raw_cost, Mapping):
            return False
        raw_amount = raw_cost.get("amount")
        if raw_amount is None:
            return False
        amount = _parse_decimal(raw_amount)
        if amount is None or amount < Decimal("0") or _validate_supported_cost(amount) is None:
            return False
        raw_currency = raw_cost.get("currency")
        currency = raw_currency.strip().upper() if isinstance(raw_currency, str) else ""
        if not currency or currency not in ISO_4217_CURRENCY_CODES:
            return False
        if self._currency is not None and currency != self._currency:
            return False
        resolved_scope = (
            raw_cost.get("scope")
            if "scope" in raw_cost
            else (scope if scope is not None else self._default_scope)
        )
        if not isinstance(resolved_scope, str) or resolved_scope not in ALLOWED_COST_SCOPES:
            return False
        if self._scope is not None and resolved_scope != self._scope:
            return False
        resolved_provenance = (
            raw_cost.get("provenance")
            if "provenance" in raw_cost
            else (provenance if provenance is not None else self._default_provenance)
        )
        if (
            not isinstance(resolved_provenance, str)
            or resolved_provenance not in ALLOWED_COST_PROVENANCES
        ):
            return False
        resolved_settlement = (
            raw_cost.get("settlement")
            if "settlement" in raw_cost
            else (settlement if settlement is not None else self._default_settlement)
        )
        return isinstance(resolved_settlement, str) and resolved_settlement in ALLOWED_COST_SETTLEMENTS

    def _deduplicated_result(self) -> AcpCostObservationResult:
        current_valid = (
            not self._corrupted
            and not self._current_cost_missing
            and self._cumulative_amount is not None
        )
        return AcpCostObservationResult(
            recorded=False,
            deduplicated=True,
            status=self._status if current_valid else "unknown",
            currency=self._currency if current_valid else None,
            cumulative_amount=self._cumulative_amount if current_valid else None,
            delta=Decimal("0") if current_valid else None,
        )

    def _canonical_usage_payload_digest(
        self,
        payload: Mapping[str, Any],
        *,
        scope: str | None = None,
        provenance: str | None = None,
        settlement: str | None = None,
    ) -> str:
        """Hash any usage payload (valid, missing, or invalid cost) canonically.

        Strips transport envelope ID keys so raw live mappings and sequenced
        `AcpUpdateEvent` replays of the exact same usage payload hash identically.
        """

        normalized_payload = {
            key: value
            for key, value in payload.items()
            if key
            not in {
                "sequence",
                "notificationId",
                "notification_id",
                "eventId",
                "event_id",
                "updateId",
                "update_id",
            }
        }
        raw_cost = payload.get("cost")
        if isinstance(raw_cost, Mapping):
            normalized_cost = dict(raw_cost)
            raw_amount = raw_cost.get("amount")
            parsed_amount = _parse_decimal(raw_amount) if raw_amount is not None else None
            validated_amount = (
                _validate_supported_cost(parsed_amount) if parsed_amount is not None else None
            )
            if validated_amount is not None:
                normalized_cost["amount"] = str(validated_amount)
            raw_currency = raw_cost.get("currency")
            if isinstance(raw_currency, str) and raw_currency.strip():
                normalized_cost["currency"] = raw_currency.strip().upper()
            normalized_cost["scope"] = (
                raw_cost.get("scope")
                if "scope" in raw_cost
                else (scope if scope is not None else self._default_scope)
            )
            normalized_cost["provenance"] = (
                raw_cost.get("provenance")
                if "provenance" in raw_cost
                else (provenance if provenance is not None else self._default_provenance)
            )
            normalized_cost["settlement"] = (
                raw_cost.get("settlement")
                if "settlement" in raw_cost
                else (settlement if settlement is not None else self._default_settlement)
            )
            normalized_payload["cost"] = normalized_cost
        return hashlib.sha256(
            _safe_utf8_bytes(json.dumps(normalized_payload, sort_keys=True, default=str))
        ).hexdigest()

    def _record_live_unkeyed_digest(
        self,
        payload: Mapping[str, Any],
        *,
        scope: str | None = None,
        provenance: str | None = None,
        settlement: str | None = None,
    ) -> None:
        digest = self._canonical_usage_payload_digest(
            payload,
            scope=scope,
            provenance=provenance,
            settlement=settlement,
        )
        self._unkeyed_usage_payload_counts.increment(digest)

    def record_usage_update(
        self,
        payload: Mapping[str, Any],
        *,
        dedupe_key: str | None = None,
        notification_id: str | None = None,
        sequence: int | None = None,
        scope: str | None = None,
        provenance: str | None = None,
        settlement: str | None = None,
        _reconcile_unkeyed: bool = False,
        _already_recorded_unkeyed: bool = False,
        _superseded_replay: bool = False,
    ) -> AcpCostObservationResult:
        """Ingest one ACP `usage_update` payload safely and idempotently."""

        payload_digest = self._canonical_usage_payload_digest(
            payload,
            scope=scope,
            provenance=provenance,
            settlement=settlement,
        )
        has_explicit_id = (
            dedupe_key is not None or notification_id is not None or sequence is not None
        )
        if not has_explicit_id and not _reconcile_unkeyed and not _already_recorded_unkeyed:
            self._unkeyed_usage_payload_counts.increment(payload_digest)
        result = self._record_cost_update(
            payload,
            payload_digest=payload_digest,
            has_explicit_id=has_explicit_id,
            dedupe_key=dedupe_key,
            notification_id=notification_id,
            sequence=sequence,
            scope=scope,
            provenance=provenance,
            settlement=settlement,
            _reconcile_unkeyed=_reconcile_unkeyed,
            _superseded_replay=_superseded_replay,
        )
        # Context window occupancy is explicitly NOT billing usage and stays
        # independent of cost validity/corruption, while skipping deduplicated
        # and superseded historical replays.
        if not result.deduplicated and not result.superseded:
            used = _parse_nonnegative_int(payload.get("used"))
            size = _parse_nonnegative_int(payload.get("size"))
            if used is not None:
                self._context_window_used = used
            if size is not None:
                self._context_window_size = size
        return result

    def _record_cost_update(
        self,
        payload: Mapping[str, Any],
        *,
        payload_digest: str,
        has_explicit_id: bool,
        dedupe_key: str | None = None,
        notification_id: str | None = None,
        sequence: int | None = None,
        scope: str | None = None,
        provenance: str | None = None,
        settlement: str | None = None,
        _reconcile_unkeyed: bool = False,
        _superseded_replay: bool = False,
    ) -> AcpCostObservationResult:
        is_dup = False
        if dedupe_key is not None:
            if dedupe_key in self._seen_keys:
                is_dup = True
            self._seen_keys.add(dedupe_key)
        if notification_id is not None:
            if notification_id in self._seen_notification_ids:
                is_dup = True
            self._seen_notification_ids.add(notification_id)
        if sequence is not None:
            if sequence in self._seen_sequences:
                is_dup = True
            self._seen_sequences.add(sequence)
        if is_dup:
            return self._deduplicated_result()

        # Reconcile sequenced/keyed retained replays against previously ingested
        # unsequenced live usage snapshots (valid, missing-cost, or invalid-cost)
        # BEFORE mutating any tracker counters or state. Never swallow distinct
        # live sequenced updates when `_reconcile_unkeyed` is False.
        if (
            _reconcile_unkeyed
            and self._unkeyed_usage_payload_counts.decrement(payload_digest)
        ):
            if type(sequence) is int and (
                self._max_cost_sequence is None or sequence > self._max_cost_sequence
            ):
                self._max_cost_sequence = sequence
            return self._deduplicated_result()

        # During retained prompt-result replay, preserve historical observation
        # counts for genuinely unseen superseded usage snapshots without
        # mutating cumulative cost, deltas, settlement, or context window
        # (anomalies and settled provenance are merged via `_merge_prefix_anomalies`).
        if _superseded_replay or (
            _reconcile_unkeyed
            and type(sequence) is int
            and self._max_cost_sequence is not None
            and sequence < self._max_cost_sequence
        ):
            raw_cost = payload.get("cost")
            if raw_cost is None or (isinstance(raw_cost, Mapping) and raw_cost.get("amount") is None):
                self._missing_cost_updates += 1
            elif self._is_valid_cost_payload(
                raw_cost,
                scope=scope,
                provenance=provenance,
                settlement=settlement,
            ):
                self._updates_observed += 1
            current_valid = (
                not self._corrupted
                and not self._current_cost_missing
                and self._cumulative_amount is not None
            )
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status=self._status if current_valid else "unknown",
                currency=self._currency if current_valid else None,
                cumulative_amount=self._cumulative_amount if current_valid else None,
                delta=Decimal("0") if current_valid else None,
                superseded=True,
            )

        if type(sequence) is int and (
            self._max_cost_sequence is None or sequence > self._max_cost_sequence
        ):
            self._max_cost_sequence = sequence

        raw_cost = payload.get("cost")
        if raw_cost is None:
            self._missing_cost_updates += 1
            self._current_cost_missing = True
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="missing_cost",
            )

        if not isinstance(raw_cost, Mapping):
            self._record_anomaly("malformed_cost", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="malformed_cost",
            )

        raw_amount = raw_cost.get("amount")
        if raw_amount is None:
            self._missing_cost_updates += 1
            self._current_cost_missing = True
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="missing_cost_amount",
            )

        amount = _parse_decimal(raw_amount)
        if amount is None:
            self._record_anomaly("non_finite_cost", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="non_finite_cost",
            )
        if amount < Decimal("0"):
            self._record_anomaly("negative_cost", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="negative_cost",
            )
        validated_amount = _validate_supported_cost(amount)
        if validated_amount is None:
            self._record_anomaly("cost_out_of_range", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="cost_out_of_range",
            )
        amount = validated_amount

        raw_currency = raw_cost.get("currency")
        currency = raw_currency.strip().upper() if isinstance(raw_currency, str) else ""
        if not currency:
            self._record_anomaly("missing_currency", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="missing_currency",
            )
        if currency not in ISO_4217_CURRENCY_CODES:
            self._record_anomaly("invalid_currency", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="invalid_currency",
            )

        resolved_scope = (
            raw_cost.get("scope")
            if "scope" in raw_cost
            else (scope if scope is not None else self._default_scope)
        )
        if not isinstance(resolved_scope, str) or resolved_scope not in ALLOWED_COST_SCOPES:
            self._record_anomaly("invalid_scope", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="invalid_scope",
            )

        resolved_provenance = (
            raw_cost.get("provenance")
            if "provenance" in raw_cost
            else (provenance if provenance is not None else self._default_provenance)
        )
        if (
            not isinstance(resolved_provenance, str)
            or resolved_provenance not in ALLOWED_COST_PROVENANCES
        ):
            self._record_anomaly("invalid_provenance", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="invalid_provenance",
            )

        resolved_settlement = (
            raw_cost.get("settlement")
            if "settlement" in raw_cost
            else (settlement if settlement is not None else self._default_settlement)
        )
        if (
            not isinstance(resolved_settlement, str)
            or resolved_settlement not in ALLOWED_COST_SETTLEMENTS
        ):
            self._record_anomaly("invalid_settlement", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="invalid_settlement",
            )

        if self._corrupted:
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly=self._anomalies[-1] if self._anomalies else "cost_unknown",
            )

        if self._currency is not None and currency != self._currency:
            self._currency_changed = True
            self._currency = None
            self._record_anomaly("currency_changed", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="currency_changed",
            )

        if self._scope is not None and resolved_scope != self._scope:
            self._record_anomaly("scope_changed", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="scope_changed",
            )

        if (
            not has_explicit_id
            and not self._current_cost_missing
            and self._cumulative_amount is not None
            and amount <= self._cumulative_amount
            and payload_digest in self._seen_usage_payload_digests
        ):
            # Recurring live unsequenced context-window occupancy (e.g. A -> B -> A
            # after compaction) with unchanged cumulative cost must update current
            # context occupancy while deduplicating cost accounting. Stale replays
            # of earlier lower-cost snapshots or identical current occupancy stay
            # fully deduplicated.
            used = _parse_nonnegative_int(payload.get("used"))
            size = _parse_nonnegative_int(payload.get("size"))
            context_changed = (
                (used is not None and used != self._context_window_used)
                or (size is not None and size != self._context_window_size)
            )
            if (
                not _reconcile_unkeyed
                and not _superseded_replay
                and amount == self._cumulative_amount
                and context_changed
            ):
                return AcpCostObservationResult(
                    recorded=False,
                    deduplicated=False,
                    status=self._status,
                    currency=self._currency,
                    cumulative_amount=self._cumulative_amount,
                    delta=Decimal("0"),
                )
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=True,
                status=self._status,
                currency=self._currency,
                cumulative_amount=self._cumulative_amount,
                delta=Decimal("0"),
            )

        if self._cumulative_amount is not None and amount < self._cumulative_amount:
            self._provider_reset_detected = True
            self._record_anomaly("provider_reset", corrupt_total=True)
            return AcpCostObservationResult(
                recorded=False,
                deduplicated=False,
                status="unknown",
                currency=None,
                cumulative_amount=None,
                delta=None,
                anomaly="provider_reset",
            )

        previous = self._cumulative_amount if self._cumulative_amount is not None else Decimal("0")
        delta = amount - previous
        same_amount_settled = (
            self._cumulative_amount is not None
            and amount == self._cumulative_amount
            and self._settlement == "settled"
        )
        preserve_settled = same_amount_settled and resolved_settlement == "observed"
        self._current_cost_missing = False
        self._currency = currency
        self._scope = resolved_scope
        if preserve_settled:
            self._settlement = "settled"
            self._status = "settled"
        else:
            if not (same_amount_settled and self._provenance == "provider_settled"):
                self._provenance = resolved_provenance
            self._settlement = resolved_settlement
            self._status = resolved_settlement
        self._cumulative_amount = amount
        self._last_delta = delta
        self._seen_usage_payload_digests.add(payload_digest)
        self._delta_sum += delta
        self._updates_observed += 1

        return AcpCostObservationResult(
            recorded=True,
            deduplicated=False,
            status=self._status,
            currency=self._currency,
            cumulative_amount=self._cumulative_amount,
            delta=delta,
            anomaly=None,
        )

    def snapshot(self) -> dict[str, Any]:
        """Return an explicit, privacy-safe cost and context-window summary."""

        has_valid_cost = (
            not self._corrupted
            and not self._current_cost_missing
            and self._cumulative_amount is not None
            and self._currency is not None
            and self._status in ALLOWED_COST_SETTLEMENTS
        )
        prior_observed: dict[str, Any] | None = None
        if (
            not has_valid_cost
            and not self._corrupted
            and self._cumulative_amount is not None
            and self._currency is not None
        ):
            prior_observed = {
                "cumulative_amount": float(self._cumulative_amount.quantize(Decimal("0.000001"))),
                "currency": self._currency,
                "scope": self._scope,
                "provenance": self._provenance,
                "settlement": self._settlement,
            }
        return {
            "availability": "available" if has_valid_cost else "unknown",
            "status": self._status if has_valid_cost else "unknown",
            "currency": self._currency if has_valid_cost else None,
            "scope": self._scope if has_valid_cost else None,
            "provenance": self._provenance if has_valid_cost else None,
            "settlement": self._settlement if has_valid_cost else None,
            "cumulative_amount": (
                float(self._cumulative_amount.quantize(Decimal("0.000001")))
                if has_valid_cost and self._cumulative_amount is not None
                else None
            ),
            "last_delta": (
                float(self._last_delta.quantize(Decimal("0.000001")))
                if has_valid_cost and self._last_delta is not None
                else None
            ),
            "last_observed": prior_observed,
            "updates_observed": self._updates_observed,
            "missing_cost": not has_valid_cost and not self._corrupted,
            "missing_cost_updates": self._missing_cost_updates,
            "currency_changed": self._currency_changed,
            "provider_reset_detected": self._provider_reset_detected,
            "anomalies": list(self._anomalies),
        }

    def context_window_snapshot(self) -> dict[str, Any]:
        return {
            "used": self._context_window_used,
            "size": self._context_window_size,
            "is_billing_usage": False,
        }

    def billing_usage_snapshot(self) -> dict[str, Any]:
        return {
            "status": "unknown",
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
        }


@dataclass
class _ToolCallState:
    category: str
    status: str
    terminal: bool
    max_sequence: int | None = None
    category_explicit: bool = False


class AcpTelemetryProjector:
    """Projects raw ACP streams into sanitized, deduplicated Board events.

    Uses Code Mower's existing `code_mower.boardEvent.v1`,
    `code_mower.boardObservation.v1`, and `code_mower.benchmarkEvent.v1`
    contracts with zero new uploaded cloud schemas.
    """

    def __init__(
        self,
        *,
        job_id: str,
        repository: str,
        role: str,
        provenance: AcpProvenance,
        started_at: datetime | None = None,
        clock: Callable[[], datetime] | None = None,
        cost_scope: str = "session",
        cost_provenance: str = "acp_usage_update",
        cost_settlement: str = "observed",
        pr_number: int | None = None,
        max_retained_events: int = DEFAULT_MAX_RETAINED_EVENTS,
    ) -> None:
        clean_job = job_id.strip() if isinstance(job_id, str) else ""
        if not clean_job:
            raise ValueError("job_id must be a non-empty string")
        clean_repo = repository.strip().lower() if isinstance(repository, str) else ""
        if not clean_repo or not _REPO_RE.fullmatch(clean_repo):
            raise ValueError("repository must be a valid owner/repo slug")
        if role not in {"builder", "reviewer"}:
            raise ValueError("role must be 'builder' or 'reviewer'")
        if pr_number is not None and (type(pr_number) is not int or pr_number <= 0):
            raise ValueError("pr_number must be a positive integer")
        if type(max_retained_events) is not int or max_retained_events <= 0:
            raise ValueError("max_retained_events must be a positive integer")

        self._binding_job_id = clean_job
        self._telemetry_job_id = _sanitize_telemetry_job_id(clean_job)
        self.job_id = clean_job
        self.telemetry_job_id = self._telemetry_job_id
        self.repository = clean_repo
        self.role = role
        self.pr_number: int | None = pr_number
        self.max_retained_events: int = max_retained_events
        self._max_tracked_keys: int = max(DEFAULT_MAX_TRACKED_KEYS, max_retained_events * 8)
        self.provenance = provenance
        self._clock: Callable[[], datetime] = (
            clock if clock is not None else (lambda: datetime.now(timezone.utc))
        )
        if started_at is not None:
            parsed_start = _try_parse_timestamp(started_at)
            if parsed_start is not None:
                self.started_at = parsed_start
                start_measured = True
            else:
                self.started_at = _utc_now(self._clock())
                start_measured = False
        else:
            self.started_at = _utc_now(self._clock())
            start_measured = True
        self.last_event_at: datetime | None = None
        self._last_measured_event_at: datetime | None = None

        self.cost_tracker = AcpCostTracker(
            default_scope=cost_scope,
            default_provenance=cost_provenance,
            default_settlement=cost_settlement,
            max_tracked_keys=self._max_tracked_keys,
        )

        self._phase: str = "observed_running"
        self._reason: str = "none"
        self._reported_stage: str | None = None
        self._lifecycle_state: str = "running"
        self._lifecycle_reason: str = "none"

        self._seen_sequences: _BoundedSequenceSet = _BoundedSequenceSet(self._max_tracked_keys)
        self._seen_notification_ids: _HeadPinnedKeySet = _HeadPinnedKeySet(self._max_tracked_keys)
        self._max_stage_sequence: int | None = None
        self._last_payload_digest_by_kind: OrderedDict[str, str] = OrderedDict()
        self._unkeyed_envelope_counts: _HeadPinnedCountStore = _HeadPinnedCountStore(
            self._max_tracked_keys
        )
        self._tool_calls: OrderedDict[str, _ToolCallState] = OrderedDict()
        self._head_tool_call_keys: set[str] = set()
        self._head_tool_call_pin: int = min(self._max_tracked_keys // 2, DEFAULT_HEAD_PIN_KEYS)
        self._evicted_terminal_tool_bloom: _CompactKeyBloomFilter | None = None
        self._evicted_active_tool_bloom: _CompactKeyBloomFilter | None = None
        self._tool_call_state_evicted: bool = False
        self._tool_call_states_evicted_count: int = 0
        self._tool_call_counts_incomplete: bool = False
        self._tool_category_counts: dict[str, int] = {}

        self._updates_processed: int = 0
        self._updates_deduplicated: int = 0
        self._events_emitted: int = 0
        self._events_dropped_from_history: int = 0
        self._tool_calls_started: int = 0
        self._tool_calls_completed: int = 0
        self._tool_calls_failed: int = 0
        self._tool_calls_cancelled: int = 0
        self._permission_waits: int = 0
        self._cancellations: int = 0
        self._completions: int = 0
        self._message_chunks_discarded: int = 0
        self._thought_chunks_discarded: int = 0
        self._plan_updates: int = 0
        self._updates_truncated: bool = False
        self._dropped_updates_reported: int = 0
        self._permission_events_truncated: bool = False
        self._dropped_permission_events_reported: int = 0

        self._cancelled_recorded: bool = False
        self._reconciliation_required: bool = False
        self._transport_completion_recorded: bool = False
        self._transport_completed_at: datetime | None = None
        self._transport_timing_unmeasured: bool = False
        self._validated_completion_recorded: bool = False
        self._terminal_at: datetime | None = None
        self._validated_result: AcpValidatedReviewResult | AcpValidatedBuilderResult | None = None
        self._seen_permission_request_ids: _HeadPinnedKeySet = _HeadPinnedKeySet(
            self._max_tracked_keys
        )
        self._pending_approval_call_keys: OrderedDict[str, None] = OrderedDict()
        self._seen_permission_pairs: _HeadPinnedKeySet = _HeadPinnedKeySet(self._max_tracked_keys)
        self._live_unkeyed_permission_pair_counts: _HeadPinnedCountStore = _HeadPinnedCountStore(
            self._max_tracked_keys
        )
        self._live_keyed_permission_pair_counts: _HeadPinnedCountStore = _HeadPinnedCountStore(
            self._max_tracked_keys
        )
        self._generic_approval_pending: bool = False
        self._default_completed_at: datetime | str | None = None
        self._start_time_measured: bool = start_measured
        self._expected_head_sha: str | None = None
        self._provenance_overrides: dict[str, str] = {}
        self._base_prompt_provenance: AcpProvenance | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=max_retained_events)

    @classmethod
    def from_prompt_result(
        cls,
        prompt_result: AcpPromptResult,
        *,
        repository: str,
        started_at: datetime | str | None = None,
        completed_at: datetime | str | None = None,
        clock: Callable[[], datetime] | None = None,
        pr_number: int | None = None,
        provenance: AcpProvenance | None = None,
        agent_product: str | None = None,
        model_id: str | None = None,
        adapter_version: str | None = None,
        max_retained_events: int = DEFAULT_MAX_RETAINED_EVENTS,
    ) -> "AcpTelemetryProjector":
        role = str(prompt_result.binding_summary.get("role") or "reviewer")
        job_id = str(prompt_result.binding_summary.get("job_id") or "")
        base_prompt_prov = extract_acp_provenance(prompt_result, role=role)
        overrides: dict[str, str] = {}
        if agent_product is not None:
            overrides["agent_product"] = agent_product
        if model_id is not None:
            overrides["model_id"] = model_id
        if adapter_version is not None:
            overrides["adapter_version"] = adapter_version
        extracted_prov = extract_acp_provenance(
            prompt_result,
            role=role,
            agent_product=agent_product,
            model_id=model_id,
            adapter_version=adapter_version,
        )
        if provenance is not None:
            if provenance.role != role:
                raise ValueError(
                    f"provenance.role ({provenance.role!r}) does not match prompt_result role ({role!r})"
                )
            resolved_provenance = provenance
            if "agent_product" not in overrides and provenance.agent_product != base_prompt_prov.agent_product:
                overrides["agent_product"] = provenance.agent_product
            if "model_id" not in overrides and provenance.model_id != base_prompt_prov.model_id:
                overrides["model_id"] = provenance.model_id
            if "adapter_version" not in overrides and provenance.adapter_version != base_prompt_prov.adapter_version:
                overrides["adapter_version"] = provenance.adapter_version
        else:
            resolved_provenance = extracted_prov
        resolved_pr = pr_number
        raw_bound_pr = (
            prompt_result.binding_summary.get("pr_number")
            if isinstance(prompt_result.binding_summary, Mapping)
            else None
        )
        if resolved_pr is not None:
            if type(resolved_pr) is not int or resolved_pr <= 0:
                raise ValueError("pr_number must be a positive integer")
            if raw_bound_pr is not None and (
                type(raw_bound_pr) is not int or raw_bound_pr != resolved_pr
            ):
                raise ValueError("prompt_result binding pr_number does not match projector pr_number")
        elif type(raw_bound_pr) is int and raw_bound_pr > 0:
            resolved_pr = raw_bound_pr
        effective_clock = clock if clock is not None else (lambda: datetime.now(timezone.utc))
        start_time_measured = True
        resolved_started_at: datetime | None = None
        if started_at is not None:
            parsed_started = _try_parse_timestamp(started_at)
            if parsed_started is not None:
                resolved_started_at = parsed_started
            else:
                resolved_started_at = _utc_now(effective_clock())
                start_time_measured = False

        default_completed_at: datetime | str | None = None
        parsed_completed_at: datetime | None = None
        if completed_at is not None:
            parsed_completed_at = _try_parse_timestamp(completed_at)
            default_completed_at = parsed_completed_at if parsed_completed_at is not None else completed_at

        if resolved_started_at is None:
            if completed_at is not None and parsed_completed_at is None:
                resolved_started_at = _utc_now(effective_clock())
                start_time_measured = False
            else:
                anchor_completed_at = (
                    parsed_completed_at
                    if parsed_completed_at is not None
                    else _utc_now(effective_clock())
                )
                raw_elapsed = getattr(prompt_result, "elapsed_s", None)
                has_valid_elapsed = (
                    not isinstance(raw_elapsed, bool)
                    and isinstance(raw_elapsed, (int, float))
                    and math.isfinite(float(raw_elapsed))
                    and float(raw_elapsed) >= 0.0
                )
                if has_valid_elapsed:
                    try:
                        resolved_started_at = anchor_completed_at - timedelta(
                            seconds=float(raw_elapsed)
                        )
                    except OverflowError:
                        resolved_started_at = anchor_completed_at
                        start_time_measured = False
                else:
                    resolved_started_at = anchor_completed_at
                    start_time_measured = False
        projector = cls(
            job_id=job_id,
            repository=repository,
            role=role,
            provenance=resolved_provenance,
            started_at=resolved_started_at,
            clock=clock,
            pr_number=resolved_pr,
            max_retained_events=max_retained_events,
        )
        projector._default_completed_at = default_completed_at
        projector._start_time_measured = start_time_measured
        projector._provenance_overrides = overrides
        projector._base_prompt_provenance = base_prompt_prov
        if provenance is not None:
            projector._assert_matching_provenance(
                extract_acp_provenance(prompt_result, role=role, **overrides),
                source_label="prompt_result",
            )
        raw_bound_head = (
            prompt_result.binding_summary.get("expected_head_sha")
            if isinstance(prompt_result.binding_summary, Mapping)
            else None
        )
        if isinstance(raw_bound_head, str) and raw_bound_head.strip():
            projector._expected_head_sha = raw_bound_head.strip()
        dropped_total = max(0, int(prompt_result.dropped_updates)) + max(
            0, int(prompt_result.dropped_retained_updates)
        )
        if prompt_result.updates_truncated or dropped_total > 0:
            projector._updates_truncated = True
            projector._dropped_updates_reported = dropped_total
        dropped_perms = max(0, int(prompt_result.dropped_permission_events))
        if prompt_result.permission_events_truncated or dropped_perms > 0:
            projector._permission_events_truncated = True
            projector._dropped_permission_events_reported = dropped_perms
        return projector

    @property
    def events(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._events)

    @property
    def events_emitted(self) -> int:
        return self._events_emitted

    @property
    def events_dropped_from_history(self) -> int:
        return self._events_dropped_from_history

    @property
    def reconciliation_required(self) -> bool:
        return self._reconciliation_required

    def _mark_reconciliation_required(self) -> None:
        self._reconciliation_required = True
        if self._lifecycle_state in {"waiting_for_approval", "failed", "terminated"}:
            self._lifecycle_reason = "reconcile_dispatch"

    def _is_terminal(self) -> bool:
        return (
            self._validated_completion_recorded
            or self._cancelled_recorded
            or self._phase in _TERMINAL_PHASES
            or self._lifecycle_state in _TERMINAL_LIFECYCLE_STATES
        )

    def _assert_matching_provenance(
        self,
        other_prov: AcpProvenance,
        *,
        source_label: str,
        reference_prov: AcpProvenance | None = None,
    ) -> None:
        self_prov = reference_prov if reference_prov is not None else self.provenance
        for field_name in (
            "role",
            "agent_product",
            "model_id",
            "agent_version",
            "adapter_name",
            "adapter_version",
            "transport",
            "transport_wire",
        ):
            expected_val = str(getattr(self_prov, field_name, "") or "").strip()
            actual_val = str(getattr(other_prov, field_name, "") or "").strip()
            if (
                expected_val
                and actual_val
                and expected_val.lower() != "unknown"
                and actual_val.lower() != "unknown"
                and actual_val != expected_val
            ):
                raise ValueError(
                    f"{source_label} provenance.{field_name} ({actual_val!r}) "
                    f"does not match projector provenance.{field_name} ({expected_val!r})"
                )
        if (
            type(self_prov.protocol_version) is int
            and type(other_prov.protocol_version) is int
            and other_prov.protocol_version != self_prov.protocol_version
        ):
            raise ValueError(
                f"{source_label} provenance.protocol_version ({other_prov.protocol_version!r}) "
                f"does not match projector provenance.protocol_version ({self_prov.protocol_version!r})"
            )
        expected_name = str(self_prov.agent_name or "").strip()
        actual_name = str(other_prov.agent_name or "").strip()
        if (
            expected_name
            and actual_name
            and expected_name.lower() != "unknown"
            and actual_name.lower() != "unknown"
            and expected_name != self_prov.agent_product
            and actual_name != other_prov.agent_product
            and actual_name != expected_name
        ):
            raise ValueError(
                f"{source_label} provenance.agent_name ({actual_name!r}) "
                f"does not match projector provenance.agent_name ({expected_name!r})"
            )

    def _assert_matching_prompt_result(
        self,
        prompt_result: AcpPromptResult,
        *,
        agent_product: str | None = None,
        model_id: str | None = None,
        adapter_version: str | None = None,
    ) -> None:
        """Fail closed if a prompt result belongs to a different job, repo, role, or provenance."""

        binding = (
            prompt_result.binding_summary
            if isinstance(prompt_result.binding_summary, Mapping)
            else {}
        )
        bound_job = str(binding.get("job_id") or "").strip()
        if bound_job and bound_job != self._binding_job_id:
            raise ValueError("prompt_result binding job_id does not match projector job_id")
        bound_role = str(binding.get("role") or "").strip()
        if bound_role and bound_role != self.role:
            raise ValueError(
                f"prompt_result binding role ({bound_role!r}) does not match projector role ({self.role!r})"
            )
        bound_repo = str(binding.get("repository") or binding.get("repo") or "").strip().lower()
        if bound_repo and bound_repo != self.repository:
            raise ValueError("prompt_result binding repository does not match projector repository")
        bound_head = str(binding.get("expected_head_sha") or "").strip()
        if bound_head and self._expected_head_sha is not None and bound_head != self._expected_head_sha:
            raise ValueError(
                "prompt_result binding expected_head_sha does not match projector expected_head_sha"
            )
        if self.pr_number is not None and "pr_number" in binding and binding["pr_number"] is not None:
            if type(binding["pr_number"]) is not int or binding["pr_number"] != self.pr_number:
                raise ValueError("prompt_result binding pr_number does not match projector pr_number")
        effective_overrides = dict(self._provenance_overrides)
        if agent_product is not None:
            effective_overrides["agent_product"] = agent_product
        if model_id is not None:
            effective_overrides["model_id"] = model_id
        if adapter_version is not None:
            effective_overrides["adapter_version"] = adapter_version
        prompt_prov = extract_acp_provenance(
            prompt_result,
            role=bound_role or self.role,
            **effective_overrides,
        )
        self._assert_matching_provenance(prompt_prov, source_label="prompt_result")
        if self._base_prompt_provenance is not None:
            raw_prompt_prov = extract_acp_provenance(prompt_result, role=bound_role or self.role)
            self._assert_matching_provenance(
                raw_prompt_prov,
                source_label="prompt_result",
                reference_prov=self._base_prompt_provenance,
            )

    def _assert_matching_validated_result(
        self,
        validated_result: AcpValidatedReviewResult | AcpValidatedBuilderResult,
    ) -> None:
        """Fail closed if a validated result belongs to a different job, repo, role, or provenance."""

        if isinstance(validated_result, AcpValidatedReviewResult):
            result_role = "reviewer"
        elif isinstance(validated_result, AcpValidatedBuilderResult):
            result_role = "builder"
        else:
            raise ValueError("validated_result must be an AcpValidatedReviewResult or AcpValidatedBuilderResult")
        if result_role != self.role or validated_result.provenance.role != self.role:
            raise ValueError(
                f"validated_result role ({result_role!r}) does not match projector role ({self.role!r})"
            )
        if validated_result.job_id != self._binding_job_id:
            raise ValueError("validated_result job_id does not match projector job_id")
        if validated_result.repository.strip().lower() != self.repository:
            raise ValueError("validated_result repository does not match projector repository")
        result_head = str(validated_result.expected_head_sha or "").strip()
        if result_head and self._expected_head_sha is not None and result_head != self._expected_head_sha:
            raise ValueError(
                "validated_result expected_head_sha does not match projector expected_head_sha"
            )
        if (
            self.pr_number is not None
            and isinstance(validated_result, AcpValidatedReviewResult)
            and validated_result.pr_number is not None
            and validated_result.pr_number != self.pr_number
        ):
            raise ValueError("validated_result pr_number does not match projector pr_number")

        self._assert_matching_provenance(validated_result.provenance, source_label="validated_result")

    def _resolve_timestamp_with_source(
        self,
        explicit_timestamp: datetime | str | None,
        *,
        payload_timestamp: Any = None,
        replay_fallback: datetime | None = None,
    ) -> tuple[datetime, bool]:
        """Return `(timestamp, is_measured)` distinguishing measured times from replay fallbacks."""

        if explicit_timestamp is not None:
            parsed_explicit = _try_parse_timestamp(explicit_timestamp)
            if parsed_explicit is not None:
                return parsed_explicit, True
            fallback = (
                replay_fallback
                if replay_fallback is not None
                else (self.last_event_at or self.started_at)
            )
            return _utc_now(fallback), False
        parsed_payload = _try_parse_timestamp(payload_timestamp)
        if parsed_payload is not None:
            return parsed_payload, True
        if replay_fallback is not None:
            return _utc_now(replay_fallback), False
        live_now = _utc_now(self._clock())
        floor = (
            self.last_event_at
            if self.last_event_at is not None and self.last_event_at > self.started_at
            else self.started_at
        )
        return (live_now if live_now >= floor else floor), True

    def _resolve_timestamp(
        self,
        explicit_timestamp: datetime | str | None,
        *,
        payload_timestamp: Any = None,
        replay_fallback: datetime | None = None,
    ) -> datetime:
        """Resolve an event timestamp using live clock or deterministic replay fallback."""

        resolved, _ = self._resolve_timestamp_with_source(
            explicit_timestamp,
            payload_timestamp=payload_timestamp,
            replay_fallback=replay_fallback,
        )
        return resolved

    def _latency_ms(self, observed_at: datetime) -> float:
        delta_s = (observed_at - self.started_at).total_seconds()
        if not math.isfinite(delta_s) or delta_s < 0:
            return 0.0
        return round(delta_s * 1000.0, 3)

    def _tool_call_counts_are_incomplete(self) -> bool:
        return (
            self._tool_call_counts_incomplete
            or self._tool_call_state_evicted
            or self._updates_truncated
            or self._dropped_updates_reported > 0
        )

    def _counts_snapshot(self) -> dict[str, Any]:
        return {
            "updates_processed": self._updates_processed,
            "updates_deduplicated": self._updates_deduplicated,
            "events_emitted": self._events_emitted,
            "events_dropped_from_history": self._events_dropped_from_history,
            "tool_calls_started": self._tool_calls_started,
            "tool_calls_completed": self._tool_calls_completed,
            "tool_calls_failed": self._tool_calls_failed,
            "tool_calls_cancelled": self._tool_calls_cancelled,
            "tool_category_counts": dict(sorted(self._tool_category_counts.items())),
            "tool_call_state_evicted": self._tool_call_state_evicted,
            "tool_call_states_evicted_count": self._tool_call_states_evicted_count,
            "tool_call_counts_incomplete": self._tool_call_counts_are_incomplete(),
            "permission_waits": self._permission_waits,
            "cancellations": self._cancellations,
            "completions": self._completions,
            "message_chunks_discarded": self._message_chunks_discarded,
            "thought_chunks_discarded": self._thought_chunks_discarded,
            "plan_updates": self._plan_updates,
            "updates_truncated": self._updates_truncated,
            "dropped_updates_reported": self._dropped_updates_reported,
            "permission_events_truncated": self._permission_events_truncated,
            "dropped_permission_events_reported": self._dropped_permission_events_reported,
        }

    def _record_heartbeat(self, observed_at: datetime, *, measured: bool = True) -> None:
        if self.last_event_at is None or observed_at >= self.last_event_at:
            self.last_event_at = observed_at
        if measured and (
            self._last_measured_event_at is None or observed_at >= self._last_measured_event_at
        ):
            self._last_measured_event_at = observed_at

    def _measured_elapsed_seconds(
        self,
        *,
        observed_at: datetime | str | None = None,
    ) -> float | None:
        """Return measured run duration in seconds, or None when timing is unavailable."""

        if not self._start_time_measured or self._transport_timing_unmeasured:
            return None
        if self._transport_completed_at is not None:
            return round(
                max(0.0, (self._transport_completed_at - self.started_at).total_seconds()), 3
            )
        if self._terminal_at is not None:
            return round(max(0.0, (self._terminal_at - self.started_at).total_seconds()), 3)
        if self._is_terminal() or self._transport_completion_recorded:
            # Completed without a valid timestamp: never fabricate 0.0s or inflated duration.
            return None
        if observed_at is not None:
            parsed_obs = _try_parse_timestamp(observed_at)
            if parsed_obs is None:
                return None
            return round(max(0.0, (parsed_obs - self.started_at).total_seconds()), 3)
        if self._last_measured_event_at is not None:
            return round(
                max(0.0, (self._last_measured_event_at - self.started_at).total_seconds()), 3
            )
        return None

    def _sanitized_provenance_dict(self) -> dict[str, Any]:
        """Project strictly allowlisted/sanitized provenance metadata for telemetry."""

        prov = self.provenance
        raw_product = str(prov.agent_product or "").strip().lower()
        agent_product = (
            raw_product
            if (
                raw_product
                and len(raw_product) <= 64
                and _IDENTIFIER_RE.fullmatch(raw_product)
                and not any(pattern.search(raw_product) for _, pattern in _PRIVACY_VALUE_RULES)
            )
            else "unknown"
        )
        raw_wire = str(prov.transport_wire or "").strip()
        transport_wire = raw_wire if raw_wire in ALLOWED_TRANSPORT_WIRES else "unknown"
        raw_proto = prov.protocol_version
        protocol_version = raw_proto if type(raw_proto) is int and 1 <= raw_proto <= 100 else 1
        return {
            "role": self.role,
            "agent_product": agent_product,
            "agent_name": _sanitize_provenance_token(prov.agent_name),
            "agent_version": _sanitize_provenance_token(prov.agent_version),
            "model_id": _sanitize_provenance_token(prov.model_id),
            "adapter_name": _sanitize_provenance_token(prov.adapter_name),
            "adapter_version": _sanitize_provenance_token(prov.adapter_version),
            "transport": "acp",
            "transport_wire": transport_wire,
            "protocol_version": protocol_version,
        }

    def _build_board_event(
        self,
        *,
        event_kind: str,
        observed_at: datetime,
        tool_category: str | None = None,
        tool_status: str | None = None,
        extra_activity: Mapping[str, Any] | None = None,
        latency_measured: bool = True,
    ) -> dict[str, Any]:
        self._record_heartbeat(observed_at, measured=latency_measured)
        duration_end = (
            self._transport_completed_at
            if self._transport_completed_at is not None
            else (self._terminal_at if self._terminal_at is not None else observed_at)
        )
        effective_latency_measured = (
            latency_measured
            and self._start_time_measured
            and not self._transport_timing_unmeasured
        )
        latency_ms: float | None = (
            self._latency_ms(duration_end) if effective_latency_measured else None
        )
        activity: dict[str, Any] = {
            "event_kind": event_kind,
            "tool_category": tool_category,
            "tool_status": tool_status,
        }
        if extra_activity:
            activity.update(extra_activity)

        next_action = (
            "respond_to_approval"
            if self._phase == "waiting_for_approval"
            else (
                "inspect_cancellation"
                if self._phase == "cancelled"
                else (
                    "inspect_failure"
                    if self._phase == "failed"
                    else ("inspect_progress" if self._phase in {"observed_running", "provider_progress"} else "inspect")
                )
            )
        )
        counts = self._counts_snapshot()
        will_drop_oldest = len(self._events) >= self.max_retained_events
        counts["events_emitted"] = self._events_emitted + 1
        counts["events_dropped_from_history"] = self._events_dropped_from_history + (
            1 if will_drop_oldest else 0
        )
        sanitized_prov = self._sanitized_provenance_dict()
        event: dict[str, Any] = {
            "schema": BOARD_EVENT_SCHEMA,
            "type": "acp_activity",
            "created_at": _iso_utc(observed_at),
            "repo": self.repository,
            "summary": {
                "next_action": next_action,
                "phase": self._phase,
                "reason": self._reason,
                "role": self.role,
                "agent_product": sanitized_prov["agent_product"],
                "transport": sanitized_prov["transport"],
                "tool_calls_completed": self._tool_calls_completed,
                "permission_waits": self._permission_waits,
                "cancellations": self._cancellations,
            },
            "acp_telemetry": {
                "job_id": self._telemetry_job_id,
                "role": self.role,
                "phase": self._phase,
                "reason": self._reason,
                "reported_stage": self._reported_stage,
                "started_at": _iso_utc(self.started_at),
                "event_at": _iso_utc(observed_at),
                "latency_ms": latency_ms,
                "latency_available": latency_ms is not None,
                "provenance": sanitized_prov,
                "activity": activity,
                "counts": counts,
                "cost": self.cost_tracker.snapshot(),
                "context_window": self.cost_tracker.context_window_snapshot(),
                "billing_usage": self.cost_tracker.billing_usage_snapshot(),
            },
        }
        assert_sanitized_telemetry_payload(event)
        if will_drop_oldest:
            self._events_dropped_from_history += 1
        self._events_emitted += 1
        self._events.append(event)
        return event

    def _extract_update_parts(
        self,
        event: AcpUpdateEvent | Mapping[str, Any],
    ) -> tuple[int | None, str | None, str, dict[str, Any]]:
        if isinstance(event, AcpUpdateEvent):
            payload = dict(event.payload)
            seq = event.sequence if type(event.sequence) is int and event.sequence > 0 else None
            notif_id = self._extract_notification_id(payload)
            kind = str(event.kind or payload.get("sessionUpdate") or "unknown").strip().lower()
            return seq, notif_id, kind, payload

        if isinstance(event, Mapping):
            raw_params = event.get("params") if isinstance(event.get("params"), Mapping) else event
            raw_update = (
                raw_params.get("update")
                if isinstance(raw_params.get("update"), Mapping)
                else raw_params
            )
            payload = dict(raw_update) if isinstance(raw_update, Mapping) else {}
            raw_seq = event.get("sequence")
            if raw_seq is None:
                raw_seq = raw_params.get("sequence")
            if raw_seq is None:
                raw_seq = payload.get("sequence")
            seq = raw_seq if type(raw_seq) is int and raw_seq > 0 else None
            notif_id = (
                self._extract_notification_id(event)
                or self._extract_notification_id(raw_params)
                or self._extract_notification_id(payload)
            )
            kind = str(
                payload.get("sessionUpdate")
                or raw_params.get("kind")
                or event.get("kind")
                or "unknown"
            ).strip().lower()
            return seq, notif_id, kind, payload

        raise TypeError("event must be an AcpUpdateEvent or mapping")

    @staticmethod
    def _extract_notification_id(mapping: Mapping[str, Any]) -> str | None:
        for key in ("notificationId", "notification_id", "eventId", "event_id", "updateId", "update_id"):
            val = mapping.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    @staticmethod
    def _envelope_payload_digest(kind: str, payload: Mapping[str, Any]) -> str:
        stripped = {
            key: value
            for key, value in payload.items()
            if key
            not in {
                "sequence",
                "notificationId",
                "notification_id",
                "eventId",
                "event_id",
                "updateId",
                "update_id",
            }
        }
        return hashlib.sha256(
            _safe_utf8_bytes(json.dumps({"kind": kind, "payload": stripped}, sort_keys=True, default=str))
        ).hexdigest()

    def _record_unkeyed_envelope(self, kind: str, payload: Mapping[str, Any]) -> None:
        if kind in {"usage_update", "cost_update"}:
            return
        envelope_key = (kind, self._envelope_payload_digest(kind, payload))
        self._unkeyed_envelope_counts.increment(envelope_key)

    def _is_duplicate_envelope(
        self,
        *,
        sequence: int | None,
        notification_id: str | None,
        kind: str,
        payload: Mapping[str, Any],
        reconcile_unkeyed: bool = False,
    ) -> bool:
        is_dup = False
        if notification_id is not None:
            if notification_id in self._seen_notification_ids:
                is_dup = True
            self._seen_notification_ids.add(notification_id)
        if sequence is not None:
            if sequence in self._seen_sequences:
                is_dup = True
            self._seen_sequences.add(sequence)
        if is_dup:
            return True

        digest = self._envelope_payload_digest(kind, payload)
        if notification_id is None and sequence is None:
            # Tool calls without explicit sequence/notification ID rely on per-tool
            # current-state comparison in `_project_tool_update`, so legitimate
            # transitions like `pending -> in_progress -> pending -> in_progress`
            # are preserved rather than dropped by a historical payload set.
            # Streaming message/thought chunks without explicit sequence or
            # notification ID are never deduplicated by content equality because
            # repeated identical tokens (e.g. "." or " ") are legitimate stream data.
            if kind in {"tool_call", "tool_call_update"} or kind in _STREAM_CHUNK_KINDS:
                return False
            bucket = "usage" if kind in {"usage_update", "cost_update"} else kind
            if digest == self._last_payload_digest_by_kind.get(bucket):
                return True
            _bounded_dict_set(
                self._last_payload_digest_by_kind, bucket, digest, self._max_tracked_keys
            )
            return False

        # Reconcile sequenced/keyed retained replays against previously processed
        # unsequenced live notifications across ALL non-usage update kinds ONLY
        # during `project_prompt_result()` replay so live sequenced events with
        # identical content are never discarded. Usage updates are reconciled
        # inside AcpCostTracker with canonical cost normalization.
        if reconcile_unkeyed and kind not in {"usage_update", "cost_update"}:
            envelope_key = (kind, digest)
            if self._unkeyed_envelope_counts.decrement(envelope_key):
                if kind not in {"tool_call", "tool_call_update"} and kind not in _STREAM_CHUNK_KINDS:
                    _bounded_dict_set(
                        self._last_payload_digest_by_kind, kind, digest, self._max_tracked_keys
                    )
                return True

        if kind not in {"tool_call", "tool_call_update"} and kind not in _STREAM_CHUNK_KINDS:
            bucket = "usage" if kind in {"usage_update", "cost_update"} else kind
            _bounded_dict_set(
                self._last_payload_digest_by_kind, bucket, digest, self._max_tracked_keys
            )
        return False

    def project_update(
        self,
        event: AcpUpdateEvent | Mapping[str, Any],
        *,
        timestamp: datetime | str | None = None,
        observed_at: datetime | str | None = None,
    ) -> dict[str, Any] | None:
        """Project one live ACP `session/update` into a sanitized Board event.

        Returns `None` when the notification is deduplicated (duplicate/replay)
        or carries only non-projectable private text/reasoning chunks (which
        are strictly discarded while incrementing discard counters).
        """

        explicit = observed_at if observed_at is not None else timestamp
        return self._project_update_impl(
            event,
            explicit_timestamp=explicit,
            replay_fallback=None,
            from_prompt_replay=False,
        )

    def _project_update_impl(
        self,
        event: AcpUpdateEvent | Mapping[str, Any],
        *,
        explicit_timestamp: datetime | str | None,
        replay_fallback: datetime | None,
        from_prompt_replay: bool = False,
        superseded_usage_replay: bool = False,
        superseded_stage_replay: bool = False,
    ) -> dict[str, Any] | None:
        seq, notif_id, kind, payload = self._extract_update_parts(event)
        payload_ts = payload.get("timestamp")
        if payload_ts is None and isinstance(event, Mapping):
            raw_params = event.get("params") if isinstance(event.get("params"), Mapping) else {}
            payload_ts = raw_params.get("timestamp")
            if payload_ts is None:
                payload_ts = event.get("timestamp")
        resolved_at, latency_measured = self._resolve_timestamp_with_source(
            explicit_timestamp,
            payload_timestamp=payload_ts,
            replay_fallback=replay_fallback,
        )

        # Record EVERY live unsequenced notification into the replay reconciliation
        # ledger BEFORE any early-return deduplication or redundant-state skip so
        # subsequent `project_prompt_result()` sequenced replays never double-count
        # or regress state across any update kind.
        is_live_unkeyed = (seq is None and notif_id is None) and not from_prompt_replay
        if is_live_unkeyed:
            if kind in {"usage_update", "cost_update"}:
                self.cost_tracker._record_live_unkeyed_digest(payload)
            else:
                self._record_unkeyed_envelope(kind, payload)

        if self._is_duplicate_envelope(
            sequence=seq,
            notification_id=notif_id,
            kind=kind,
            payload=payload,
            reconcile_unkeyed=from_prompt_replay,
        ):
            # Recurring live unsequenced status/usage/plan notifications keep
            # an active agent's Board heartbeat fresh without double-counting
            # cost or activity. Explicit ID replays and prompt replays never
            # advance the live heartbeat.
            if (
                is_live_unkeyed
                and not self._is_terminal()
                and self._transport_completed_at is None
            ):
                self._record_heartbeat(resolved_at, measured=latency_measured)
            self._updates_deduplicated += 1
            return None

        # Strictly discard raw message and reasoning content while keeping
        # non-terminal run heartbeats fresh during long streaming responses.
        if kind in {"agent_message_chunk", "user_message_chunk"}:
            self._updates_processed += 1
            self._message_chunks_discarded += 1
            if not self._is_terminal() and self._transport_completed_at is None:
                self._record_heartbeat(resolved_at, measured=latency_measured)
            return None

        if kind in {"agent_thought_chunk", "reasoning_chunk"}:
            self._updates_processed += 1
            self._thought_chunks_discarded += 1
            if not self._is_terminal() and self._transport_completed_at is None:
                self._record_heartbeat(resolved_at, measured=latency_measured)
            return None

        if kind in {"tool_call", "tool_call_update"}:
            return self._project_tool_update(
                kind=kind,
                payload=payload,
                observed_at=resolved_at,
                latency_measured=latency_measured,
                from_prompt_replay=from_prompt_replay,
                sequence=seq,
                superseded_stage_replay=superseded_stage_replay,
            )

        if kind in {"usage_update", "cost_update"}:
            return self._project_usage_update(
                seq=seq,
                notif_id=notif_id,
                payload=payload,
                observed_at=resolved_at,
                latency_measured=latency_measured,
                reconcile_unkeyed=from_prompt_replay,
                already_recorded_unkeyed=is_live_unkeyed,
                superseded_replay=superseded_usage_replay,
            )

        if kind == "plan":
            is_superseded_stage = superseded_stage_replay or (
                from_prompt_replay
                and type(seq) is int
                and self._max_stage_sequence is not None
                and seq < self._max_stage_sequence
            )
            if type(seq) is int and (
                self._max_stage_sequence is None or seq > self._max_stage_sequence
            ):
                self._max_stage_sequence = seq
            self._updates_processed += 1
            self._plan_updates += 1
            if is_superseded_stage:
                return None
            if (
                not self._is_terminal()
                and not self._transport_completion_recorded
                and self._phase != "waiting_for_approval"
            ):
                self._phase = "provider_progress"
                self._reason = "none"
                self._lifecycle_state = "running"
                self._lifecycle_reason = "none"
                self._reported_stage = "planning"
            raw_entries = payload.get("entries")
            step_count = len(raw_entries) if isinstance(raw_entries, list) else 0
            return self._build_board_event(
                event_kind="plan_update",
                observed_at=resolved_at,
                extra_activity={"plan_step_count": step_count},
                latency_measured=latency_measured,
            )

        # Unknown/unsupported update kinds are counted as processed without forwarding raw data.
        self._updates_processed += 1
        return None

    def _set_tool_call_state(self, call_key: str, state: _ToolCallState) -> None:
        if call_key not in self._head_tool_call_keys and len(self._head_tool_call_keys) < self._head_tool_call_pin:
            self._head_tool_call_keys.add(call_key)
        self._tool_calls[call_key] = state
        self._tool_calls.move_to_end(call_key)
        while len(self._tool_calls) > self._max_tracked_keys:
            evict_key: str | None = None
            for candidate_key, candidate_state in self._tool_calls.items():
                if (
                    candidate_key == call_key
                    or candidate_key in self._head_tool_call_keys
                    or candidate_key in self._pending_approval_call_keys
                ):
                    continue
                if candidate_state.terminal:
                    evict_key = candidate_key
                    break
            if evict_key is None:
                for candidate_key in self._tool_calls:
                    if (
                        candidate_key == call_key
                        or candidate_key in self._head_tool_call_keys
                        or candidate_key in self._pending_approval_call_keys
                    ):
                        continue
                    evict_key = candidate_key
                    break
            if evict_key is None:
                for candidate_key in self._tool_calls:
                    if candidate_key == call_key or candidate_key in self._head_tool_call_keys:
                        continue
                    evict_key = candidate_key
                    break
            if evict_key is None:
                break
            evicted_state = self._tool_calls.pop(evict_key, None)
            if evicted_state is not None:
                self._tool_call_state_evicted = True
                self._tool_call_states_evicted_count += 1
                self._tool_call_counts_incomplete = True
                if evicted_state.terminal:
                    if self._evicted_terminal_tool_bloom is None:
                        self._evicted_terminal_tool_bloom = _CompactKeyBloomFilter()
                    self._evicted_terminal_tool_bloom.add(evict_key)
                else:
                    if self._evicted_active_tool_bloom is None:
                        self._evicted_active_tool_bloom = _CompactKeyBloomFilter()
                    self._evicted_active_tool_bloom.add(evict_key)

    def _enrich_missing_tool_category(
        self,
        *,
        existing: _ToolCallState,
        has_explicit_category: bool,
        category: str,
    ) -> None:
        """Recover a missing tool category from retained/initial updates without mutating counts."""

        if existing.category_explicit or not has_explicit_category:
            return
        if category != existing.category:
            old_count = self._tool_category_counts.get(existing.category, 0)
            if old_count <= 1:
                self._tool_category_counts.pop(existing.category, None)
            else:
                self._tool_category_counts[existing.category] = old_count - 1
            self._tool_category_counts[category] = (
                self._tool_category_counts.get(category, 0) + 1
            )
        existing.category = category
        existing.category_explicit = True

    def _project_tool_update(
        self,
        *,
        kind: str,
        payload: Mapping[str, Any],
        observed_at: datetime,
        latency_measured: bool = True,
        from_prompt_replay: bool = False,
        sequence: int | None = None,
        superseded_stage_replay: bool = False,
    ) -> dict[str, Any] | None:
        is_superseded_stage = superseded_stage_replay or (
            from_prompt_replay
            and type(sequence) is int
            and self._max_stage_sequence is not None
            and sequence < self._max_stage_sequence
        )
        if type(sequence) is int and (
            self._max_stage_sequence is None or sequence > self._max_stage_sequence
        ):
            self._max_stage_sequence = sequence
        raw_call_id = payload.get("toolCallId") or payload.get("tool_call_id")
        call_key = (
            hashlib.sha256(_safe_utf8_bytes(str(raw_call_id))).hexdigest()[:16]
            if isinstance(raw_call_id, str) and raw_call_id.strip()
            else f"anon-{self._updates_processed + 1}"
        )
        raw_category = payload.get("kind")
        if not isinstance(raw_category, str) or not raw_category.strip():
            raw_category = payload.get("category")
        has_explicit_category = isinstance(raw_category, str) and bool(raw_category.strip())
        category = _normalize_tool_category(raw_category)
        explicit_status = _normalize_tool_status(payload.get("status"))
        status = explicit_status

        existing = self._tool_calls.get(call_key)
        if existing is None and self._tool_call_state_evicted:
            if (
                self._evicted_terminal_tool_bloom is not None
                and call_key in self._evicted_terminal_tool_bloom
            ):
                # Previously evicted terminal tool call: never double-count starts,
                # category totals, or terminal completions on late/replayed updates.
                self._updates_deduplicated += 1
                return None
            if (
                self._evicted_active_tool_bloom is not None
                and call_key in self._evicted_active_tool_bloom
            ):
                # Previously evicted in-flight tool call: avoid inflating started count
                # and keep tool-call measurements explicitly marked incomplete.
                self._tool_call_counts_incomplete = True
                is_terminal = status in TERMINAL_TOOL_STATUSES
                if is_terminal:
                    if self._evicted_terminal_tool_bloom is None:
                        self._evicted_terminal_tool_bloom = _CompactKeyBloomFilter()
                    self._evicted_terminal_tool_bloom.add(call_key)
                    self._increment_terminal_tool_count(status)
                self._updates_processed += 1
                return self._build_board_event(
                    event_kind="tool_activity",
                    observed_at=observed_at,
                    tool_category=category,
                    tool_status=status,
                    latency_measured=latency_measured,
                )
        if existing is not None:
            is_older_sequenced_replay = (
                from_prompt_replay
                and type(sequence) is int
                and existing.max_sequence is not None
                and sequence < existing.max_sequence
            )
            # Never double-count terminal tool calls or regress a terminal call on replay,
            # while still recovering missing category metadata if the live update omitted it.
            if existing.terminal:
                self._enrich_missing_tool_category(
                    existing=existing,
                    has_explicit_category=has_explicit_category,
                    category=category,
                )
                if is_older_sequenced_replay:
                    self._updates_processed += 1
                else:
                    self._updates_deduplicated += 1
                return None
            # During replay, count genuinely unseen older sequenced updates without
            # regressing state or double-counting tool starts/completions.
            if is_older_sequenced_replay:
                self._enrich_missing_tool_category(
                    existing=existing,
                    has_explicit_category=has_explicit_category,
                    category=category,
                )
                self._updates_processed += 1
                return None
            # Preserve existing category when the partial update omits `kind`/`category`
            # or explicitly supplies null/blank values.
            if not has_explicit_category:
                category = existing.category
            if status == "unknown":
                status = existing.status
            # Never regress tool state backwards (e.g. in_progress -> pending) during replay
            # (still recovering missing category metadata).
            if from_prompt_replay and _TOOL_STATUS_RANK.get(status, 0) < _TOOL_STATUS_RANK.get(
                existing.status, 0
            ):
                self._enrich_missing_tool_category(
                    existing=existing,
                    has_explicit_category=has_explicit_category,
                    category=category,
                )
                self._updates_deduplicated += 1
                return None
            resolves_approval_wait = (
                not self._is_terminal()
                and self._phase == "waiting_for_approval"
                and call_key in self._pending_approval_call_keys
                and explicit_status in {"in_progress", "completed", "failed", "cancelled"}
            )
            if (
                status == existing.status
                and category == existing.category
                and not resolves_approval_wait
            ):
                # Partial/redundant in-flight progress update: deduplicate without
                # double-counting tool calls, while refreshing the non-terminal
                # heartbeat so long-running tools stay fresh on the Board.
                if has_explicit_category:
                    existing.category_explicit = True
                if type(sequence) is int and (
                    existing.max_sequence is None or sequence > existing.max_sequence
                ):
                    existing.max_sequence = sequence
                if (
                    not from_prompt_replay
                    and not self._is_terminal()
                    and self._transport_completed_at is None
                ):
                    self._record_heartbeat(observed_at, measured=latency_measured)
                self._updates_deduplicated += 1
                return None
            if category != existing.category:
                old_count = self._tool_category_counts.get(existing.category, 0)
                if old_count <= 1:
                    self._tool_category_counts.pop(existing.category, None)
                else:
                    self._tool_category_counts[existing.category] = old_count - 1
                self._tool_category_counts[category] = (
                    self._tool_category_counts.get(category, 0) + 1
                )
            is_terminal = status in TERMINAL_TOOL_STATUSES
            next_max_seq = existing.max_sequence
            if type(sequence) is int and (next_max_seq is None or sequence > next_max_seq):
                next_max_seq = sequence
            self._set_tool_call_state(
                call_key,
                _ToolCallState(
                    category=category,
                    status=status,
                    terminal=is_terminal,
                    max_sequence=next_max_seq,
                    category_explicit=existing.category_explicit or has_explicit_category,
                ),
            )
            if is_terminal:
                self._increment_terminal_tool_count(status)
        else:
            if kind == "tool_call" and status == "unknown":
                status = "pending"
            is_terminal = status in TERMINAL_TOOL_STATUSES
            self._set_tool_call_state(
                call_key,
                _ToolCallState(
                    category=category,
                    status=status,
                    terminal=is_terminal,
                    max_sequence=sequence if type(sequence) is int else None,
                    category_explicit=has_explicit_category,
                ),
            )
            self._tool_calls_started += 1
            self._tool_category_counts[category] = self._tool_category_counts.get(category, 0) + 1
            if is_terminal:
                self._increment_terminal_tool_count(status)

        self._updates_processed += 1
        if not self._is_terminal() and not self._transport_completion_recorded:
            if self._phase == "waiting_for_approval":
                if (
                    call_key in self._pending_approval_call_keys
                    and explicit_status in {"in_progress", "completed", "failed", "cancelled"}
                ):
                    self._pending_approval_call_keys.pop(call_key, None)
                if not self._generic_approval_pending and not self._pending_approval_call_keys:
                    self._phase = "provider_progress"
                    self._reason = "none"
                    self._lifecycle_state = "running"
                    self._lifecycle_reason = "none"
                    if not is_superseded_stage:
                        self._reported_stage = self._stage_for_tool_category(category)
            else:
                self._phase = "provider_progress"
                self._reason = "none"
                self._lifecycle_state = "running"
                self._lifecycle_reason = "none"
                if not is_superseded_stage:
                    self._reported_stage = self._stage_for_tool_category(category)

        return self._build_board_event(
            event_kind="tool_activity",
            observed_at=observed_at,
            tool_category=category,
            tool_status=status,
            latency_measured=latency_measured,
        )

    def _increment_terminal_tool_count(self, status: str) -> None:
        if status == "completed":
            self._tool_calls_completed += 1
        elif status == "failed":
            self._tool_calls_failed += 1
        elif status == "cancelled":
            self._tool_calls_cancelled += 1

    def _stage_for_tool_category(self, category: str) -> str:
        if self.role == "reviewer":
            return "reviewing"
        if category == "think":
            return "planning"
        if category == "execute":
            return "testing"
        if category in {"edit", "delete", "move"}:
            return "implementing"
        return "implementing"

    def _project_usage_update(
        self,
        *,
        seq: int | None,
        notif_id: str | None,
        payload: Mapping[str, Any],
        observed_at: datetime,
        latency_measured: bool = True,
        reconcile_unkeyed: bool = False,
        already_recorded_unkeyed: bool = False,
        superseded_replay: bool = False,
    ) -> dict[str, Any] | None:
        result = self.cost_tracker.record_usage_update(
            payload,
            notification_id=notif_id,
            sequence=seq,
            _reconcile_unkeyed=reconcile_unkeyed,
            _already_recorded_unkeyed=already_recorded_unkeyed,
            _superseded_replay=superseded_replay,
        )
        if result.deduplicated:
            if (
                already_recorded_unkeyed
                and not reconcile_unkeyed
                and not self._is_terminal()
                and self._transport_completed_at is None
            ):
                self._record_heartbeat(observed_at, measured=latency_measured)
            self._updates_deduplicated += 1
            return None
        self._updates_processed += 1
        if result.superseded:
            return None
        return self._build_board_event(
            event_kind="usage_update",
            observed_at=observed_at,
            extra_activity={
                "cost_recorded": result.recorded,
                "cost_anomaly": result.anomaly,
            },
            latency_measured=latency_measured,
        )

    def project_permission_wait(
        self,
        *,
        tool_category: Any = "other",
        tool_call_id: str | None = None,
        request_id: str | None = None,
        notification_id: str | None = None,
        sequence: int | None = None,
        timestamp: datetime | str | None = None,
        reconciliation_required: bool = False,
        _replay_fallback: datetime | None = None,
        _from_prompt_replay: bool = False,
    ) -> dict[str, Any] | None:
        """Project a waiting-for-permission pause with strict allowlisted metadata."""

        if reconciliation_required:
            self._mark_reconciliation_required()

        category = _normalize_tool_category(tool_category)
        call_key = (
            hashlib.sha256(_safe_utf8_bytes(str(tool_call_id))).hexdigest()[:16]
            if isinstance(tool_call_id, str) and tool_call_id.strip()
            else None
        )
        perm_pair = (call_key if call_key is not None else "__generic__", category)

        is_explicit_dup = False
        clean_req_id = request_id.strip() if isinstance(request_id, str) and request_id.strip() else None
        clean_notif_id = (
            notification_id.strip()
            if isinstance(notification_id, str) and notification_id.strip()
            else None
        )
        clean_seq = sequence if type(sequence) is int and sequence > 0 else None
        has_explicit_id = (
            clean_req_id is not None or clean_notif_id is not None or clean_seq is not None
        )
        if clean_req_id is not None:
            if clean_req_id in self._seen_permission_request_ids:
                is_explicit_dup = True
            self._seen_permission_request_ids.add(clean_req_id)
        if clean_notif_id is not None:
            if clean_notif_id in self._seen_notification_ids:
                is_explicit_dup = True
            self._seen_notification_ids.add(clean_notif_id)
        if clean_seq is not None:
            if clean_seq in self._seen_sequences:
                is_explicit_dup = True
            self._seen_sequences.add(clean_seq)
        if is_explicit_dup:
            if _from_prompt_replay:
                self._live_keyed_permission_pair_counts.decrement(perm_pair)
            self._updates_deduplicated += 1
            return None

        if _from_prompt_replay:
            if self._live_unkeyed_permission_pair_counts.decrement(perm_pair):
                self._updates_deduplicated += 1
                return None
            if not has_explicit_id and self._live_keyed_permission_pair_counts.decrement(perm_pair):
                self._updates_deduplicated += 1
                return None

        can_pause = not self._is_terminal() and not self._transport_completion_recorded
        if can_pause:
            if not has_explicit_id:
                if call_key is not None:
                    if call_key in self._pending_approval_call_keys:
                        self._updates_deduplicated += 1
                        return None
                elif self._generic_approval_pending:
                    self._updates_deduplicated += 1
                    return None
        elif not has_explicit_id and perm_pair in self._seen_permission_pairs:
            self._updates_deduplicated += 1
            return None
        self._seen_permission_pairs.add(perm_pair)

        observed_at, latency_measured = self._resolve_timestamp_with_source(
            timestamp,
            replay_fallback=_replay_fallback,
        )
        self._permission_waits += 1
        if not _from_prompt_replay:
            if has_explicit_id:
                self._live_keyed_permission_pair_counts.increment(perm_pair)
            else:
                self._live_unkeyed_permission_pair_counts.increment(perm_pair)
        if can_pause:
            if call_key is not None:
                _bounded_key_add(
                    self._pending_approval_call_keys, call_key, self._max_tracked_keys
                )
            else:
                self._generic_approval_pending = True
            self._phase = "waiting_for_approval"
            self._reason = "approval_required"
            self._lifecycle_state = "waiting_for_approval"
            self._lifecycle_reason = (
                "reconcile_dispatch" if self._reconciliation_required else "approval_required"
            )
        return self._build_board_event(
            event_kind="permission_wait",
            observed_at=observed_at,
            tool_category=category,
            tool_status="pending",
            extra_activity={
                "requires_owner_action": can_pause,
                "reconciliation_required": self._reconciliation_required,
            },
            latency_measured=latency_measured,
        )

    def project_cancellation(
        self,
        *,
        quiesced: bool = True,
        forced_kill: bool = False,
        reconciliation_required: bool = False,
        timestamp: datetime | str | None = None,
        _replay_fallback: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Project cancellation idempotently without double-counting."""

        if reconciliation_required:
            self._mark_reconciliation_required()
        if self._is_terminal():
            self._updates_deduplicated += 1
            return None
        self._cancelled_recorded = True
        self._validated_result = None
        self._pending_approval_call_keys.clear()
        self._generic_approval_pending = False
        observed_at, latency_measured = self._resolve_timestamp_with_source(
            timestamp,
            replay_fallback=_replay_fallback,
        )
        if self._terminal_at is None and latency_measured and not self._transport_timing_unmeasured:
            self._terminal_at = observed_at
        self._cancellations += 1
        self._phase = "cancelled"
        self._reason = "cancelled"
        self._lifecycle_state = "terminated"
        self._lifecycle_reason = "reconcile_dispatch" if self._reconciliation_required else "none"
        return self._build_board_event(
            event_kind="cancelled",
            observed_at=observed_at,
            extra_activity={
                "quiesced": bool(quiesced),
                "forced_kill": bool(forced_kill),
                "reconciliation_required": self._reconciliation_required,
            },
            latency_measured=(
                False
                if self._transport_timing_unmeasured
                else (latency_measured or (self._transport_completed_at is not None))
            ),
        )

    def project_completion(
        self,
        *,
        validated_result: AcpValidatedReviewResult | AcpValidatedBuilderResult | None = None,
        stop_reason: str = "",
        error: BaseException | None = None,
        timestamp: datetime | str | None = None,
        _replay_fallback: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Project terminal run state without conflating `end_turn` with success.

        - Without a validated Code Mower result, an ACP `end_turn` stays
          `provider_progress` (`unvalidated_transport_completion`) and NEVER
          claims `PASS` or `implementation_complete`.
        - With a validated Code Mower result, reflects the validated outcome
          cleanly.
        """

        if validated_result is not None:
            self._assert_matching_validated_result(validated_result)

        incoming_reconcile = (
            isinstance(error, AcpError) and bool(error.reconciliation_required)
        ) or (validated_result is not None and bool(validated_result.reconciliation_required))
        if incoming_reconcile:
            self._mark_reconciliation_required()

        observed_at, latency_measured = self._resolve_timestamp_with_source(
            timestamp,
            replay_fallback=_replay_fallback,
        )
        effective_latency_measured = (
            False
            if self._transport_timing_unmeasured
            else (latency_measured or (self._transport_completed_at is not None))
        )

        if isinstance(error, AcpPermissionPausedError):
            if self._is_terminal():
                self._updates_deduplicated += 1
                return None
            return self.project_permission_wait(
                tool_category=error.tool_call.get("kind"),
                tool_call_id=str(error.tool_call.get("toolCallId") or "") or None,
                timestamp=timestamp,
                reconciliation_required=bool(error.reconciliation_required),
                _replay_fallback=_replay_fallback,
            )
        if isinstance(error, AcpCancelledError):
            if self._is_terminal():
                self._updates_deduplicated += 1
                return None
            return self.project_cancellation(
                quiesced=error.quiesced,
                forced_kill=error.forced_kill,
                reconciliation_required=error.reconciliation_required,
                timestamp=timestamp,
                _replay_fallback=_replay_fallback,
            )

        is_validated_permission_pause = (
            isinstance(validated_result, (AcpValidatedReviewResult, AcpValidatedBuilderResult))
            and not validated_result.accepted
            and validated_result.reason == "permission_paused"
        )
        is_final_outcome = (validated_result is not None and not is_validated_permission_pause) or (
            error is not None
        )

        if is_validated_permission_pause:
            if self._is_terminal() or self._phase == "waiting_for_approval":
                self._updates_deduplicated += 1
                return None
            self._permission_waits += 1
            self._generic_approval_pending = True
            self._seen_permission_pairs.add(("__generic__", "other"))
            self._phase = "waiting_for_approval"
            self._reason = "approval_required"
            self._lifecycle_state = "waiting_for_approval"
            self._lifecycle_reason = (
                "reconcile_dispatch" if self._reconciliation_required else "approval_required"
            )
            assert validated_result is not None
            extra: dict[str, Any] = {
                "validated": False,
                "outcome": validated_result.outcome,
                "validation_reason": validated_result.reason,
                "gate_signal": None,
                "requires_owner_action": True,
                "reconciliation_required": self._reconciliation_required,
            }
            if isinstance(validated_result, AcpValidatedBuilderResult):
                extra["transition"] = _normalize_telemetry_identifier(validated_result.transition)
            return self._build_board_event(
                event_kind="permission_wait",
                observed_at=observed_at,
                extra_activity=extra,
                latency_measured=effective_latency_measured,
            )

        if is_final_outcome:
            refining_transport_failure = (
                self._is_terminal()
                and self._transport_completion_recorded
                and not self._validated_completion_recorded
                and not self._cancelled_recorded
                and validated_result is not None
                and not validated_result.accepted
            )
            if refining_transport_failure:
                assert validated_result is not None
                self._validated_completion_recorded = True
                self._validated_result = validated_result
                if self._expected_head_sha is None and validated_result.expected_head_sha:
                    self._expected_head_sha = validated_result.expected_head_sha
                if (
                    self.pr_number is None
                    and isinstance(validated_result, AcpValidatedReviewResult)
                    and type(validated_result.pr_number) is int
                    and validated_result.pr_number > 0
                ):
                    self.pr_number = validated_result.pr_number
                if validated_result.reason == "cancelled":
                    self._cancelled_recorded = True
                    self._cancellations += 1
                    self._phase = "cancelled"
                    self._reason = "cancelled"
                    self._lifecycle_state = "terminated"
                    self._lifecycle_reason = (
                        "reconcile_dispatch" if self._reconciliation_required else "none"
                    )
                else:
                    self._lifecycle_reason = (
                        "reconcile_dispatch"
                        if self._reconciliation_required
                        else "result_unavailable"
                    )
                return None
            if self._is_terminal():
                self._updates_deduplicated += 1
                return None
            self._validated_completion_recorded = True
            self._completions += 1
            self._pending_approval_call_keys.clear()
            self._generic_approval_pending = False
            if (
                validated_result is not None
                and self._expected_head_sha is None
                and validated_result.expected_head_sha
            ):
                self._expected_head_sha = validated_result.expected_head_sha
            if (
                self.pr_number is None
                and isinstance(validated_result, AcpValidatedReviewResult)
                and type(validated_result.pr_number) is int
                and validated_result.pr_number > 0
            ):
                self.pr_number = validated_result.pr_number
            if self._terminal_at is None and latency_measured and not self._transport_timing_unmeasured:
                self._terminal_at = observed_at
        else:
            if self._is_terminal() or self._transport_completion_recorded:
                self._updates_deduplicated += 1
                return None
            self._transport_completion_recorded = True
            if not latency_measured:
                self._transport_timing_unmeasured = True

        if error is not None:
            self._validated_result = None
            err_reconcile = bool(error.reconciliation_required) if isinstance(error, AcpError) else False
            if err_reconcile:
                self._reconciliation_required = True
            self._phase = "failed"
            self._reason = "provider_failed"
            self._lifecycle_state = "failed"
            self._lifecycle_reason = (
                "reconcile_dispatch" if self._reconciliation_required else "session_failed"
            )
            err_code = _normalize_error_code(error)
            return self._build_board_event(
                event_kind="completion",
                observed_at=observed_at,
                extra_activity={
                    "validated": False,
                    "outcome": "failed",
                    "error_code": err_code,
                    "gate_signal": None,
                    "reconciliation_required": self._reconciliation_required,
                },
                latency_measured=effective_latency_measured,
            )

        if isinstance(validated_result, AcpValidatedReviewResult):
            self._validated_result = validated_result
            if validated_result.reconciliation_required:
                self._reconciliation_required = True
            if validated_result.accepted:
                self._phase = "implementation_complete"
                self._reason = (
                    "changes_requested" if validated_result.outcome == "BLOCKED" else "none"
                )
                self._lifecycle_state = "complete"
                self._lifecycle_reason = "none"
            elif validated_result.reason == "cancelled":
                self._cancelled_recorded = True
                self._cancellations += 1
                self._phase = "cancelled"
                self._reason = "cancelled"
                self._lifecycle_state = "terminated"
                self._lifecycle_reason = (
                    "reconcile_dispatch" if self._reconciliation_required else "none"
                )
            else:
                self._phase = "failed"
                self._reason = "provider_failed"
                self._lifecycle_state = "failed"
                self._lifecycle_reason = (
                    "reconcile_dispatch"
                    if self._reconciliation_required
                    else "result_unavailable"
                )

            return self._build_board_event(
                event_kind="completion",
                observed_at=observed_at,
                extra_activity={
                    "validated": validated_result.accepted,
                    "outcome": validated_result.outcome,
                    "validation_reason": _normalize_telemetry_identifier(validated_result.reason),
                    "gate_signal": validated_result.gate_signal,
                    "reconciliation_required": self._reconciliation_required,
                },
                latency_measured=effective_latency_measured,
            )

        if isinstance(validated_result, AcpValidatedBuilderResult):
            self._validated_result = validated_result
            if validated_result.reconciliation_required:
                self._reconciliation_required = True
            if validated_result.accepted and validated_result.delivered:
                self._phase = "implementation_complete"
                self._reason = "none"
                self._lifecycle_state = "complete"
                self._lifecycle_reason = "none"
            elif validated_result.reason == "cancelled":
                self._cancelled_recorded = True
                self._cancellations += 1
                self._phase = "cancelled"
                self._reason = "cancelled"
                self._lifecycle_state = "terminated"
                self._lifecycle_reason = (
                    "reconcile_dispatch" if self._reconciliation_required else "none"
                )
            else:
                self._phase = "failed"
                self._reason = "provider_failed"
                self._lifecycle_state = "failed"
                self._lifecycle_reason = (
                    "reconcile_dispatch"
                    if self._reconciliation_required
                    else "result_unavailable"
                )

            return self._build_board_event(
                event_kind="completion",
                observed_at=observed_at,
                extra_activity={
                    "validated": validated_result.accepted,
                    "outcome": validated_result.outcome,
                    "transition": _normalize_telemetry_identifier(validated_result.transition),
                    "validation_reason": _normalize_telemetry_identifier(validated_result.reason),
                    "gate_signal": None,
                    "reconciliation_required": self._reconciliation_required,
                },
                latency_measured=effective_latency_measured,
            )

        # Unvalidated transport completion (e.g. raw stop_reason="end_turn").
        normalized_stop = _normalize_stop_reason(stop_reason)
        if normalized_stop == "cancelled":
            self._cancelled_recorded = True
            self._cancellations += 1
            self._validated_result = None
            self._pending_approval_call_keys.clear()
            self._generic_approval_pending = False
            self._phase = "cancelled"
            self._reason = "cancelled"
            self._lifecycle_state = "terminated"
            self._lifecycle_reason = "none"
            if self._terminal_at is None and latency_measured:
                self._terminal_at = observed_at
        elif normalized_stop == "end_turn":
            # Transport end_turn is NOT validated completion / PASS,
            # but it marks the end of ACP execution so subsequent validation
            # or collection delays do not inflate measured run duration.
            self._pending_approval_call_keys.clear()
            self._generic_approval_pending = False
            self._phase = "provider_progress"
            self._reason = "none"
            self._lifecycle_state = "running"
            self._lifecycle_reason = "result_not_ready"
            if self._transport_completed_at is None and latency_measured:
                self._transport_completed_at = observed_at
        else:
            self._validated_result = None
            self._pending_approval_call_keys.clear()
            self._generic_approval_pending = False
            self._phase = "failed"
            self._reason = "provider_failed"
            self._lifecycle_state = "failed"
            self._lifecycle_reason = "result_unavailable"
            if self._terminal_at is None and latency_measured:
                self._terminal_at = observed_at

        return self._build_board_event(
            event_kind="transport_completion",
            observed_at=observed_at,
            extra_activity={
                "validated": False,
                "outcome": "unknown",
                "stop_reason": normalized_stop,
                "gate_signal": None,
            },
            latency_measured=effective_latency_measured,
        )

    def project_prompt_result(
        self,
        prompt_result: AcpPromptResult,
        *,
        validated_result: AcpValidatedReviewResult | AcpValidatedBuilderResult | None = None,
        completed_at: datetime | str | None = None,
        agent_product: str | None = None,
        model_id: str | None = None,
        adapter_version: str | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Project all updates, permission waits, and completion of an `AcpPromptResult`."""

        self._assert_matching_prompt_result(
            prompt_result,
            agent_product=agent_product,
            model_id=model_id,
            adapter_version=adapter_version,
        )
        raw_bound_pr = (
            prompt_result.binding_summary.get("pr_number")
            if isinstance(prompt_result.binding_summary, Mapping)
            else None
        )
        if validated_result is not None:
            self._assert_matching_validated_result(validated_result)
            bound_head = (
                str(prompt_result.binding_summary.get("expected_head_sha") or "").strip()
                if isinstance(prompt_result.binding_summary, Mapping)
                else ""
            )
            result_head = str(validated_result.expected_head_sha or "").strip()
            if bound_head and result_head and bound_head != result_head:
                raise ValueError(
                    "validated_result expected_head_sha does not match prompt_result binding expected_head_sha"
                )
            if (
                isinstance(validated_result, AcpValidatedReviewResult)
                and validated_result.pr_number is not None
                and raw_bound_pr is not None
                and (type(raw_bound_pr) is not int or raw_bound_pr != validated_result.pr_number)
            ):
                raise ValueError(
                    "validated_result pr_number does not match prompt_result binding pr_number"
                )
        raw_bound_head = (
            prompt_result.binding_summary.get("expected_head_sha")
            if isinstance(prompt_result.binding_summary, Mapping)
            else None
        )
        if self._expected_head_sha is None and isinstance(raw_bound_head, str) and raw_bound_head.strip():
            self._expected_head_sha = raw_bound_head.strip()
        if self.pr_number is None and type(raw_bound_pr) is int and raw_bound_pr > 0:
            self.pr_number = raw_bound_pr

        emitted: list[dict[str, Any]] = []
        dropped_total = max(0, int(prompt_result.dropped_updates)) + max(
            0, int(prompt_result.dropped_retained_updates)
        )
        if prompt_result.updates_truncated or dropped_total > 0:
            self._updates_truncated = True
            self._dropped_updates_reported = max(self._dropped_updates_reported, dropped_total)
        dropped_perms = max(0, int(prompt_result.dropped_permission_events))
        if prompt_result.permission_events_truncated or dropped_perms > 0:
            self._permission_events_truncated = True
            self._dropped_permission_events_reported = max(
                self._dropped_permission_events_reported, dropped_perms
            )
        # Pre-scan retained usage updates to find the latest index matching any
        # previously observed live usage snapshot (keyed or unkeyed). Earlier
        # retained usage snapshots preceding that point are strictly historical
        # and must not trigger spurious provider_reset errors or context regression,
        # YET any genuine anomaly within that missed prefix (currency change,
        # provider reset before the matched snapshot, or invalid cost) MUST still
        # be propagated to `self.cost_tracker` before skipping!
        last_matched_usage_idx: int | None = None
        last_matched_stage_idx: int | None = None
        remaining_live_unkeyed = self.cost_tracker._unkeyed_usage_payload_counts.snapshot_dict()
        remaining_live_stage = self._unkeyed_envelope_counts.snapshot_dict()
        retained_usage_entries: list[tuple[int, int | None, str | None, Mapping[str, Any]]] = []
        for idx, update in enumerate(prompt_result.updates):
            u_seq, u_notif, u_kind, u_payload = self._extract_update_parts(update)
            if u_kind in {"plan", "tool_call", "tool_call_update"}:
                matched_stage = (
                    (u_seq is not None and u_seq in self._seen_sequences)
                    or (u_notif is not None and u_notif in self._seen_notification_ids)
                )
                if not matched_stage:
                    stage_key = (u_kind, self._envelope_payload_digest(u_kind, u_payload))
                    if remaining_live_stage.get(stage_key, 0) > 0:
                        remaining_live_stage[stage_key] -= 1
                        matched_stage = True
                if (
                    not matched_stage
                    and u_kind in {"tool_call", "tool_call_update"}
                    and not (
                        type(u_seq) is int
                        and self._max_stage_sequence is not None
                        and u_seq > self._max_stage_sequence
                    )
                ):
                    raw_call_id = u_payload.get("toolCallId") or u_payload.get("tool_call_id")
                    if isinstance(raw_call_id, str) and raw_call_id.strip():
                        call_key = hashlib.sha256(_safe_utf8_bytes(raw_call_id)).hexdigest()[:16]
                        existing_call = self._tool_calls.get(call_key)
                        if existing_call is not None:
                            u_status = _normalize_tool_status(u_payload.get("status"))
                            if u_kind == "tool_call" and u_status == "unknown":
                                u_status = "pending"
                            if existing_call.terminal or (
                                u_status != "unknown"
                                and _TOOL_STATUS_RANK.get(u_status, 0)
                                < _TOOL_STATUS_RANK.get(existing_call.status, 0)
                            ):
                                matched_stage = True
                if matched_stage:
                    last_matched_stage_idx = idx
            if u_kind not in {"usage_update", "cost_update"}:
                continue
            retained_usage_entries.append((idx, u_seq, u_notif, u_payload))
            matched_id = (
                (u_seq is not None and u_seq in self.cost_tracker._seen_sequences)
                or (u_notif is not None and u_notif in self.cost_tracker._seen_notification_ids)
            )
            if matched_id:
                last_matched_usage_idx = idx
                continue
            u_digest = self.cost_tracker._canonical_usage_payload_digest(u_payload)
            if remaining_live_unkeyed.get(u_digest, 0) > 0:
                remaining_live_unkeyed[u_digest] -= 1
                last_matched_usage_idx = idx

        max_live_cost_seq = self.cost_tracker._max_cost_sequence
        has_superseded_prefix = any(
            (last_matched_usage_idx is not None and idx < last_matched_usage_idx)
            or (
                u_seq is not None
                and max_live_cost_seq is not None
                and u_seq < max_live_cost_seq
            )
            for idx, u_seq, _u_notif, _u_payload in retained_usage_entries
        )
        if has_superseded_prefix:
            prefix_tracker = AcpCostTracker(
                default_scope=self.cost_tracker._default_scope,
                default_provenance=self.cost_tracker._default_provenance,
                default_settlement=self.cost_tracker._default_settlement,
                max_tracked_keys=self._max_tracked_keys,
            )
            for idx, u_seq, u_notif, u_payload in retained_usage_entries:
                if (
                    (last_matched_usage_idx is not None and idx <= last_matched_usage_idx)
                    or (
                        u_seq is not None
                        and max_live_cost_seq is not None
                        and u_seq <= max_live_cost_seq
                    )
                ):
                    prefix_tracker.record_usage_update(
                        u_payload,
                        notification_id=u_notif,
                        sequence=u_seq,
                    )
            self.cost_tracker._merge_prefix_anomalies(prefix_tracker)

        for idx, update in enumerate(prompt_result.updates):
            projected = self._project_update_impl(
                update,
                explicit_timestamp=None,
                replay_fallback=self.last_event_at or self.started_at,
                from_prompt_replay=True,
                superseded_usage_replay=(
                    last_matched_usage_idx is not None and idx < last_matched_usage_idx
                ),
                superseded_stage_replay=(
                    last_matched_stage_idx is not None and idx < last_matched_stage_idx
                ),
            )
            if projected is not None:
                emitted.append(projected)
        for perm in prompt_result.permission_events:
            if isinstance(perm, Mapping) and perm.get("action") == "pause_for_owner":
                projected = self.project_permission_wait(
                    tool_category=perm.get("tool_call_kind"),
                    tool_call_id=str(perm.get("tool_call_id") or "") or None,
                    request_id=str(perm.get("request_id") or "") or None,
                    timestamp=perm.get("timestamp"),
                    _replay_fallback=self.last_event_at or self.started_at,
                    _from_prompt_replay=True,
                )
                if projected is not None:
                    emitted.append(projected)
        resolved_completed_at: datetime | str | None = (
            completed_at if completed_at is not None else self._default_completed_at
        )
        replay_completion_fallback: datetime | None = None
        if resolved_completed_at is None:
            raw_elapsed = getattr(prompt_result, "elapsed_s", None)
            if (
                not isinstance(raw_elapsed, bool)
                and isinstance(raw_elapsed, (int, float))
                and math.isfinite(float(raw_elapsed))
                and float(raw_elapsed) >= 0.0
            ):
                try:
                    measured_end = self.started_at + timedelta(seconds=float(raw_elapsed))
                except OverflowError:
                    replay_completion_fallback = self.last_event_at or self.started_at
                else:
                    resolved_completed_at = (
                        max(self.last_event_at, measured_end)
                        if self.last_event_at is not None
                        else measured_end
                    )
            else:
                replay_completion_fallback = self.last_event_at or self.started_at
        final = self.project_completion(
            validated_result=validated_result,
            stop_reason=prompt_result.stop_reason,
            timestamp=resolved_completed_at,
            _replay_fallback=replay_completion_fallback,
        )
        if final is not None:
            emitted.append(final)
        return tuple(emitted)

    def to_board_run_observation(
        self,
        *,
        run_id: str,
        session_id: str,
        work_id: str,
        worktree_id: str,
        source_id: str = "acp-runner",
        observed_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Return a `code_mower.boardObservation.v1` compatible `run` object."""

        effective_event_at = (
            self._terminal_at if self._terminal_at is not None else self.last_event_at
        )
        parsed_obs = _try_parse_timestamp(observed_at) if observed_at is not None else None
        now = _utc_now(parsed_obs or effective_event_at or self.started_at)
        sanitized_prov = self._sanitized_provenance_dict()
        provider_id = (
            sanitized_prov["agent_product"]
            if (
                sanitized_prov["agent_product"] != "unknown"
                and _IDENTIFIER_RE.fullmatch(sanitized_prov["agent_product"])
            )
            else "acp"
        )
        lifecycle = remote_lifecycle_projection(
            {
                "state": self._lifecycle_state,
                "reason": self._lifecycle_reason,
                "next_action": "none",
                "counts": {
                    "dispatch": 1,
                    "message": 0,
                    "cancel": min(self._cancellations, 10_000),
                    "collect": min(self._completions, 10_000),
                },
            }
        )
        basis = (
            "provider_reported"
            if self._phase in {"provider_progress", "waiting_for_user", "waiting_for_approval"}
            else "observed"
        )
        reported_stage = (
            self._reported_stage or ("reviewing" if self.role == "reviewer" else "implementing")
            if self._phase == "provider_progress"
            else None
        )
        heartbeat = (
            _iso_utc(self.last_event_at)
            if self.last_event_at is not None
            else (
                _iso_utc(self.started_at)
                if self._start_time_measured
                and self._phase
                in {"observed_running", "provider_progress", "waiting_for_user", "waiting_for_approval"}
                else None
            )
        )
        run = {
            "id": run_id,
            "binding": {
                "session_id": session_id,
                "work_id": work_id,
                "repository": self.repository,
                "worktree_id": worktree_id,
            },
            "provider": provider_id,
            "role": self.role,
            "phase": self._phase,
            "basis": basis,
            "reported_stage": reported_stage,
            "source_id": source_id,
            "event_at": _iso_utc(effective_event_at) if effective_event_at else None,
            "observed_at": _iso_utc(now),
            "heartbeat_at": (
                heartbeat
                if self._phase
                in {"observed_running", "provider_progress", "waiting_for_user", "waiting_for_approval"}
                else None
            ),
            "lifecycle": lifecycle,
        }
        return run

    def to_board_measurements(
        self,
        *,
        observed_at: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Return a `code_mower.boardObservation.v1` compatible `measurements` block."""

        elapsed_s = self._measured_elapsed_seconds(observed_at=observed_at)
        elapsed_measurement: dict[str, Any]
        if elapsed_s is not None:
            elapsed_measurement = {
                "value": elapsed_s,
                "coverage": "complete",
                "observed": 1,
                "total": 1,
            }
        else:
            elapsed_measurement = {
                "value": None,
                "coverage": "unavailable",
                "observed": 0,
                "total": None,
            }
        cost = self.cost_tracker.snapshot()
        cost_truncated_without_settlement = (
            (self._updates_truncated or self._dropped_updates_reported > 0)
            and cost["status"] != "settled"
        )
        cost_usd_measurement: dict[str, Any]
        # boardObservation.v1 work.measurements.cost_usd has no scope field;
        # only export run-attributable ("run"/"turn") USD cost so cumulative
        # "session"-scoped totals cannot double-count across jobs sharing a session,
        # and mark cost unavailable if stream updates were dropped without an
        # authoritative settled final total.
        if (
            not cost_truncated_without_settlement
            and cost["status"] in ALLOWED_COST_SETTLEMENTS
            and cost["currency"] == "USD"
            and cost["scope"] in {"run", "turn"}
            and cost["cumulative_amount"] is not None
        ):
            cost_usd_measurement = {
                "value": cost["cumulative_amount"],
                "coverage": "complete" if cost["status"] == "settled" else "partial",
                "observed": 1,
                "total": 1 if cost["status"] == "settled" else 2,
            }
        else:
            cost_usd_measurement = {
                "value": None,
                "coverage": "unavailable",
                "observed": 0,
                "total": None,
            }

        return {
            "elapsed_seconds": elapsed_measurement,
            "cost_usd": cost_usd_measurement,
            "quality_score": {
                "value": None,
                "coverage": "unavailable",
                "observed": 0,
                "total": None,
            },
            "productivity_count": {
                "value": None,
                "coverage": "unavailable",
                "observed": 0,
                "total": None,
            },
            "provenance_count": {
                "value": 1,
                "coverage": "complete",
                "observed": 1,
                "total": 1,
            },
        }

    def to_cloud_event(
        self,
        *,
        validated_result: AcpValidatedReviewResult | AcpValidatedBuilderResult | None = None,
        team_id: str = "",
        install_id: str = "",
        source: str = "acp-runner",
        lens: str = "base",
        observed_at: datetime | None = None,
        pr_number: int | None = None,
    ) -> dict[str, Any]:
        """Project into Code Mower's existing `code_mower.benchmarkEvent.v1` schema.

        Uses existing `reviewer_run` / `builder_run` event types only (zero
        uncoordinated cloud schema changes) and validates the result through
        `validate_cloud_event` before returning.
        """

        if validated_result is not None:
            self._assert_matching_validated_result(validated_result)

        parsed_obs = _try_parse_timestamp(observed_at) if observed_at is not None else None
        now = _utc_now(
            parsed_obs
            or self._terminal_at
            or self._transport_completed_at
            or self.last_event_at
            or self.started_at
        )
        event_type = "reviewer_run" if self.role == "reviewer" else "builder_run"
        cost = self.cost_tracker.snapshot()
        elapsed_s = self._measured_elapsed_seconds(observed_at=observed_at)

        if self._validated_result is not None:
            effective_validated = self._validated_result
        elif validated_result is not None and (
            not self._is_terminal()
            or (
                self._transport_completion_recorded
                and not self._validated_completion_recorded
                and not self._cancelled_recorded
                and not validated_result.accepted
            )
        ):
            effective_validated = validated_result
        else:
            effective_validated = None
        is_permission_paused = (
            effective_validated is not None
            and not effective_validated.accepted
            and effective_validated.reason == "permission_paused"
        )
        status = "unknown"
        if (
            self._cancelled_recorded
            or self._phase == "cancelled"
            or (effective_validated is not None and effective_validated.reason == "cancelled")
        ):
            status = "cancelled"
        elif is_permission_paused or (
            not self._is_terminal()
            and self._phase == "waiting_for_approval"
            and effective_validated is None
        ):
            status = "waiting_for_approval"
        elif isinstance(effective_validated, AcpValidatedReviewResult):
            status = effective_validated.outcome.lower()
        elif isinstance(effective_validated, AcpValidatedBuilderResult):
            status = effective_validated.outcome.lower()
        elif self._phase == "failed":
            status = "failed"

        effective_tool_counts_incomplete = self._tool_call_counts_are_incomplete()
        metrics: dict[str, Any] = {
            "permission_waits": self._permission_waits,
            "updates_deduplicated": self._updates_deduplicated,
            "dropped_updates_reported": self._dropped_updates_reported,
            "dropped_permission_events_reported": self._dropped_permission_events_reported,
        }
        if not effective_tool_counts_incomplete:
            metrics["tool_calls_started"] = self._tool_calls_started
            metrics["tool_calls_completed"] = self._tool_calls_completed
            metrics["tool_calls_failed"] = self._tool_calls_failed
            metrics["tool_calls_cancelled"] = self._tool_calls_cancelled
        if elapsed_s is not None:
            metrics["wall_seconds"] = elapsed_s
        cost_truncated_without_settlement = (
            (self._updates_truncated or self._dropped_updates_reported > 0)
            and cost["status"] != "settled"
        )
        # Only export run-attributable ("run"/"turn") USD cost into cloud run
        # metrics so session-scoped cumulative totals cannot double-count when
        # summed across jobs, and omit truncated non-settled spend so downstream
        # rollups never treat a partial cost snapshot as full reported spend.
        if (
            not cost_truncated_without_settlement
            and cost["status"] in ALLOWED_COST_SETTLEMENTS
            and cost["currency"] == "USD"
            and cost["scope"] in {"run", "turn"}
            and cost["cumulative_amount"] is not None
        ):
            metrics["cost_usd"] = cost["cumulative_amount"]

        effective_reconcile = self._reconciliation_required or (
            effective_validated is not None and bool(effective_validated.reconciliation_required)
        )
        effective_cost_status = "unknown" if cost_truncated_without_settlement else cost["status"]
        effective_cost_settlement = (
            "unknown" if cost_truncated_without_settlement else (cost["settlement"] or "unknown")
        )
        sanitized_prov = self._sanitized_provenance_dict()
        sanitized_prov_obj = AcpProvenance(**sanitized_prov)
        dimensions: dict[str, Any] = {
            "job_id": self._telemetry_job_id,
            "transport": sanitized_prov["transport"],
            "agent_product": sanitized_prov["agent_product"],
            "adapter_version": sanitized_prov["adapter_version"],
            "phase": self._phase,
            "reason": self._reason if self._reason in BOARD_OBSERVATION_REASONS else "none",
            "cost_status": effective_cost_status,
            "cost_currency": (
                "unknown" if cost_truncated_without_settlement else (cost["currency"] or "unknown")
            ),
            "cost_scope": (
                "unknown" if cost_truncated_without_settlement else (cost["scope"] or "unknown")
            ),
            "cost_provenance": (
                "unknown"
                if cost_truncated_without_settlement
                else (cost["provenance"] or "unknown")
            ),
            "cost_settlement": effective_cost_settlement,
            "billing_usage_status": "unknown",
            "updates_truncated": self._updates_truncated,
            "permission_events_truncated": self._permission_events_truncated,
            "tool_call_counts_incomplete": effective_tool_counts_incomplete,
            "timing_available": elapsed_s is not None,
            "reconciliation_required": effective_reconcile,
        }
        if effective_validated is not None:
            dimensions["head_sha"] = effective_validated.expected_head_sha
            dimensions["validated"] = effective_validated.accepted
        validated_pr_number = (
            effective_validated.pr_number
            if isinstance(effective_validated, AcpValidatedReviewResult)
            else None
        )
        resolved_pr_number: int | None = validated_pr_number if validated_pr_number is not None else self.pr_number
        if pr_number is not None:
            if type(pr_number) is not int or pr_number <= 0:
                raise ValueError("pr_number must be a positive integer")
            if resolved_pr_number is not None and pr_number != resolved_pr_number:
                raise ValueError(
                    f"pr_number ({pr_number}) does not match bound pr_number ({resolved_pr_number})"
                )
            resolved_pr_number = pr_number
        if resolved_pr_number is not None:
            dimensions["pr_number"] = resolved_pr_number

        event = {
            "schema": CLOUD_EVENT_SCHEMA,
            "event_id": str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"acp:{self.repository}:{self._telemetry_job_id}")
            ),
            "event_type": event_type,
            "created_at": _iso_utc(now),
            "repo_slug": self.repository,
            "team_id": team_id,
            "install_id": install_id,
            "source": source,
            "provider": sanitized_prov["agent_product"],
            "lens": lens,
            "status": status,
            "tool": sanitized_prov_obj.to_tool_provenance(lens=lens, source=source),
            "metrics": metrics,
            "dimensions": dimensions,
        }
        assert_sanitized_telemetry_payload(event)
        return validate_cloud_event(event)


__all__ = [
    "ALLOWED_COST_PROVENANCES",
    "ALLOWED_COST_SCOPES",
    "ALLOWED_COST_SETTLEMENTS",
    "ALLOWED_ERROR_CODES",
    "ALLOWED_STOP_REASONS",
    "ALLOWED_TOOL_CATEGORIES",
    "ALLOWED_TOOL_STATUSES",
    "DEFAULT_MAX_RETAINED_EVENTS",
    "DEFAULT_MAX_TRACKED_KEYS",
    "ISO_4217_CURRENCY_CODES",
    "TERMINAL_TOOL_STATUSES",
    "AcpCostObservationResult",
    "AcpCostTracker",
    "AcpTelemetryPrivacyError",
    "AcpTelemetryProjector",
    "assert_sanitized_telemetry_payload",
]
