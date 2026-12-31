"""Opt-in, fail-open, metadata-only Cloud Gate -> codemower.com internal events emitter.

Emits ``code_mower.gateEvent.v1`` events (``gate_evaluation``, ``pr_lifecycle``,
and ``worker_heartbeat``) strictly when the operator opts in via
``CODE_MOWER_GATE_S2S_SECRET`` and an explicit endpoint. Payloads carry only
bounded metadata (sanitized single-line ``pr_title``, canonical
``builder_vendor``, ``p2_round``/``p2_round_limit``, and operator-assigned
``worker_id`` without raw hostnames, diffs, patches, or source code).
"""
from __future__ import annotations

import hashlib, hmac, json, logging, math, os, re, threading, time  # noqa: E401
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from typing import Any
from urllib import error as urlerror, parse as urlparse, request as urlrequest

from .. import audit_publication as publication, vendor_families
from ..cloud_client.bundle import UNSAFE_METADATA_VALUE_PATTERNS
from ..cloud_client.events import utc_now
from ..provider_registry import REFERENCE_PROVIDERS
from .cloud_telemetry import CLOUD_ENDPOINT_ENV, DEFAULT_HTTP_TIMEOUT_SECONDS, DEFAULT_MAX_QUEUE_SIZE, MAX_RESPONSE_BYTES, _NoRedirectHandler, _validate_endpoint
from .profiles import is_valid_repo_slug

_LOGGER = logging.getLogger(__name__)
GATE_S2S_SECRET_ENV, GATE_EVENTS_ENDPOINT_ENV = "CODE_MOWER_GATE_S2S_SECRET", "CODE_MOWER_GATE_EVENTS_ENDPOINT"
GATE_SYNC_INSTALLATION_ENDPOINT_ENV = "CODE_MOWER_GATE_SYNC_INSTALLATION_ENDPOINT"
GATE_EVENTS_PATH, GATE_EVENT_SCHEMA_VERSION = "/api/internal/gate/events", "code_mower.gateEvent.v1"
GATE_SYNC_INSTALLATION_PATH, GATE_INSTALLATION_SYNC_SCHEMA_VERSION = "/api/internal/gate/sync-installation", "code_mower.gateInstallationSync.v1"
GATE_INSTALLATION_SYNC_ACTIONS = frozenset({"upsert_repos", "remove_repos", "installation_status"})
GATE_INSTALLATION_STATUSES = frozenset({"active", "suspended", "uninstalled"})
GATE_INSTALLATION_ACCOUNT_TYPES = frozenset({"User", "Organization"})
INSTALLATION_SYNC_REQUIRED_KEYS = frozenset({"schema_version", "idempotency_key", "installation_id", "action", "repositories", "removed_repository_ids", "event_at"})
INSTALLATION_SYNC_ALLOWED_KEYS = INSTALLATION_SYNC_REQUIRED_KEYS | frozenset({"account_login", "account_type", "status"})
INSTALLATION_SYNC_REPO_REQUIRED_KEYS = frozenset({"github_repository_id", "full_name"})
INSTALLATION_SYNC_REPO_ALLOWED_KEYS = INSTALLATION_SYNC_REPO_REQUIRED_KEYS | frozenset({"default_branch", "enforcement_mode", "policy_preset"})
MAX_INSTALLATION_SYNC_REPOS = 500
_ACCOUNT_LOGIN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")
PG_INT4_MAX, JS_MAX_SAFE_INT, GATE_EVENT_MAX_BYTES = 2_147_483_647, 9_007_199_254_740_991, 256 * 1024
GATE_STATES, GATE_ENFORCEMENT_MODES = frozenset({"ready", "waiting", "needs_fix", "needs_you"}), frozenset({"shadow", "enforce"})
GATE_EVALUATION_KINDS, GATE_POLICY_PRESETS = frozenset({"live_shadow", "live_enforced", "historical_replay"}), frozenset({"solo", "team", "regulated"})
GATE_PR_STATES, GATE_DELIVERY_STATUSES = frozenset({"open", "closed", "merged"}), frozenset({"queued", "in_progress", "completed", "terminal_failed"})
GATE_LANE_STATUSES, GATE_LANE_FRESHNESS_STATES = frozenset({"pass", "blocked", "pending", "skipped", "error", "stale", "excluded"}), frozenset({"fresh", "stale", "missing", "unknown"})
LANE_SUMMARY_ALLOWED_KEYS = frozenset({"lane_id", "status", "display_name", "freshness", "head_sha", "findings_count", "p0_count", "p1_count", "p2_count", "p3_count", "check_url", "updated_at"})
USAGE_TELEMETRY_ALLOWED_KEYS = frozenset({"estimated_max_cents", "actual_cents", "input_tokens", "output_tokens", "duration_ms", "rest_calls", "graphql_points", "etag_304_hits", "provider_vendor", "model_id", "billing_mode", "reservation_idempotency_key"})
PR_CONTEXT_OPTIONAL_KEYS = frozenset({"pr_title", "builder_vendor", "p2_round", "p2_round_limit"})
PR_LIFECYCLE_REQUIRED_KEYS = frozenset({"schema_version", "event_kind", "installation_id", "repository_id", "pr_number", "pr_state", "event_at"})
PR_LIFECYCLE_ALLOWED_KEYS = PR_LIFECYCLE_REQUIRED_KEYS | PR_CONTEXT_OPTIONAL_KEYS
GATE_EVENT_ALLOWED_KEYS = frozenset({"schema_version", "idempotency_key", "delivery_id", "trigger_event_id", "evaluation_kind", "installation_id", "repository_id", "pr_number", "head_sha", "gate_state", "enforcement_mode", "policy_version", "policy_preset", "event_at", "lane_summaries", "check_run_url", "usage_telemetry", "delivery_status", "retry_count", "last_error"}) | PR_CONTEXT_OPTIONAL_KEYS
GATE_EVENT_REQUIRED_KEYS = frozenset({"schema_version", "idempotency_key", "delivery_id", "trigger_event_id", "evaluation_kind", "installation_id", "repository_id", "pr_number", "head_sha", "gate_state", "enforcement_mode", "event_at"})
WORKER_LANE_HEALTH_STATES = frozenset({"healthy", "degraded", "unavailable", "unknown"})
WORKER_HEARTBEAT_REQUIRED_KEYS = frozenset({"schema_version", "event_kind", "idempotency_key", "installation_id", "worker_id", "cli_version", "lane_health", "active_count", "queued_count", "event_at"})
WORKER_HEARTBEAT_ALLOWED_KEYS = WORKER_HEARTBEAT_REQUIRED_KEYS
_LANE_STATUS_PRECEDENCE = {"blocked": 6, "error": 5, "pending": 4, "stale": 3, "pass": 2, "skipped": 1, "excluded": 0}
FORBIDDEN_CONTENT_KEYS = frozenset({"diff", "patch", "source_code", "file_contents", "raw_findings", "finding_prose", "diff_hunk", "file_patch", "source_files", "raw_diff", "pr_diff", "code_snippet"})
_LANE_ALIASES = vendor_families.reconciler_lane_aliases(REFERENCE_PROVIDERS)
KNOWN_AUDIT_LANE_IDS = frozenset({_LANE_ALIASES.get(t, t) for raw in REFERENCE_PROVIDERS if (t := vendor_families.normalize_vendor_token(raw))} | {v[0] for v in vendor_families.PREFLIGHT_PROVIDERS.values()} | {"cursor-bugbot", "cursor-cloud-agent"}) - {"human"}
_SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
_ISO_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)\Z")
_CONTROL_OR_LINE_SEP_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_BUILDER_VENDOR_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z")
_WORKER_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}\Z")
_CLI_VERSION_RE = re.compile(r"^[0-9A-Za-z._+-]{1,64}\Z")
_WORKER_LANE_RE = re.compile(r"^[a-z0-9_-]{1,32}\Z")
MAX_PR_TITLE_CHARS, MAX_P2_ROUND, MAX_WORKER_LANE_HEALTH_ENTRIES, MAX_WORKER_ACTIVE_COUNT, MAX_WORKER_QUEUED_COUNT = 200, 99, 16, 1000, 10_000
_USAGE_INT_KEYS = frozenset({"estimated_max_cents", "actual_cents", "input_tokens", "output_tokens", "duration_ms", "rest_calls", "graphql_points", "etag_304_hits"})
_USAGE_STR_MAX_LENS = {"provider_vendor": 64, "model_id": 128, "billing_mode": 64, "reservation_idempotency_key": 256}
_NEEDS_YOU_REASONS = frozenset({"owner_hold_label", "protected_path_owner_approval_required", "test_integrity_guard_triggered", "p2_round_limit_owner_approval_required", "owner_decision_required"})
_SCALAR_TYPES = (str, int, bool, type(None))
_UNSAFE_VALUE_PATTERNS = (*UNSAFE_METADATA_VALUE_PATTERNS, *publication.SECRET_OR_DENYLIST_PATTERNS)


