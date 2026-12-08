"""Typed descriptors, run bindings, capability negotiation, and result models."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Any, Mapping

from .. import __version__
from .errors import AcpConfigError

ACP_PROTOCOL_VERSION = 1
SUPPORTED_PROTOCOL_VERSIONS = frozenset({ACP_PROTOCOL_VERSION})
ACP_AUTH_REQUIRED_CODE = -32000

DEFAULT_MAX_FRAME_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_MAX_UPDATE_QUEUE = 1024
DEFAULT_MAX_STDERR_BYTES = 64 * 1024  # 64 KiB
DEFAULT_STARTUP_TIMEOUT_S = 15.0
DEFAULT_RUN_TIMEOUT_S = 300.0
DEFAULT_CANCEL_TIMEOUT_S = 5.0
DEFAULT_KILL_GRACE_S = 2.0
DEFAULT_MAX_CONCURRENT_CALLBACKS = 16
DEFAULT_MAX_PENDING_CALLBACKS = 32
DEFAULT_MAX_RETAINED_UPDATES = 1000
DEFAULT_MAX_RETAINED_PERMISSION_EVENTS = 1000

VALID_ROLES = frozenset({"builder", "reviewer"})
VALID_QUEUE_OVERFLOW_POLICIES = frozenset({"fail", "drop_oldest"})
VALID_PERMISSION_ACTIONS = frozenset({"approve", "deny", "pause_for_owner"})
SUPPORTED_STOP_REASONS = frozenset(
    {"end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"}
)

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Canonical dotted capability names mapped to ACP v1 agentCapabilities paths.
CAPABILITY_PATH_ALIASES: dict[str, tuple[str, ...]] = {
    "load_session": ("loadSession",),
    "loadSession": ("loadSession",),
    "prompt.image": ("promptCapabilities", "image"),
    "prompt.audio": ("promptCapabilities", "audio"),
    "prompt.embedded_context": ("promptCapabilities", "embeddedContext"),
    "prompt.embeddedContext": ("promptCapabilities", "embeddedContext"),
    "mcp.http": ("mcpCapabilities", "http"),
    "mcp.sse": ("mcpCapabilities", "sse"),
    "fs.read_text_file": ("fs", "readTextFile"),
    "fs.readTextFile": ("fs", "readTextFile"),
    "fs.write_text_file": ("fs", "writeTextFile"),
    "fs.writeTextFile": ("fs", "writeTextFile"),
    "terminal": ("terminal",),
    "session.close": ("sessionCapabilities", "close"),
    "session.list": ("sessionCapabilities", "list"),
    "session.fork": ("sessionCapabilities", "fork"),
    "session.resume": ("sessionCapabilities", "resume"),
}

# ACP v1 capabilities whose declared schema type is strictly boolean.
BOOLEAN_CAPABILITY_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("loadSession",),
        ("promptCapabilities", "image"),
        ("promptCapabilities", "audio"),
        ("promptCapabilities", "embeddedContext"),
        ("mcpCapabilities", "http"),
        ("mcpCapabilities", "sse"),
        ("fs", "readTextFile"),
        ("fs", "writeTextFile"),
        ("terminal",),
    }
)

# ACP v1 capabilities whose declared schema type is strictly a JSON object.
OBJECT_CAPABILITY_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("sessionCapabilities", "close"),
        ("sessionCapabilities", "list"),
        ("sessionCapabilities", "fork"),
        ("sessionCapabilities", "resume"),
    }
)


def default_client_capabilities() -> dict[str, Any]:
    """Return restrictive default client capabilities (no fs/terminal grant)."""

    return {
        "fs": {
            "readTextFile": False,
            "writeTextFile": False,
        },
        "terminal": False,
    }


def _snake_to_camel(segment: str) -> str:
    parts = segment.split("_")
    return parts[0] + "".join(part[:1].upper() + part[1:] for part in parts[1:])


def _validate_env_names(names: tuple[str, ...], field_name: str) -> None:
    for name in names:
        if not isinstance(name, str) or not _ENV_NAME_RE.fullmatch(name):
            raise AcpConfigError(
                f"{field_name} contains invalid environment variable name: {name!r}"
            )


def _parse_capability_path(capability: str) -> tuple[str, ...] | None:
    if not isinstance(capability, str):
        return None
    canonical = capability.strip()
    if not canonical:
        return None
    alias = CAPABILITY_PATH_ALIASES.get(canonical)
    if alias is not None:
        return alias
    segments = canonical.split(".")
    if any(not segment or segment != segment.strip() for segment in segments):
        return None
    return tuple(segments)


def _validate_capability_names(names: tuple[str, ...], field_name: str) -> None:
    for name in names:
        if _parse_capability_path(name) is None:
            raise AcpConfigError(
                f"{field_name} contains invalid capability name: {name!r}"
            )


def _validate_mcp_servers(
    servers: Any,
    field_name: str,
) -> tuple[dict[str, Any], ...]:
    if isinstance(servers, (str, bytes)) or not isinstance(servers, (tuple, list)):
        raise AcpConfigError(f"{field_name} must be a sequence of JSON objects")
    validated: list[dict[str, Any]] = []
    for entry in servers:
        if not isinstance(entry, Mapping):
            raise AcpConfigError(f"{field_name} entries must be JSON objects")
        validated.append(dict(entry))
    return tuple(validated)


def capability_is_supported(
    agent_capabilities: Mapping[str, Any] | None,
    capability: str,
) -> bool:
    """Evaluate whether an ACP v1 `agentCapabilities` payload supports `capability`."""

    if not isinstance(agent_capabilities, Mapping):
        return False
    path = _parse_capability_path(capability)
    if path is None:
        return False
    current: Any = agent_capabilities
    for segment in path:
        if not isinstance(current, Mapping):
            return False
        if segment in current:
            current = current[segment]
        else:
            camel = _snake_to_camel(segment)
            if camel in current:
                current = current[camel]
            else:
                return False
    normalized_path = tuple(_snake_to_camel(segment) for segment in path)
    if normalized_path in BOOLEAN_CAPABILITY_PATHS:
        return current is True
    if normalized_path in OBJECT_CAPABILITY_PATHS:
        if not isinstance(current, Mapping):
            return False
        if current.get("supported") is False or current.get("enabled") is False:
            return False
        return True
    if isinstance(current, bool):
        return current
    if isinstance(current, Mapping):
        if current.get("supported") is False or current.get("enabled") is False:
            return False
        return True
    return False


@dataclass(frozen=True)
class AcpClientLimits:
    """Strict resource, queue, frame, stderr, and timeout bounds."""

    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
    max_update_queue: int = DEFAULT_MAX_UPDATE_QUEUE
    max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES
    startup_timeout_s: float = DEFAULT_STARTUP_TIMEOUT_S
    run_timeout_s: float = DEFAULT_RUN_TIMEOUT_S
    cancel_timeout_s: float = DEFAULT_CANCEL_TIMEOUT_S
    kill_grace_s: float = DEFAULT_KILL_GRACE_S
    max_concurrent_callbacks: int = DEFAULT_MAX_CONCURRENT_CALLBACKS
    max_pending_callbacks: int = DEFAULT_MAX_PENDING_CALLBACKS
    max_retained_updates: int = DEFAULT_MAX_RETAINED_UPDATES
    max_retained_permission_events: int = DEFAULT_MAX_RETAINED_PERMISSION_EVENTS
    queue_overflow_policy: str = "fail"

    def __post_init__(self) -> None:
        for attr in (
            "max_frame_bytes",
            "max_update_queue",
            "max_stderr_bytes",
            "max_concurrent_callbacks",
            "max_pending_callbacks",
            "max_retained_updates",
            "max_retained_permission_events",
        ):
            value = getattr(self, attr)
            if type(value) is not int or value <= 0:
                raise AcpConfigError(f"{attr} must be a positive integer")
        for attr in (
            "startup_timeout_s",
            "run_timeout_s",
            "cancel_timeout_s",
            "kill_grace_s",
        ):
            value = getattr(self, attr)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise AcpConfigError(f"{attr} must be a finite positive number")
        if self.queue_overflow_policy not in VALID_QUEUE_OVERFLOW_POLICIES:
            raise AcpConfigError(
                "queue_overflow_policy must be one of "
                f"{sorted(VALID_QUEUE_OVERFLOW_POLICIES)}"
            )


@dataclass(frozen=True)
class AcpAgentDescriptor:
    """Typed descriptor for an ACP v1 stdio agent process.

    Declares launch argv (never a shell command), explicit env/auth references,
    required vs. optional capabilities, agent/model identity, and adapter metadata.
    """

    argv: tuple[str, ...]
    agent_id: str
    model_id: str = "unknown"
    adapter_name: str = "code-mower-acp"
    adapter_version: str = __version__
    env_refs: tuple[str, ...] = ()
    auth_refs: tuple[str, ...] = ()
    static_env: tuple[tuple[str, str], ...] = ()
    required_capabilities: tuple[str, ...] = ()
    optional_capabilities: tuple[str, ...] = ()
    protocol_versions: tuple[int, ...] = (ACP_PROTOCOL_VERSION,)
    preserve_ambient_home: bool = False
    mcp_servers: tuple[dict[str, Any], ...] = ()
    client_capabilities: dict[str, Any] = field(default_factory=default_client_capabilities)

    def __post_init__(self) -> None:
        if isinstance(self.argv, (str, bytes)) or not isinstance(self.argv, (tuple, list)):
            raise AcpConfigError("argv must be a non-empty sequence of strings (no shell string)")
        argv_tuple = tuple(self.argv)
        if not argv_tuple:
            raise AcpConfigError("argv must not be empty")
        if not isinstance(argv_tuple[0], str) or not argv_tuple[0].strip():
            raise AcpConfigError("argv[0] must be a non-empty executable path or name")
        for item in argv_tuple:
            if not isinstance(item, str) or "\x00" in item:
                raise AcpConfigError("argv entries must be strings without NUL bytes")
        object.__setattr__(self, "argv", argv_tuple)

        if not isinstance(self.agent_id, str) or not self.agent_id.strip():
            raise AcpConfigError("agent_id must be a non-empty string")
        model_text = str(self.model_id or "").strip() or "unknown"
        object.__setattr__(self, "model_id", model_text)

        env_refs = tuple(self.env_refs)
        auth_refs = tuple(self.auth_refs)
        _validate_env_names(env_refs, "env_refs")
        _validate_env_names(auth_refs, "auth_refs")
        object.__setattr__(self, "env_refs", env_refs)
        object.__setattr__(self, "auth_refs", auth_refs)

        static_pairs = tuple(self.static_env)
        for pair in static_pairs:
            if (
                not isinstance(pair, (tuple, list))
                or len(pair) != 2
                or not isinstance(pair[0], str)
                or not _ENV_NAME_RE.fullmatch(pair[0])
                or not isinstance(pair[1], str)
                or "\x00" in pair[1]
            ):
                raise AcpConfigError("static_env must contain valid (ENV_NAME, value) pairs")
        object.__setattr__(self, "static_env", tuple((k, v) for k, v in static_pairs))

        req_caps = tuple(self.required_capabilities)
        opt_caps = tuple(self.optional_capabilities)
        _validate_capability_names(req_caps, "required_capabilities")
        _validate_capability_names(opt_caps, "optional_capabilities")
        object.__setattr__(self, "required_capabilities", req_caps)
        object.__setattr__(self, "optional_capabilities", opt_caps)

        versions = tuple(self.protocol_versions)
        if not versions or any(type(v) is not int or v not in SUPPORTED_PROTOCOL_VERSIONS for v in versions):
            raise AcpConfigError(
                f"protocol_versions must be a non-empty subset of {sorted(SUPPORTED_PROTOCOL_VERSIONS)}"
            )
        object.__setattr__(self, "protocol_versions", versions)

        mcp_tuple = _validate_mcp_servers(self.mcp_servers, "mcp_servers")
        object.__setattr__(self, "mcp_servers", mcp_tuple)

        if not isinstance(self.client_capabilities, Mapping):
            raise AcpConfigError("client_capabilities must be a mapping")
        object.__setattr__(self, "client_capabilities", dict(self.client_capabilities))


@dataclass(frozen=True)
class AcpRunBinding:
    """Explicit per-run execution binding for an isolated checkout and role.

    Intentionally excludes any builder conversation/session ID so every review
    opens a fresh isolated session via `session/new`.
    """

    checkout_path: Path
    role: str
    job_id: str
    expected_head_sha: str
    isolated_home: Path | None = None
    allowed_mcp_servers: tuple[dict[str, Any], ...] = ()
    extra_env_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        checkout = Path(self.checkout_path).expanduser().resolve()
        if not checkout.is_dir():
            raise AcpConfigError(f"checkout_path must be an existing directory: {checkout}")
        object.__setattr__(self, "checkout_path", checkout)

        if self.role not in VALID_ROLES:
            raise AcpConfigError(f"role must be one of {sorted(VALID_ROLES)}, got {self.role!r}")

        if not isinstance(self.job_id, str) or not self.job_id.strip():
            raise AcpConfigError("job_id must be a non-empty string")
        object.__setattr__(self, "job_id", self.job_id.strip())

        if not isinstance(self.expected_head_sha, str) or not _SHA_RE.fullmatch(
            self.expected_head_sha
        ):
            raise AcpConfigError(
                "expected_head_sha must be a 40-character lowercase hexadecimal commit SHA"
            )

        if self.isolated_home is not None:
            iso = Path(self.isolated_home).expanduser().resolve()
            object.__setattr__(self, "isolated_home", iso)

        mcp_tuple = _validate_mcp_servers(self.allowed_mcp_servers, "allowed_mcp_servers")
        object.__setattr__(self, "allowed_mcp_servers", mcp_tuple)

        extra_refs = tuple(self.extra_env_refs)
        _validate_env_names(extra_refs, "extra_env_refs")
        object.__setattr__(self, "extra_env_refs", extra_refs)

    def summary(self) -> dict[str, str]:
        return {
            "checkout_path": str(self.checkout_path),
            "role": self.role,
            "job_id": self.job_id,
            "expected_head_sha": self.expected_head_sha,
        }


@dataclass(frozen=True)
class NegotiatedCapabilities:
    """Result of ACP v1 `initialize` version and capability negotiation.

    A passing probe or negotiated capability set NEVER grants review, merge,
    filesystem, MCP, or terminal authority.
    """

    protocol_version: int
    agent_name: str
    agent_version: str
    raw_capabilities: dict[str, Any]
    supported_required: tuple[str, ...]
    supported_optional: tuple[str, ...]
    absent_optional: tuple[str, ...]
    auth_methods: tuple[dict[str, Any], ...]
    supports_session_close: bool
    grants_review_authority: bool = False
    grants_merge_authority: bool = False
    grants_execution_authority: bool = False

    def __post_init__(self) -> None:
        if (
            self.grants_review_authority
            or self.grants_merge_authority
            or self.grants_execution_authority
        ):
            raise AcpConfigError(
                "ACP transport negotiation can never grant review, merge, or execution authority"
            )


@dataclass(frozen=True)
class AcpPermissionRequest:
    """Normalized `session/request_permission` callback payload from an agent."""

    session_id: str
    tool_call: dict[str, Any]
    options: tuple[dict[str, Any], ...]
    role: str
    job_id: str
    checkout_path: str


@dataclass(frozen=True)
class AcpPermissionDecision:
    """Explicit client decision for a `session/request_permission` request."""

    action: str
    option_id: str | None = None
    reason: str = ""
    requires_owner_action: bool = False

    def __post_init__(self) -> None:
        if self.action not in VALID_PERMISSION_ACTIONS:
            raise AcpConfigError(
                f"permission decision action must be one of {sorted(VALID_PERMISSION_ACTIONS)}"
            )
        if self.action == "approve" and (not isinstance(self.option_id, str) or not self.option_id):
            raise AcpConfigError("approve decision requires a non-empty option_id")
        if self.action == "pause_for_owner":
            object.__setattr__(self, "requires_owner_action", True)

    @classmethod
    def approve(cls, option_id: str, reason: str = "") -> "AcpPermissionDecision":
        return cls(action="approve", option_id=option_id, reason=reason)

    @classmethod
    def deny(
        cls,
        option_id: str | None = None,
        reason: str = "denied by policy",
    ) -> "AcpPermissionDecision":
        return cls(action="deny", option_id=option_id, reason=reason)

    @classmethod
    def pause_for_owner(
        cls,
        reason: str = "owner action required",
    ) -> "AcpPermissionDecision":
        return cls(
            action="pause_for_owner",
            option_id=None,
            reason=reason,
            requires_owner_action=True,
        )


@dataclass(frozen=True)
class AcpUpdateEvent:
    """Single `session/update` notification emitted by an ACP agent."""

    sequence: int
    session_id: str
    kind: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class AcpPromptResult:
    """Bounded result of a single ACP `session/prompt` turn.

    `verdict` is always ``None``: ACP transport output must pass through Code
    Mower's schema/provenance/authority validation before any review verdict.
    """

    session_id: str
    stop_reason: str
    output_text: str
    updates: tuple[AcpUpdateEvent, ...]
    dropped_updates: int
    permission_events: tuple[dict[str, Any], ...]
    negotiated: NegotiatedCapabilities
    binding_summary: dict[str, str]
    provenance: dict[str, Any]
    stderr_excerpt: str
    stderr_truncated: bool
    elapsed_s: float
    updates_truncated: bool = False
    dropped_retained_updates: int = 0
    permission_events_truncated: bool = False
    dropped_permission_events: int = 0
    verdict: None = None
