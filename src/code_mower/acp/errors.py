"""Typed runtime and protocol errors for the shared ACP v1 client.

All ACP runtime/transport errors remain strictly separate from Code Mower
review verdicts. A failed transport, capability check, auth prompt, permission
pause, timeout, or cancellation is never a review pass/fail verdict.
"""

from __future__ import annotations

from typing import Any


class AcpError(RuntimeError):
    """Base error for shared ACP client failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "acp_error",
        detail: dict[str, Any] | None = None,
        uncertain_mutation: bool = False,
        reconciliation_required: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail: dict[str, Any] = dict(detail or {})
        self.uncertain_mutation = bool(uncertain_mutation)
        self.reconciliation_required = bool(reconciliation_required)

    def to_runtime_record(self) -> dict[str, Any]:
        """Return a sanitized runtime error record with verdict explicitly None."""

        return {
            "error_type": type(self).__name__,
            "code": self.code,
            "message": str(self),
            "uncertain_mutation": self.uncertain_mutation,
            "reconciliation_required": self.reconciliation_required,
            "verdict": None,
            "detail": dict(self.detail),
        }


class AcpConfigError(AcpError):
    """Invalid ACP descriptor, binding, or resource-limit configuration."""

    def __init__(self, message: str, *, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message, code="acp_config_error", detail=detail)


class AcpTransportError(AcpError):
    """Subprocess, framing, EOF, queue-overflow, or JSON-RPC transport failure."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "acp_transport_error",
        detail: dict[str, Any] | None = None,
        uncertain_mutation: bool = False,
        reconciliation_required: bool = False,
    ) -> None:
        super().__init__(
            message,
            code=code,
            detail=detail,
            uncertain_mutation=uncertain_mutation,
            reconciliation_required=reconciliation_required,
        )


class AcpProtocolError(AcpTransportError):
    """Malformed JSON-RPC payload or invalid ACP v1 response structure."""

    def __init__(
        self,
        message: str,
        *,
        detail: dict[str, Any] | None = None,
        uncertain_mutation: bool = False,
        reconciliation_required: bool = False,
    ) -> None:
        super().__init__(
            message,
            code="acp_protocol_error",
            detail=detail,
            uncertain_mutation=uncertain_mutation,
            reconciliation_required=reconciliation_required,
        )


class AcpTimeoutError(AcpTransportError):
    """Bounded startup, handshake, prompt, cancellation, or close timeout."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        timeout_s: float,
        detail: dict[str, Any] | None = None,
        uncertain_mutation: bool = False,
        reconciliation_required: bool = False,
    ) -> None:
        merged = dict(detail or {})
        merged.update({"stage": stage, "timeout_s": timeout_s})
        super().__init__(
            message,
            code="acp_timeout_error",
            detail=merged,
            uncertain_mutation=uncertain_mutation,
            reconciliation_required=reconciliation_required,
        )
        self.stage = stage
        self.timeout_s = timeout_s


class AcpAuthRequiredError(AcpError):
    """Agent requires authentication before creating or running a session."""

    def __init__(
        self,
        message: str,
        *,
        auth_methods: tuple[dict[str, Any], ...] = (),
        rpc_code: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(detail or {})
        merged["auth_methods"] = [dict(method) for method in auth_methods]
        if rpc_code is not None:
            merged["rpc_code"] = rpc_code
        super().__init__(message, code="acp_auth_required", detail=merged)
        self.auth_methods = auth_methods
        self.rpc_code = rpc_code


class AcpUnsupportedVersionError(AcpError):
    """Agent negotiated an ACP protocol version unsupported by this client."""

    def __init__(
        self,
        message: str,
        *,
        negotiated_version: Any,
        supported_versions: tuple[int, ...],
    ) -> None:
        super().__init__(
            message,
            code="acp_unsupported_version",
            detail={
                "negotiated_version": negotiated_version,
                "supported_versions": list(supported_versions),
            },
        )
        self.negotiated_version = negotiated_version
        self.supported_versions = supported_versions


class AcpUnsupportedCapabilityError(AcpError):
    """Agent does not advertise one or more required ACP capabilities."""

    def __init__(
        self,
        message: str,
        *,
        missing_capabilities: tuple[str, ...],
        advertised_capabilities: dict[str, Any],
    ) -> None:
        super().__init__(
            message,
            code="acp_unsupported_capability",
            detail={
                "missing_capabilities": list(missing_capabilities),
                "advertised_capabilities": dict(advertised_capabilities),
            },
        )
        self.missing_capabilities = missing_capabilities
        self.advertised_capabilities = dict(advertised_capabilities)


class AcpPermissionPausedError(AcpError):
    """Permission policy paused execution because owner action is required."""

    def __init__(
        self,
        message: str,
        *,
        session_id: str,
        tool_call: dict[str, Any],
        options: tuple[dict[str, Any], ...] = (),
        reason: str = "",
        quiesced: bool = True,
        forced_kill: bool = False,
        uncertain_mutation: bool = False,
        reconciliation_required: bool = False,
    ) -> None:
        super().__init__(
            message,
            code="acp_permission_paused",
            detail={
                "session_id": session_id,
                "tool_call_id": str(tool_call.get("toolCallId") or ""),
                "tool_call_title": str(tool_call.get("title") or ""),
                "tool_call_kind": str(tool_call.get("kind") or ""),
                "option_ids": [
                    str(opt.get("optionId") or "")
                    for opt in options
                    if isinstance(opt, dict)
                ],
                "reason": reason,
                "quiesced": quiesced,
                "forced_kill": forced_kill,
            },
            uncertain_mutation=uncertain_mutation,
            reconciliation_required=reconciliation_required,
        )
        self.session_id = session_id
        self.tool_call = dict(tool_call)
        self.options = options
        self.reason = reason
        self.quiesced = quiesced
        self.forced_kill = forced_kill


class AcpCancelledError(AcpError):
    """In-flight ACP prompt was cancelled; uncertain mutations require reconciliation."""

    def __init__(
        self,
        message: str,
        *,
        session_id: str,
        quiesced: bool,
        forced_kill: bool,
        uncertain_mutation: bool,
        reconciliation_required: bool,
        stop_reason: str = "cancelled",
    ) -> None:
        super().__init__(
            message,
            code="acp_cancelled",
            detail={
                "session_id": session_id,
                "quiesced": quiesced,
                "forced_kill": forced_kill,
                "stop_reason": stop_reason,
            },
            uncertain_mutation=uncertain_mutation,
            reconciliation_required=reconciliation_required,
        )
        self.session_id = session_id
        self.quiesced = quiesced
        self.forced_kill = forced_kill
        self.stop_reason = stop_reason