def _derive_gate_path_endpoint(base_url: str, target_path: str, *, strip_suffixes: tuple[str, ...], replace_unknown_path: bool, allow_insecure_localhost: bool = True) -> str:
    parsed = urlparse.urlsplit(_validate_endpoint(base_url, allow_insecure_localhost=allow_insecure_localhost))
    path = parsed.path.rstrip("/")
    if path.endswith(target_path):
        new_path = path
    elif (matched := next((sfx for sfx in strip_suffixes if path.endswith(sfx)), None)) is not None:
        new_path = f"{path[:-len(matched)]}{target_path}"
    else:
        new_path = target_path if replace_unknown_path else f"{path}{target_path}"
    return _validate_endpoint(urlparse.urlunsplit((parsed.scheme, parsed.netloc, new_path, "", "")), allow_insecure_localhost=allow_insecure_localhost)


def resolve_gate_sync_installation_endpoint(env: Mapping[str, str] | None = None, *, allow_insecure_localhost: bool = True) -> str | None:
    src = os.environ if env is None else env
    if explicit := str(src.get(GATE_SYNC_INSTALLATION_ENDPOINT_ENV) or "").strip():
        return _validate_endpoint(explicit, allow_insecure_localhost=allow_insecure_localhost)
    if events_ep := str(src.get(GATE_EVENTS_ENDPOINT_ENV) or "").strip():
        return _derive_gate_path_endpoint(events_ep, GATE_SYNC_INSTALLATION_PATH, strip_suffixes=(GATE_EVENTS_PATH,), replace_unknown_path=True, allow_insecure_localhost=allow_insecure_localhost)
    if cloud_ep := str(src.get(CLOUD_ENDPOINT_ENV) or "").strip():
        return _derive_gate_path_endpoint(cloud_ep, GATE_SYNC_INSTALLATION_PATH, strip_suffixes=("/api/ingest", GATE_EVENTS_PATH), replace_unknown_path=False, allow_insecure_localhost=allow_insecure_localhost)
    return None


def resolve_gate_events_endpoint(env: Mapping[str, str] | None = None, *, allow_insecure_localhost: bool = True) -> str | None:
    src = os.environ if env is None else env
    if explicit := str(src.get(GATE_EVENTS_ENDPOINT_ENV) or "").strip(): return _validate_endpoint(explicit, allow_insecure_localhost=allow_insecure_localhost)  # noqa: E701
    if not (cloud_ep := str(src.get(CLOUD_ENDPOINT_ENV) or "").strip()): return None  # noqa: E701
    return _derive_gate_path_endpoint(cloud_ep, GATE_EVENTS_PATH, strip_suffixes=("/api/ingest",), replace_unknown_path=False, allow_insecure_localhost=allow_insecure_localhost)

def compute_gate_request_signature(secret: str, timestamp_seconds: int, method: str, path_with_query: str, raw_body: bytes | str = b"") -> str:
    """Compute ``sha256=<hex>`` matching ``codemower.com/src/lib/gate-s2s-auth.ts``."""
    norm_method = str(method or "").strip().upper()
    if not isinstance(secret, str) or not secret or type(timestamp_seconds) is not int or timestamp_seconds < 0 or not norm_method: raise ValueError("invalid secret, timestamp_seconds, or method")  # noqa: E701
    norm_path = str(path_with_query or "/")
    norm_path = norm_path if norm_path.startswith("/") else f"/{norm_path}"
    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
    signing_input = f"{timestamp_seconds}.{norm_method}.{norm_path}.{hashlib.sha256(body_bytes).hexdigest()}"
    return f"sha256={hmac.new(secret.encode('utf-8'), signing_input.encode('utf-8'), hashlib.sha256).hexdigest()}"

def find_forbidden_content_key(value: Any, *, max_depth: int = 16, _path: str = "", _depth: int = 0) -> str | None:
    if _depth > max_depth: return _path or "[max_depth_exceeded]"  # noqa: E701
    is_seq = isinstance(value, (list, tuple))
    for key, nested in (enumerate(value) if is_seq else (value.items() if isinstance(value, Mapping) else ())):
        nxt = f"{_path}[{key}]" if is_seq else (f"{_path}.{key}" if _path else str(key))
        if isinstance(value, Mapping) and str(key).lower() in FORBIDDEN_CONTENT_KEYS: return nxt  # noqa: E701
        if (hit := find_forbidden_content_key(nested, max_depth=max_depth, _path=nxt, _depth=_depth + 1)) is not None: return hit  # noqa: E701
    return None

def _is_safe_scalar(val: Any) -> bool:
    return isinstance(val, _SCALAR_TYPES) and (not isinstance(val, str) or not any(p.search(val) for p in _UNSAFE_VALUE_PATTERNS))

_PR_TITLE_EXTRA_UNSAFE_RE = re.compile(
    r"\b(?:def|class|function)\s+\w+\s*[:(]"
    r"|\b(?:print|console\.log)\s*\("
    r"|\bfrom\s+[A-Za-z_][\w.]*\s+import\b"
    r"|\b(?:secret|token|password|passwd|apikey|api[_-]?key|credential|authorization|private[_-]?key)\s*[:=]\s*\S+"
    r"|\b(?:secret|token|password|passwd|apikey|api[_-]?key|credential)\s+(?=\S*[0-9/_+=.-])\S{4,}"
    r"|\b(?:bearer|basic)\s+\S+"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|\b(?:pypi|glpat|npm|shpat|whsec|rk_live|pk_live|sq0[a-z]{3})[_-][A-Za-z0-9_-]{8,}"
    r"|\bssh-(?:rsa|ed25519)\s+[A-Za-z0-9+/=]{16,}",
    re.IGNORECASE,
)

