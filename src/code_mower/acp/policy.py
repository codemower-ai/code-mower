"""Explicit role-aware permission policies for ACP `session/request_permission`.

Never implements blanket auto-approval. The default policy fails closed and
pauses for an owner action whenever an agent requests permission.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .models import AcpPermissionDecision, AcpPermissionRequest

PermissionPolicy = Callable[
    [AcpPermissionRequest],
    AcpPermissionDecision | Awaitable[AcpPermissionDecision],
]

ALLOW_OPTION_KINDS = frozenset({"allow_once", "allow_always"})
REJECT_OPTION_KINDS = frozenset({"reject_once", "reject_always"})


def find_option_by_id(
    options: tuple[dict[str, Any], ...],
    option_id: str | None,
) -> dict[str, Any] | None:
    if not option_id:
        return None
    for option in options:
        if isinstance(option, dict) and option.get("optionId") == option_id:
            return option
    return None


def find_reject_option_id(options: tuple[dict[str, Any], ...]) -> str | None:
    """Return the safest reject optionId offered by the agent, if any."""

    for preferred_kind in ("reject_once", "reject_always"):
        for option in options:
            if (
                isinstance(option, dict)
                and option.get("kind") == preferred_kind
                and isinstance(option.get("optionId"), str)
                and option["optionId"]
            ):
                return option["optionId"]
    return None


def find_allow_once_option_id(options: tuple[dict[str, Any], ...]) -> str | None:
    """Return a single-use allow optionId (`allow_once`), never `allow_always`."""

    for option in options:
        if (
            isinstance(option, dict)
            and option.get("kind") == "allow_once"
            and isinstance(option.get("optionId"), str)
            and option["optionId"]
        ):
            return option["optionId"]
    return None


def default_permission_policy(request: AcpPermissionRequest) -> AcpPermissionDecision:
    """Fail-closed default policy: pause for owner action, never auto-approve."""

    title = str(request.tool_call.get("title") or request.tool_call.get("kind") or "tool call")
    return AcpPermissionDecision.pause_for_owner(
        reason=(
            f"ACP {request.role} permission request requires owner action "
            f"(never blanket auto-approved): {title}"
        )
    )


def reviewer_deny_all_policy(request: AcpPermissionRequest) -> AcpPermissionDecision:
    """Strict non-interactive reviewer policy: deny every permission request."""

    reject_id = find_reject_option_id(request.options)
    title = str(request.tool_call.get("title") or request.tool_call.get("kind") or "tool call")
    return AcpPermissionDecision.deny(
        option_id=reject_id,
        reason=f"reviewer policy denied permission request: {title}",
    )


def build_role_permission_policy(
    *,
    reviewer_pause_on_escalation: bool = True,
    allowed_tool_kinds_for_builder: frozenset[str] = frozenset(),
) -> PermissionPolicy:
    """Construct a deterministic role-aware permission policy callback.

    - For ``reviewer``: never approves. Denies mutating/write/execute requests
      when ``reviewer_pause_on_escalation`` is ``False``, or pauses for owner
      action when ``True``.
    - For ``builder``: only approves ``allow_once`` when the request's
      ``toolCall.kind`` is explicitly listed in ``allowed_tool_kinds_for_builder``;
      all other requests pause for owner action.
    """

    allowed_kinds = frozenset(kind.strip().lower() for kind in allowed_tool_kinds_for_builder if kind)

    def _policy(request: AcpPermissionRequest) -> AcpPermissionDecision:
        kind = str(request.tool_call.get("kind") or "").strip().lower()
        if request.role == "reviewer":
            if reviewer_pause_on_escalation:
                return default_permission_policy(request)
            return reviewer_deny_all_policy(request)
        if request.role == "builder" and kind and kind in allowed_kinds:
            allow_id = find_allow_once_option_id(request.options)
            if allow_id is not None:
                return AcpPermissionDecision.approve(
                    allow_id,
                    reason=f"builder allow_once policy matched kind={kind}",
                )
        return default_permission_policy(request)

    return _policy