def _is_unsafe_pr_title(text: str) -> bool:
    return any(p.search(text) for p in _UNSAFE_VALUE_PATTERNS) or publication.contains_unsafe_finding_text(text) or _PR_TITLE_EXTRA_UNSAFE_RE.search(text) is not None

def sanitize_pr_title(raw: str | None) -> str | None:
    """Return a single-line, <=200-char, privacy-safe PR title or ``None``."""
    if not isinstance(raw, str): return None  # noqa: E701
    collapsed = " ".join(_CONTROL_OR_LINE_SEP_RE.sub(" ", raw).split())
    if not collapsed or _is_unsafe_pr_title(collapsed): return None  # noqa: E701
    truncated = collapsed[:MAX_PR_TITLE_CHARS].strip()
    return None if (not truncated or _is_unsafe_pr_title(truncated)) else truncated

def sanitize_builder_vendor(raw: Any) -> str | None:
    if not isinstance(raw, str): return None  # noqa: E701
    cleaned = raw.strip().lower()
    return cleaned if (_BUILDER_VENDOR_RE.fullmatch(cleaned) is not None and _is_safe_scalar(cleaned)) else None

def _validate_pr_context_fields(parsed: Mapping[str, Any]) -> None:
    if (title := parsed.get("pr_title")) is not None:
        if not isinstance(title, str) or not title or len(title) > MAX_PR_TITLE_CHARS or title != title.strip() or _CONTROL_OR_LINE_SEP_RE.search(title) is not None or _is_unsafe_pr_title(title):
            raise ValueError("invalid pr_title")
    if (vendor := parsed.get("builder_vendor")) is not None:
        if not isinstance(vendor, str) or _BUILDER_VENDOR_RE.fullmatch(vendor) is None:
            raise ValueError("invalid builder_vendor")
    if (p2_r := parsed.get("p2_round")) is not None:
        if type(p2_r) is not int or not (0 <= p2_r <= MAX_P2_ROUND):
            raise ValueError("invalid p2_round")
    if (p2_lim := parsed.get("p2_round_limit")) is not None:
        if type(p2_lim) is not int or not (1 <= p2_lim <= MAX_P2_ROUND):
            raise ValueError("invalid p2_round_limit")

def _validate_worker_lane_health_wire(lane_health: Any) -> None:
    if not isinstance(lane_health, dict) or len(lane_health) > MAX_WORKER_LANE_HEALTH_ENTRIES:
        raise ValueError("invalid lane_health")
    for lane, status in lane_health.items():
        if not isinstance(lane, str) or _WORKER_LANE_RE.fullmatch(lane) is None or not _is_safe_scalar(lane):
            raise ValueError("invalid lane_health lane")
        if not isinstance(status, str) or status not in WORKER_LANE_HEALTH_STATES:
            raise ValueError("invalid lane_health status")

def _is_valid_kind_mode_pair(evaluation_kind: str, enforcement_mode: str) -> bool:
    if evaluation_kind == "live_enforced":
        return enforcement_mode == "enforce"
    if evaluation_kind == "live_shadow":
        return enforcement_mode == "shadow"
    return evaluation_kind == "historical_replay" and enforcement_mode in GATE_ENFORCEMENT_MODES

def _validate_lane_summary_wire(item: Any) -> None:
    if not isinstance(item, dict) or not set(item).issubset(LANE_SUMMARY_ALLOWED_KEYS) or not all(_is_safe_scalar(v) for v in item.values()):
        raise ValueError("invalid lane_summaries metadata")
    lane_id = item.get("lane_id")
    if _single_line(lane_id, "lane_id", 64) != lane_id:
        raise ValueError("invalid lane_summary lane_id")
    if not isinstance(item.get("status"), str) or item["status"] not in GATE_LANE_STATUSES:
        raise ValueError("invalid lane_summary status")
    if "display_name" in item and _single_line(item["display_name"], "display_name", 80) != item["display_name"]:
        raise ValueError("invalid lane_summary display_name")
    if "updated_at" in item and _iso_dt(item["updated_at"]) != item["updated_at"]:
        raise ValueError("invalid lane_summary updated_at")
    if "freshness" in item and (not isinstance(item["freshness"], str) or item["freshness"] not in GATE_LANE_FRESHNESS_STATES):
        raise ValueError("invalid lane_summary freshness")
    if "head_sha" in item and (not isinstance(item["head_sha"], str) or not _SHA_RE.fullmatch(item["head_sha"])):
        raise ValueError("invalid lane_summary head_sha")
    for key in ("findings_count", "p0_count", "p1_count", "p2_count", "p3_count"):
        if key in item and (type(item[key]) is not int or not (0 <= item[key] <= PG_INT4_MAX)):
            raise ValueError(f"invalid lane_summary {key}")
    if "check_url" in item and _https_url(item["check_url"], 512) != item["check_url"]:
        raise ValueError("invalid lane_summary check_url")

def _validate_usage_telemetry_wire(usage: Any) -> None:
    if not isinstance(usage, dict) or not set(usage).issubset(USAGE_TELEMETRY_ALLOWED_KEYS) or not all(_is_safe_scalar(v) for v in usage.values()):
        raise ValueError("invalid usage_telemetry metadata")
    for key, val in usage.items():
        if key in _USAGE_INT_KEYS:
            if type(val) is not int or not (0 <= val <= PG_INT4_MAX):
                raise ValueError(f"invalid usage_telemetry {key}")
        elif _single_line(val, key, _USAGE_STR_MAX_LENS[key]) != val:
            raise ValueError(f"invalid usage_telemetry {key}")

def _validate_wire_metadata_payload(parsed: Any) -> None:
    if not isinstance(parsed, dict) or parsed.get("schema_version") != GATE_EVENT_SCHEMA_VERSION or find_forbidden_content_key(parsed) is not None:
        raise ValueError("invalid or forbidden gate event payload")
    keys = set(parsed)
    if parsed.get("event_kind") == "pr_lifecycle":
        if not PR_LIFECYCLE_REQUIRED_KEYS.issubset(keys) or not keys.issubset(PR_LIFECYCLE_ALLOWED_KEYS) or not all(_is_safe_scalar(v) for v in parsed.values()):
            raise ValueError("incomplete, unexpected, or unsafe pr_lifecycle field")
        _pos_int(parsed["installation_id"], "installation_id")
        _pos_int(parsed["repository_id"], "repository_id")
        _pos_int(parsed["pr_number"], "pr_number", PG_INT4_MAX)
        if not isinstance(parsed["pr_state"], str) or parsed["pr_state"] not in GATE_PR_STATES:
            raise ValueError("invalid pr_state")
        if _iso_dt(parsed["event_at"]) != parsed["event_at"]:
            raise ValueError("invalid event_at")
        _validate_pr_context_fields(parsed)
        return
    if parsed.get("event_kind") == "worker_heartbeat":
        if keys != WORKER_HEARTBEAT_REQUIRED_KEYS or not all(_is_safe_scalar(v) for k, v in parsed.items() if k != "lane_health"):
            raise ValueError("incomplete, unexpected, or unsafe worker_heartbeat field")
        if _single_line(parsed["idempotency_key"], "idempotency_key", 256) != parsed["idempotency_key"]:
            raise ValueError("invalid idempotency_key")
        _pos_int(parsed["installation_id"], "installation_id")
        if not isinstance(parsed["worker_id"], str) or _WORKER_ID_RE.fullmatch(parsed["worker_id"]) is None:
            raise ValueError("invalid worker_id")
        if not isinstance(parsed["cli_version"], str) or _CLI_VERSION_RE.fullmatch(parsed["cli_version"]) is None:
            raise ValueError("invalid cli_version")
        _validate_worker_lane_health_wire(parsed["lane_health"])
        if type(parsed["active_count"]) is not int or not (0 <= parsed["active_count"] <= MAX_WORKER_ACTIVE_COUNT):
            raise ValueError("invalid active_count")
        if type(parsed["queued_count"]) is not int or not (0 <= parsed["queued_count"] <= MAX_WORKER_QUEUED_COUNT):
            raise ValueError("invalid queued_count")
        if _iso_dt(parsed["event_at"]) != parsed["event_at"]:
            raise ValueError("invalid event_at")
        return
    if not GATE_EVENT_REQUIRED_KEYS.issubset(keys) or not keys.issubset(GATE_EVENT_ALLOWED_KEYS) or parsed.get("last_error") is not None:
        raise ValueError("incomplete or unexpected gate event field")
    if not all(_is_safe_scalar(v) for k, v in parsed.items() if k not in {"lane_summaries", "usage_telemetry"}):
        raise ValueError("unsafe gate event field")
    for key in ("idempotency_key", "delivery_id", "trigger_event_id"):
        if _single_line(parsed[key], key, 256) != parsed[key]:
            raise ValueError(f"invalid {key}")
    _pos_int(parsed["installation_id"], "installation_id")
    _pos_int(parsed["repository_id"], "repository_id")
    _pos_int(parsed["pr_number"], "pr_number", PG_INT4_MAX)
    if _iso_dt(parsed["event_at"]) != parsed["event_at"]:
        raise ValueError("invalid event_at")
    if (
        not isinstance(parsed["head_sha"], str) or not _SHA_RE.fullmatch(parsed["head_sha"])
        or not isinstance(parsed["gate_state"], str) or parsed["gate_state"] not in GATE_STATES
        or not isinstance(parsed["enforcement_mode"], str) or parsed["enforcement_mode"] not in GATE_ENFORCEMENT_MODES
        or not isinstance(parsed["evaluation_kind"], str) or parsed["evaluation_kind"] not in GATE_EVALUATION_KINDS
        or not _is_valid_kind_mode_pair(parsed["evaluation_kind"], parsed["enforcement_mode"])
    ):
        raise ValueError("invalid gate event required field")
    if parsed.get("policy_version") is not None:
        _pos_int(parsed["policy_version"], "policy_version", PG_INT4_MAX)
    if (preset := parsed.get("policy_preset")) is not None and (not isinstance(preset, str) or preset not in GATE_POLICY_PRESETS):
        raise ValueError("invalid policy_preset")
    if (check_url := parsed.get("check_run_url")) is not None and (parsed["evaluation_kind"] == "historical_replay" or _https_url(check_url, 1000) != check_url):
        raise ValueError("invalid check_run_url")
    if "delivery_status" in parsed and (not isinstance(parsed["delivery_status"], str) or parsed["delivery_status"] not in GATE_DELIVERY_STATUSES):
        raise ValueError("invalid delivery_status")
    if "retry_count" in parsed and (type(parsed["retry_count"]) is not int or not (0 <= parsed["retry_count"] <= PG_INT4_MAX)):
        raise ValueError("invalid retry_count")
    _validate_pr_context_fields(parsed)
    lanes, usage = parsed.get("lane_summaries", []), parsed.get("usage_telemetry", {})
    if not isinstance(lanes, list) or len(lanes) > 32:
        raise ValueError("invalid lane_summaries metadata")
    for item in lanes:
        _validate_lane_summary_wire(item)
    _validate_usage_telemetry_wire(usage)

def _pos_int(val: Any, name: str, max_val: int = JS_MAX_SAFE_INT) -> int:
    if type(val) is not int or val <= 0 or val > max_val: raise ValueError(f"{name} must be a positive integer")  # noqa: E701
    return val
def _single_line(val: Any, name: str, max_len: int) -> str:
    cleaned = val.strip() if isinstance(val, str) else ""
    if not cleaned or len(cleaned) > max_len or "\r" in cleaned or "\n" in cleaned: raise ValueError(f"{name} must be single-line")  # noqa: E701
    return cleaned
def _iso_dt(raw: Any, *, default_now: bool = False) -> str:
    if raw is None and default_now: return utc_now()  # noqa: E701
    cleaned = raw.strip() if isinstance(raw, str) else ""
    if not cleaned or len(cleaned) > 64 or not _ISO_DT_RE.fullmatch(cleaned):
        raise ValueError("event_at must be an ISO-8601 datetime with timezone offset")
    normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith("Z") else cleaned
    if datetime.fromisoformat(normalized).tzinfo is None:
        raise ValueError("event_at must be an ISO-8601 datetime with timezone offset")
    return cleaned
def _https_url(raw: Any, max_len: int) -> str | None:
    cleaned = raw.strip() if isinstance(raw, str) else ""
    if not cleaned or len(cleaned) > max_len or "\\" in cleaned or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in cleaned): return None  # noqa: E701
    parsed = urlparse.urlsplit(cleaned)
    with suppress(ValueError):
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None and parsed.port != 0 and not parsed.netloc.endswith(":"):
            return cleaned
    return None

def map_verdict_to_gate_state(state: str, reasons: Sequence[str] = ()) -> str:
    if (norm_state := str(state or "").strip().lower()) == "success": return "ready"  # noqa: E701
    if any((r := str(x or "").strip().lower()) in _NEEDS_YOU_REASONS or "owner" in r or "gate_override" in r for x in reasons if str(x or "").strip()): return "needs_you"  # noqa: E701
    return "needs_fix" if norm_state in {"failure", "error"} else "waiting"

def sanitize_lane_summary(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping): return None  # noqa: E701
    try: lane_id = _single_line(entry.get("lane_id"), "lane_id", 64)  # noqa: E701
    except ValueError: return None  # noqa: E701
    if (status := str(entry.get("status") or "").strip().lower()) not in GATE_LANE_STATUSES: return None  # noqa: E701
    out: dict[str, Any] = {"lane_id": lane_id, "status": status}
    for name, fn in (("display_name", lambda v: _single_line(v, "display_name", 80)), ("updated_at", _iso_dt)):
        if entry.get(name) is not None:
            with suppress(ValueError): out[name] = fn(entry[name])  # noqa: E701
    if (fresh := str(entry.get("freshness") or "").strip().lower()) in GATE_LANE_FRESHNESS_STATES: out["freshness"] = fresh  # noqa: E701
    if isinstance(sha := entry.get("head_sha"), str) and _SHA_RE.fullmatch(sha.strip()): out["head_sha"] = sha.strip().lower()  # noqa: E701
    for key in ("findings_count", "p0_count", "p1_count", "p2_count", "p3_count"):
        if type(val := entry.get(key)) is int and 0 <= val <= PG_INT4_MAX: out[key] = val  # noqa: E701
    if safe_url := _https_url(entry.get("check_url"), 512): out["check_url"] = safe_url  # noqa: E701
    return {k: v for k, v in out.items() if k in LANE_SUMMARY_ALLOWED_KEYS}

def build_lane_summaries_from_verdicts(
    exact_verdicts: Mapping[str, str], labels: Sequence[str], head_sha: str,
    normalize_lane: Callable[[str], str], *, is_excluded: Callable[[str], bool] | None = None,
    allowed_lanes: frozenset[str] = KNOWN_AUDIT_LANE_IDS,
) -> list[dict[str, Any]]:
    excl = is_excluded or (lambda _lane: False)
    normalized_verdicts: dict[str, str] = {}
    for raw_lane, raw_st in sorted(exact_verdicts.items()):
        lane = normalize_lane(raw_lane)
        st = str(raw_st or "").strip().lower()
        if lane not in allowed_lanes or st not in GATE_LANE_STATUSES:
            continue
        prev_st = normalized_verdicts.get(lane)
        if prev_st is None or _LANE_STATUS_PRECEDENCE[st] > _LANE_STATUS_PRECEDENCE[prev_st]:
            normalized_verdicts[lane] = st
    lanes = [{"lane_id": lane, "status": "excluded" if (excl(lane) and st != "blocked") else st, "freshness": "fresh", "head_sha": head_sha} for lane, st in sorted(normalized_verdicts.items())]
    seen = set(normalized_verdicts)
    for label in sorted(labels):
        if label.startswith("needs-") and label.endswith(("-audit", "-review")):
            stem = label[len("needs-") : -len("-audit" if label.endswith("-audit") else "-review")]
            if (lane := normalize_lane(stem)) in allowed_lanes and lane not in seen:
                seen.add(lane)
                lanes.append({"lane_id": lane, "status": "excluded" if excl(lane) else "pending", "freshness": "unknown" if excl(lane) else "missing", "head_sha": head_sha})
    return lanes

def _pr_context_extras(*, pr_title: str | None = None, builder_vendor: str | None = None, p2_round: int | None = None, p2_round_limit: int | None = None) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    if (clean_title := sanitize_pr_title(pr_title)) is not None: extras["pr_title"] = clean_title  # noqa: E701
    if (clean_vendor := sanitize_builder_vendor(builder_vendor)) is not None: extras["builder_vendor"] = clean_vendor  # noqa: E701
    if type(p2_round) is int and 0 <= p2_round <= MAX_P2_ROUND: extras["p2_round"] = p2_round  # noqa: E701
    if type(p2_round_limit) is int and 1 <= p2_round_limit <= MAX_P2_ROUND: extras["p2_round_limit"] = p2_round_limit  # noqa: E701
    return extras

def build_gate_evaluation_event(
    *, installation_id: int, repository_id: int, pr_number: int, head_sha: str, gate_state: str, enforcement_mode: str,
    evaluation_kind: str | None = None, delivery_id: str | None = None, trigger_event_id: str | None = None,
    idempotency_key: str | None = None, event_at: str | None = None, policy_preset: str | None = None,
    policy_version: int | None = None, lane_summaries: Sequence[Mapping[str, Any]] = (),
    check_run_url: str | None = None, delivery_status: str = "completed", source: str = "reconciler",
    pr_title: str | None = None, builder_vendor: str | None = None, p2_round: int | None = None, p2_round_limit: int | None = None,
) -> dict[str, Any]:
    iid, rid, pr_num = _pos_int(installation_id, "installation_id"), _pos_int(repository_id, "repository_id"), _pos_int(pr_number, "pr_number", PG_INT4_MAX)
    sha = head_sha.strip().lower() if isinstance(head_sha, str) else ""
    norm_state, norm_mode = str(gate_state or "").strip().lower(), str(enforcement_mode or "").strip().lower()
    norm_kind = str(evaluation_kind).strip().lower() if evaluation_kind is not None else ("live_enforced" if norm_mode == "enforce" else "live_shadow")
    norm_ds = str(delivery_status or "completed").strip().lower()
    if (
        not _SHA_RE.fullmatch(sha) or norm_state not in GATE_STATES or norm_mode not in GATE_ENFORCEMENT_MODES
        or norm_kind not in GATE_EVALUATION_KINDS or norm_ds not in GATE_DELIVERY_STATUSES
        or not _is_valid_kind_mode_pair(norm_kind, norm_mode)
    ):
        raise ValueError("invalid head_sha, gate_state, enforcement_mode, evaluation_kind, or delivery_status")
    iso_at = _iso_dt(event_at, default_now=True)
    preset = str(policy_preset).strip().lower() if isinstance(policy_preset, str) and policy_preset.strip().lower() in GATE_POLICY_PRESETS else None
    pv = policy_version if type(policy_version) is int and 1 <= policy_version <= PG_INT4_MAX else None
    lanes = [c for raw in lane_summaries if (c := sanitize_lane_summary(raw)) is not None][:32]
    check_url = None if norm_kind == "historical_replay" else _https_url(check_run_url, 1000)
    eval_fp = hashlib.sha256(json.dumps({"iid": iid, "rid": rid, "pr": pr_num, "sha": sha, "kind": norm_kind, "state": norm_state, "mode": norm_mode, "preset": preset, "pv": pv, "lanes": lanes}, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]
    fallback_id = f"{str(source or 'reconciler').strip() or 'reconciler'}:{rid}:{pr_num}:{sha[:12]}:{iso_at}"
    res_did = _single_line(delivery_id if isinstance(delivery_id, str) and delivery_id.strip() else fallback_id, "delivery_id", 256)
    res_tid = _single_line(trigger_event_id if isinstance(trigger_event_id, str) and trigger_event_id.strip() else res_did, "trigger_event_id", 256)
    res_idem = _single_line(idempotency_key, "idempotency_key", 256) if isinstance(idempotency_key, str) and idempotency_key.strip() else f"cg:{hashlib.sha256(f'{res_did}|{eval_fp}'.encode('utf-8')).hexdigest()[:40]}"
    payload: dict[str, Any] = {"schema_version": GATE_EVENT_SCHEMA_VERSION, "idempotency_key": res_idem, "delivery_id": res_did, "trigger_event_id": res_tid, "evaluation_kind": norm_kind, "installation_id": iid, "repository_id": rid, "pr_number": pr_num, "head_sha": sha, "gate_state": norm_state, "enforcement_mode": norm_mode, "policy_version": pv, "policy_preset": preset, "event_at": iso_at, "lane_summaries": lanes, "check_run_url": check_url, "usage_telemetry": {}, "delivery_status": norm_ds, "retry_count": 0, "last_error": None, **_pr_context_extras(pr_title=pr_title, builder_vendor=builder_vendor, p2_round=p2_round, p2_round_limit=p2_round_limit)}
    _validate_wire_metadata_payload(payload)
    return payload

def build_pr_lifecycle_event(
    *, installation_id: int, repository_id: int, pr_number: int, pr_state: str, event_at: str | None = None,
    pr_title: str | None = None, builder_vendor: str | None = None, p2_round: int | None = None, p2_round_limit: int | None = None,
) -> dict[str, Any]:
    if (norm_state := str(pr_state or "").strip().lower()) not in GATE_PR_STATES:
        raise ValueError(f"invalid pr_state: {pr_state!r}")
    payload = {"schema_version": GATE_EVENT_SCHEMA_VERSION, "event_kind": "pr_lifecycle", "installation_id": _pos_int(installation_id, "installation_id"), "repository_id": _pos_int(repository_id, "repository_id"), "pr_number": _pos_int(pr_number, "pr_number", PG_INT4_MAX), "pr_state": norm_state, "event_at": _iso_dt(event_at, default_now=True), **_pr_context_extras(pr_title=pr_title, builder_vendor=builder_vendor, p2_round=p2_round, p2_round_limit=p2_round_limit)}
    _validate_wire_metadata_payload(payload)
    return payload

def build_worker_heartbeat_event(
    *, installation_id: int, worker_id: str, cli_version: str, lane_health: Mapping[str, str],
    active_count: int, queued_count: int, event_at: str | None = None, idempotency_key: str | None = None,
) -> dict[str, Any]:
    iid = _pos_int(installation_id, "installation_id")
    wid = worker_id.strip() if isinstance(worker_id, str) else ""
    ver = cli_version.strip() if isinstance(cli_version, str) else ""
    if _WORKER_ID_RE.fullmatch(wid) is None or _CLI_VERSION_RE.fullmatch(ver) is None:
        raise ValueError("invalid worker_id or cli_version")
    if not isinstance(lane_health, Mapping) or len(lane_health) > MAX_WORKER_LANE_HEALTH_ENTRIES:
        raise ValueError("invalid lane_health")
    norm_health: dict[str, str] = {}
    for raw_lane, raw_status in lane_health.items():
        if not isinstance(raw_lane, str) or not isinstance(raw_status, str):
            raise ValueError("invalid lane_health entry")
        lane, status = raw_lane.strip().lower(), raw_status.strip().lower()
        if _WORKER_LANE_RE.fullmatch(lane) is None or status not in WORKER_LANE_HEALTH_STATES:
            raise ValueError("invalid lane_health entry")
        norm_health[lane] = status
    if type(active_count) is not int or not (0 <= active_count <= MAX_WORKER_ACTIVE_COUNT):
        raise ValueError("invalid active_count")
    if type(queued_count) is not int or not (0 <= queued_count <= MAX_WORKER_QUEUED_COUNT):
        raise ValueError("invalid queued_count")
    iso_at = _iso_dt(event_at, default_now=True)
    dt_norm = f"{iso_at[:-1]}+00:00" if iso_at.endswith("Z") else iso_at
    bucket = int(datetime.fromisoformat(dt_norm).timestamp()) // 60
    res_idem = _single_line(idempotency_key, "idempotency_key", 256) if isinstance(idempotency_key, str) and idempotency_key.strip() else f"worker-heartbeat:{iid}:{wid}:{bucket}"
    payload: dict[str, Any] = {"schema_version": GATE_EVENT_SCHEMA_VERSION, "event_kind": "worker_heartbeat", "idempotency_key": res_idem, "installation_id": iid, "worker_id": wid, "cli_version": ver, "lane_health": norm_health, "active_count": active_count, "queued_count": queued_count, "event_at": iso_at}
    _validate_wire_metadata_payload(payload)
    return payload


def _is_valid_account_login(value: Any) -> bool:
    return isinstance(value, str) and value not in {".", ".."} and ".." not in value and _ACCOUNT_LOGIN_RE.fullmatch(value) is not None and _is_safe_scalar(value)


def _validate_installation_sync_repo_wire(item: Any) -> None:
    if not isinstance(item, dict) or not INSTALLATION_SYNC_REPO_REQUIRED_KEYS.issubset(item) or not set(item).issubset(INSTALLATION_SYNC_REPO_ALLOWED_KEYS) or not all(_is_safe_scalar(v) for v in item.values()):
        raise ValueError("invalid installation sync repository metadata")
    _pos_int(item["github_repository_id"], "github_repository_id")
    fn = item.get("full_name")
    if not isinstance(fn, str) or fn != fn.strip().lower() or not is_valid_repo_slug(fn):
        raise ValueError("invalid installation sync repository full_name")
    if "default_branch" in item and (_single_line(item["default_branch"], "default_branch", 200) != item["default_branch"] or _CONTROL_OR_LINE_SEP_RE.search(item["default_branch"]) is not None):
        raise ValueError("invalid installation sync default_branch")
    if "enforcement_mode" in item and (not isinstance(item["enforcement_mode"], str) or item["enforcement_mode"] not in GATE_ENFORCEMENT_MODES):
        raise ValueError("invalid installation sync enforcement_mode")
    if "policy_preset" in item and (not isinstance(item["policy_preset"], str) or item["policy_preset"] not in GATE_POLICY_PRESETS):
        raise ValueError("invalid installation sync policy_preset")


def _validate_installation_sync_payload(parsed: Any) -> None:
    if not isinstance(parsed, dict) or parsed.get("schema_version") != GATE_INSTALLATION_SYNC_SCHEMA_VERSION or find_forbidden_content_key(parsed) is not None:
        raise ValueError("invalid or forbidden installation sync payload")
    keys = set(parsed)
    if not INSTALLATION_SYNC_REQUIRED_KEYS.issubset(keys) or not keys.issubset(INSTALLATION_SYNC_ALLOWED_KEYS) or not all(_is_safe_scalar(v) for k, v in parsed.items() if k not in {"repositories", "removed_repository_ids"}):
        raise ValueError("incomplete, unexpected, or unsafe installation sync field")
    if _single_line(parsed["idempotency_key"], "idempotency_key", 256) != parsed["idempotency_key"]:
        raise ValueError("invalid idempotency_key")
    _pos_int(parsed["installation_id"], "installation_id")
    action = parsed["action"]
    if not isinstance(action, str) or action not in GATE_INSTALLATION_SYNC_ACTIONS or _iso_dt(parsed["event_at"]) != parsed["event_at"]:
        raise ValueError("invalid installation sync action or event_at")
    if "account_login" in parsed and not _is_valid_account_login(parsed["account_login"]):
        raise ValueError("invalid account_login")
    if "account_type" in parsed and (not isinstance(parsed["account_type"], str) or parsed["account_type"] not in GATE_INSTALLATION_ACCOUNT_TYPES):
        raise ValueError("invalid account_type")
    if "status" in parsed:
        if not isinstance(parsed["status"], str) or parsed["status"] not in GATE_INSTALLATION_STATUSES:
            raise ValueError("invalid installation sync status")
    elif action == "installation_status":
        raise ValueError("installation_status action requires status")
    repos, removed = parsed["repositories"], parsed["removed_repository_ids"]
    if not isinstance(repos, list) or len(repos) > MAX_INSTALLATION_SYNC_REPOS or not isinstance(removed, list) or len(removed) > MAX_INSTALLATION_SYNC_REPOS:
        raise ValueError("invalid installation sync repository lists")
    for item in repos: _validate_installation_sync_repo_wire(item)  # noqa: E701
    for rid in removed: _pos_int(rid, "removed_repository_id")  # noqa: E701
    if (action == "upsert_repos" and not repos) or (action == "remove_repos" and not removed):
        raise ValueError(f"{action} requires non-empty repository list")


def _sanitize_installation_sync_repo(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping): return None  # noqa: E701
    try: rid = _pos_int(entry.get("github_repository_id"), "github_repository_id")  # noqa: E701
    except ValueError: return None  # noqa: E701
    fn = entry.get("full_name").strip().lower() if isinstance(entry.get("full_name"), str) else ""
    if not is_valid_repo_slug(fn) or not _is_safe_scalar(fn): return None  # noqa: E701
    out: dict[str, Any] = {"github_repository_id": rid, "full_name": fn}
    if isinstance(raw_db := entry.get("default_branch"), str) and (db := raw_db.strip()) and len(db) <= 200 and _CONTROL_OR_LINE_SEP_RE.search(db) is None and _is_safe_scalar(db):
        out["default_branch"] = db
    if isinstance(raw_mode := entry.get("enforcement_mode"), str) and (mode := raw_mode.strip().lower()) in GATE_ENFORCEMENT_MODES:
        out["enforcement_mode"] = mode
    if isinstance(raw_preset := entry.get("policy_preset"), str) and (preset := raw_preset.strip().lower()) in GATE_POLICY_PRESETS:
        out["policy_preset"] = preset
    return out


def build_installation_sync_event(
    *, installation_id: int, action: str, account_login: str | None = None, account_type: str | None = None,
    status: str | None = None, repositories: Sequence[Mapping[str, Any]] = (),
    removed_repository_ids: Sequence[int] = (), event_at: str | None = None,
    delivery_id: str | None = None, idempotency_key: str | None = None,
) -> dict[str, Any]:
    iid, norm_action = _pos_int(installation_id, "installation_id"), str(action or "").strip().lower()
    if norm_action not in GATE_INSTALLATION_SYNC_ACTIONS: raise ValueError(f"invalid installation sync action: {action!r}")  # noqa: E701
    norm_status = str(status).strip().lower() if status is not None else None
    if norm_status is not None and norm_status not in GATE_INSTALLATION_STATUSES: raise ValueError(f"invalid installation sync status: {status!r}")  # noqa: E701
    if isinstance(repositories, (str, bytes)) or not isinstance(repositories, Sequence) or isinstance(removed_repository_ids, (str, bytes)) or not isinstance(removed_repository_ids, Sequence):
        raise ValueError("repositories and removed_repository_ids must be sequences")
    dedup_repos = {c["github_repository_id"]: c for raw in repositories if (c := _sanitize_installation_sync_repo(raw)) is not None}
    norm_repos = [dedup_repos[k] for k in sorted(dedup_repos)][:MAX_INSTALLATION_SYNC_REPOS]
    norm_removed = sorted({r for r in removed_repository_ids if type(r) is int and 0 < r <= JS_MAX_SAFE_INT})[:MAX_INSTALLATION_SYNC_REPOS]
    norm_login: str | None = None
    if account_login is not None:
        cleaned_login = account_login.strip() if isinstance(account_login, str) else ""
        if not _is_valid_account_login(cleaned_login): raise ValueError("invalid account_login")  # noqa: E701
        norm_login = cleaned_login
    elif norm_repos:
        norm_login = norm_repos[0]["full_name"].split("/", 1)[0]
    norm_account_type: str | None = None
    if account_type is not None:
        raw_type = account_type.strip().lower() if isinstance(account_type, str) else ""
        norm_account_type = "User" if raw_type == "user" else ("Organization" if raw_type == "organization" else None)
        if norm_account_type is None: raise ValueError(f"invalid account_type: {account_type!r}")  # noqa: E701
    iso_at = _iso_dt(event_at, default_now=True)
    sync_fp = hashlib.sha256(json.dumps({"iid": iid, "action": norm_action, "status": norm_status, "login": norm_login, "type": norm_account_type, "repos": norm_repos, "removed": norm_removed}, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]
    if isinstance(idempotency_key, str) and idempotency_key.strip():
        res_idem = _single_line(idempotency_key, "idempotency_key", 256)
    elif isinstance(delivery_id, str) and delivery_id.strip():
        res_idem = f"cg-sync:{hashlib.sha256(f'{_single_line(delivery_id, "delivery_id", 256)}|{sync_fp}'.encode('utf-8')).hexdigest()[:40]}"
    else:
        res_idem = f"cg-sync:{hashlib.sha256(f'{iso_at}|{sync_fp}'.encode('utf-8')).hexdigest()[:40]}"
    payload: dict[str, Any] = {
        "schema_version": GATE_INSTALLATION_SYNC_SCHEMA_VERSION, "idempotency_key": res_idem, "installation_id": iid,
        **({"account_login": norm_login} if norm_login is not None else {}),
        **({"account_type": norm_account_type} if norm_account_type is not None else {}),
        "action": norm_action, **({"status": norm_status} if norm_status is not None else {}),
        "repositories": norm_repos, "removed_repository_ids": norm_removed, "event_at": iso_at,
    }
    _validate_installation_sync_payload(payload)
    return payload


class GateEventEmitter:
    """Bounded, fail-open background emitter for internal Cloud Gate S2S endpoints."""

    def __init__(self, endpoint: str, secret: str, *, sync_installation_endpoint: str | None = None, max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE, timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS, allow_insecure_localhost: bool = True, clock: Callable[[], float] | None = None) -> None:
        if type(max_queue_size) is not int or max_queue_size <= 0 or isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("max_queue_size and timeout_seconds must be positive")
        cleaned_secret = secret.strip() if isinstance(secret, str) else ""
        if not cleaned_secret or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in cleaned_secret):
            raise ValueError("secret must be printable ASCII without whitespace")
        self.endpoint = _validate_endpoint(endpoint, allow_insecure_localhost=allow_insecure_localhost)
        parsed = urlparse.urlsplit(self.endpoint)
        self._path_with_query = f"{parsed.path or '/'}{f'?{parsed.query}' if parsed.query else ''}"
        self.sync_installation_endpoint = (
            _validate_endpoint(sync_installation_endpoint, allow_insecure_localhost=allow_insecure_localhost)
            if sync_installation_endpoint is not None
            else _derive_gate_path_endpoint(self.endpoint, GATE_SYNC_INSTALLATION_PATH, strip_suffixes=(GATE_EVENTS_PATH,), replace_unknown_path=True, allow_insecure_localhost=allow_insecure_localhost)
        )
        sync_parsed = urlparse.urlsplit(self.sync_installation_endpoint)
        self._sync_path_with_query = f"{sync_parsed.path or '/'}{f'?{sync_parsed.query}' if sync_parsed.query else ''}"
        self._secret, self._max_queue_size, self._timeout = cleaned_secret, max_queue_size, float(timeout_seconds)
        self._clock, self._opener = (clock or time.time), urlrequest.build_opener(_NoRedirectHandler())
        self._cond, self._queue, self._thread, self._closed = threading.Condition(), deque(), None, False
        self._in_flight = self._enqueued = self._sent = self._failed = self._dropped = 0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, allow_insecure_localhost: bool = True) -> GateEventEmitter | None:
        src = os.environ if env is None else env
        if not (secret := str(src.get(GATE_S2S_SECRET_ENV) or "").strip()): return None  # noqa: E701
        try:
            if not (endpoint := resolve_gate_events_endpoint(src, allow_insecure_localhost=allow_insecure_localhost)):
                _LOGGER.warning("Cloud Gate internal events disabled: %s set without endpoint", GATE_S2S_SECRET_ENV)
                return None
            sync_endpoint = resolve_gate_sync_installation_endpoint(src, allow_insecure_localhost=allow_insecure_localhost)
            return cls(endpoint, secret, sync_installation_endpoint=sync_endpoint, allow_insecure_localhost=allow_insecure_localhost)
        except ValueError as exc:
            _LOGGER.warning("Cloud Gate internal events disabled (%s)", exc)
            return None

    def _drop(self, msg: str, *args: Any) -> bool:
        with self._cond: self._dropped += 1  # noqa: E701
        _LOGGER.warning(msg, *args)
        return False

    def _enqueue_for_target(self, payload: Mapping[str, Any], *, endpoint: str, path_with_query: str, validator: Callable[[Any], None], label: str, on_complete: Callable[[bool], None] | None = None) -> bool:
        try:
            if not isinstance(payload, Mapping): raise ValueError("payload must be a mapping")  # noqa: E701
            body = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if len(body) > GATE_EVENT_MAX_BYTES: raise ValueError("payload exceeds GATE_EVENT_MAX_BYTES")  # noqa: E701
            validator(json.loads(body.decode("utf-8")))
        except Exception as exc: return self._drop("Cloud Gate %s payload rejected (%s)", label, type(exc).__name__)  # noqa: E701
        with self._cond:
            if self._closed or len(self._queue) >= self._max_queue_size:
                self._dropped += 1
                if not self._closed: _LOGGER.warning("Cloud Gate event queue full (%d); dropping event", self._max_queue_size)  # noqa: E701
                return False
            self._queue.append((endpoint, path_with_query, body, on_complete)); self._enqueued += 1  # noqa: E702
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="cm-gate-events", daemon=True)
                self._thread.start()
            self._cond.notify()
            return True

    def enqueue(self, payload: Mapping[str, Any]) -> bool:
        return self._enqueue_for_target(payload, endpoint=self.endpoint, path_with_query=self._path_with_query, validator=_validate_wire_metadata_payload, label="event")

    def enqueue_installation_sync(self, payload: Mapping[str, Any], *, on_complete: Callable[[bool], None] | None = None) -> bool:
        return self._enqueue_for_target(payload, endpoint=self.sync_installation_endpoint, path_with_query=self._sync_path_with_query, validator=_validate_installation_sync_payload, label="installation sync", on_complete=on_complete)

    def _emit(self, builder: Callable[..., dict[str, Any]], label: str, **kwargs: Any) -> bool:
        try: return self.enqueue(builder(**kwargs))  # noqa: E701
        except Exception as exc: return self._drop("Cloud Gate %s event skipped (%s)", label, type(exc).__name__)  # noqa: E701
    def emit_gate_evaluation(self, **kwargs: Any) -> bool: return self._emit(build_gate_evaluation_event, "evaluation", **kwargs)  # noqa: E701
    def emit_pr_lifecycle(self, **kwargs: Any) -> bool: return self._emit(build_pr_lifecycle_event, "PR lifecycle", **kwargs)  # noqa: E701
    def emit_worker_heartbeat(self, **kwargs: Any) -> bool: return self._emit(build_worker_heartbeat_event, "worker heartbeat", **kwargs)  # noqa: E701
    def emit_installation_sync(self, *, on_complete: Callable[[bool], None] | None = None, **kwargs: Any) -> bool:
        try: return self.enqueue_installation_sync(build_installation_sync_event(**kwargs), on_complete=on_complete)  # noqa: E701
        except Exception as exc: return self._drop("Cloud Gate installation sync event skipped (%s)", type(exc).__name__)  # noqa: E701
    def _post(self, body: bytes, *, endpoint: str | None = None, path_with_query: str | None = None) -> bool:
        try:
            target_url = endpoint or self.endpoint
            target_path = path_with_query or self._path_with_query
            ts = int(self._clock())
            sig = compute_gate_request_signature(self._secret, ts, "POST", target_path, body)
            req = urlrequest.Request(target_url, data=body, method="POST", headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "code-mower-cloud-gate-events", "x-codemower-timestamp": str(ts), "x-codemower-signature-256": sig})
            with self._opener.open(req, timeout=self._timeout) as resp:
                status = getattr(resp, "status", None) or (resp.getcode() if callable(getattr(resp, "getcode", None)) else None)
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if type(status) is not int or not (200 <= status < 300) or len(raw) > MAX_RESPONSE_BYTES or not raw.strip() or not isinstance(parsed := json.loads(raw.decode("utf-8")), dict) or parsed.get("ok") is not True:
                    _LOGGER.warning("Cloud Gate event upload rejected (HTTP %s)", status)
                    return False
                return True
        except urlerror.HTTPError as exc:
            with suppress(Exception): exc.close()  # noqa: E701
            _LOGGER.warning("Cloud Gate event upload failed with HTTP %s", exc.code)
        except Exception as exc:
            _LOGGER.warning("Cloud Gate event upload failed (%s)", type(exc).__name__)
        return False
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed: self._cond.wait()  # noqa: E701
                if not self._queue and self._closed: return  # noqa: E701
                (target_url, target_path, body, on_complete), self._in_flight = self._queue.popleft(), self._in_flight + 1
            try: ok = self._post(body, endpoint=target_url, path_with_query=target_path)  # noqa: E701
            except Exception as exc:
                _LOGGER.warning("Cloud Gate event worker error (%s)", type(exc).__name__)
                ok = False
            if on_complete is not None:
                with suppress(Exception): on_complete(ok)  # noqa: E701
            with self._cond:
                self._sent, self._failed, self._in_flight = self._sent + int(ok), self._failed + int(not ok), self._in_flight - 1
                if not self._queue and self._in_flight == 0: self._cond.notify_all()  # noqa: E701
    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._queue or self._in_flight > 0:
                if (remaining := deadline - time.monotonic()) <= 0: return False  # noqa: E701
                self._cond.wait(timeout=remaining)
            return True
    def close(self, timeout: float = 5.0) -> bool:
        with self._cond: self._closed = True; self._cond.notify_all(); thread = self._thread  # noqa: E701, E702
        if thread is not None: thread.join(timeout=max(0.0, float(timeout)))  # noqa: E701
        return thread is None or not thread.is_alive()
    def stats(self) -> dict[str, int]:
        with self._cond: return {"enqueued": self._enqueued, "sent": self._sent, "failed": self._failed, "dropped": self._dropped, "queued": len(self._queue), "in_flight": self._in_flight}  # noqa: E701
