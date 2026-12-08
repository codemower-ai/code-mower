"""High-level shared ACP v1 stdio client with capability negotiation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
import functools
import inspect
import math
import threading
import time
from typing import Any

from .env import PreparedAcpEnvironment, prepare_acp_environment
from .errors import (
    AcpAuthRequiredError,
    AcpCancelledError,
    AcpConfigError,
    AcpError,
    AcpPermissionPausedError,
    AcpProtocolError,
    AcpTimeoutError,
    AcpTransportError,
    AcpUnsupportedCapabilityError,
    AcpUnsupportedVersionError,
)
from .models import (
    SUPPORTED_PROTOCOL_VERSIONS,
    SUPPORTED_STOP_REASONS,
    AcpAgentDescriptor,
    AcpClientLimits,
    AcpPermissionDecision,
    AcpPermissionRequest,
    AcpPromptResult,
    AcpRunBinding,
    AcpUpdateEvent,
    NegotiatedCapabilities,
    capability_is_supported,
)
from .policy import (
    ALLOW_OPTION_KINDS,
    REJECT_OPTION_KINDS,
    PermissionPolicy,
    default_permission_policy,
    find_option_by_id,
    find_reject_option_id,
)
from .sdk import acp_sdk_info
from .transport import JsonRpcResponseError, JsonRpcStdioTransport

UpdateCallback = Callable[[AcpUpdateEvent], Any | Awaitable[Any]]
ClientMethodHandler = Callable[[dict[str, Any]], Any | Awaitable[Any]]


def _sanitize_auth_methods(raw_methods: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw_methods, list):
        return ()
    sanitized: list[dict[str, Any]] = []
    for entry in raw_methods:
        if not isinstance(entry, Mapping):
            continue
        item: dict[str, Any] = {}
        for key in ("id", "name", "description", "type"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                item[key] = value.strip()[:160]
        if item:
            sanitized.append(item)
    return tuple(sanitized)


def _normalize_prompt_blocks(prompt: str | Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(prompt, str):
        if not prompt:
            raise AcpConfigError("prompt text must not be empty")
        return [{"type": "text", "text": prompt}]
    if isinstance(prompt, Sequence):
        blocks = [dict(block) for block in prompt if isinstance(block, Mapping)]
        if len(blocks) != len(prompt) or not blocks:
            raise AcpConfigError("prompt must be a non-empty string or list of content block objects")
        return blocks
    raise AcpConfigError("prompt must be a string or sequence of ACP content blocks")


def _extract_chunk_text(update_payload: Mapping[str, Any]) -> str:
    kind = str(update_payload.get("sessionUpdate") or "")
    if kind != "agent_message_chunk":
        return ""
    content = update_payload.get("content")
    if isinstance(content, Mapping) and content.get("type") == "text":
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(content, str):
        return content
    return ""


def _validate_prompt_response(response: Any) -> str:
    """Validate an ACP v1 `session/prompt` result object and return its stopReason."""

    if not isinstance(response, Mapping):
        raise AcpProtocolError("ACP session/prompt response must be a JSON object")
    stop_reason = response.get("stopReason")
    if (
        not isinstance(stop_reason, str)
        or stop_reason.strip() not in SUPPORTED_STOP_REASONS
    ):
        raise AcpProtocolError(
            f"ACP session/prompt response has unsupported stopReason={stop_reason!r}; "
            f"supported values: {sorted(SUPPORTED_STOP_REASONS)}"
        )
    return stop_reason.strip()


def _is_async_callable(fn: Callable[..., Any]) -> bool:
    target: Any = fn
    while isinstance(target, functools.partial):
        target = target.func
    if inspect.iscoroutinefunction(target):
        return True
    if not isinstance(target, type) and callable(target):
        return inspect.iscoroutinefunction(type(target).__call__)
    return False


@dataclass
class _PromptTurnState:
    """Isolated per-turn mutable state so stale callbacks cannot leak across turns."""

    session_id: str
    pause_trigger: asyncio.Event = field(default_factory=asyncio.Event)
    pause_error: AcpPermissionPausedError | None = None
    permission_events: list[dict[str, Any]] = field(default_factory=list)
    dropped_permission_events: int = 0
    observed_tool_activity: bool = False
    observed_approved_permission: bool = False
    queue_error: AcpError | None = None
    active: bool = True


class AcpClient:
    """Reusable ACP v1 stdio client for Code Mower builders and reviewers.

    Key guarantees:
    - Launches configured `argv` without a shell under an explicit allowlisted env.
    - Negotiates only supported ACP protocol versions and required capabilities.
    - Reports unsupported optional capabilities as absent; fails closed on missing
      required capabilities.
    - Always opens a fresh session via `session/new` (never loading a builder's
      conversation for a reviewer run).
    - Routes `session/request_permission` through an explicit policy callback
      (fail-closed owner-action pause by default; never blanket auto-approval).
    - Rejects unauthorized client callbacks (`fs/*`, `terminal/*`, etc.) unless
      explicitly registered by the execution layer.
    - Separates runtime/transport failures cleanly from review verdicts.
    """

    def __init__(
        self,
        descriptor: AcpAgentDescriptor,
        binding: AcpRunBinding,
        *,
        limits: AcpClientLimits | None = None,
        permission_policy: PermissionPolicy | None = None,
        client_handlers: Mapping[str, ClientMethodHandler] | None = None,
    ) -> None:
        self.descriptor = descriptor
        self.binding = binding
        self.limits = limits or AcpClientLimits()
        self._permission_policy: PermissionPolicy = permission_policy or default_permission_policy
        self._client_handlers: dict[str, ClientMethodHandler] = dict(client_handlers or {})

        self._prepared_env: PreparedAcpEnvironment | None = None
        self._transport: JsonRpcStdioTransport | None = None
        self._negotiated: NegotiatedCapabilities | None = None
        self._active_sessions: list[str] = []

        self._update_queue: asyncio.Queue[AcpUpdateEvent] = asyncio.Queue(
            maxsize=self.limits.max_update_queue
        )
        self._update_seq = 0
        self._dropped_updates = 0
        self._active_turn: _PromptTurnState | None = None
        self._start_lock = asyncio.Lock()
        self._prompt_in_flight = False
        self._active_sync_callbacks: set[asyncio.Future[None]] = set()
        self._tainted = False
        self._taint_reason = ""
        self._closed = False

    @property
    def negotiated(self) -> NegotiatedCapabilities | None:
        return self._negotiated

    @property
    def pid(self) -> int | None:
        return self._transport.pid if self._transport is not None else None

    async def __aenter__(self) -> "AcpClient":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def start(self) -> NegotiatedCapabilities:
        """Spawn the configured ACP process and complete `initialize` negotiation."""

        async with self._start_lock:
            if self._closed:
                raise AcpTransportError("ACP client is already closed")
            if self._tainted:
                raise AcpTransportError(
                    f"ACP client is non-reusable after incomplete teardown: {self._taint_reason}"
                )
            if self._negotiated is not None:
                return self._negotiated

            self._prepared_env = prepare_acp_environment(self.descriptor, self.binding)
            self._transport = JsonRpcStdioTransport(
                argv=self.descriptor.argv,
                cwd=self.binding.checkout_path,
                env=self._prepared_env.env,
                limits=self.limits,
                on_notification=self._handle_notification,
                on_request=self._handle_agent_request,
            )
            try:
                await self._transport.start()
                if self._closed:
                    raise AcpTransportError("ACP client was closed during startup")
                response = await self._transport.send_request(
                    "initialize",
                    {
                        "protocolVersion": max(self.descriptor.protocol_versions),
                        "clientCapabilities": dict(self.descriptor.client_capabilities),
                        "clientInfo": {
                            "name": self.descriptor.adapter_name,
                            "version": self.descriptor.adapter_version,
                        },
                    },
                    timeout_s=self.limits.startup_timeout_s,
                    stage="initialize",
                )
                if self._closed:
                    raise AcpTransportError("ACP client was closed during startup")
                negotiated = self._validate_initialize_response(response)
                self._negotiated = negotiated
                return negotiated
            except BaseException:
                self._closed = True
                await self._cleanup_resources()
                raise

    def _validate_initialize_response(self, response: Any) -> NegotiatedCapabilities:
        if not isinstance(response, Mapping):
            raise AcpProtocolError("ACP initialize response must be a JSON object")

        protocol_version = response.get("protocolVersion")
        allowed_versions = tuple(sorted(set(self.descriptor.protocol_versions) & SUPPORTED_PROTOCOL_VERSIONS))
        if type(protocol_version) is not int or protocol_version not in allowed_versions:
            raise AcpUnsupportedVersionError(
                f"ACP agent negotiated unsupported protocolVersion={protocol_version!r}; "
                f"supported versions: {list(allowed_versions)}",
                negotiated_version=protocol_version,
                supported_versions=allowed_versions,
            )

        raw_caps_obj = response.get("agentCapabilities")
        if raw_caps_obj is None:
            raw_caps: dict[str, Any] = {}
        elif isinstance(raw_caps_obj, Mapping):
            raw_caps = dict(raw_caps_obj)
        else:
            raise AcpProtocolError("ACP initialize agentCapabilities must be a JSON object")

        missing_required = tuple(
            cap
            for cap in self.descriptor.required_capabilities
            if not capability_is_supported(raw_caps, cap)
        )
        if missing_required:
            raise AcpUnsupportedCapabilityError(
                "ACP agent does not advertise required capabilities: "
                + ", ".join(missing_required),
                missing_capabilities=missing_required,
                advertised_capabilities=raw_caps,
            )

        supported_optional = tuple(
            cap
            for cap in self.descriptor.optional_capabilities
            if capability_is_supported(raw_caps, cap)
        )
        absent_optional = tuple(
            cap
            for cap in self.descriptor.optional_capabilities
            if cap not in supported_optional
        )

        agent_info = response.get("agentInfo")
        if not isinstance(agent_info, Mapping):
            agent_info = {}
        agent_name = str(agent_info.get("name") or self.descriptor.agent_id).strip()
        agent_version = str(agent_info.get("version") or "unknown").strip() or "unknown"
        auth_methods = _sanitize_auth_methods(response.get("authMethods"))
        supports_close = capability_is_supported(raw_caps, "session.close")

        return NegotiatedCapabilities(
            protocol_version=protocol_version,
            agent_name=agent_name,
            agent_version=agent_version,
            raw_capabilities=raw_caps,
            supported_required=self.descriptor.required_capabilities,
            supported_optional=supported_optional,
            absent_optional=absent_optional,
            auth_methods=auth_methods,
            supports_session_close=supports_close,
        )

    async def new_session(self) -> str:
        """Open a fresh isolated session via `session/new` (never `session/load`)."""

        if self._transport is None or self._negotiated is None:
            raise AcpTransportError("ACP client must be started before creating a session")
        if self._tainted:
            raise AcpTransportError(
                f"ACP client is non-reusable after incomplete teardown: {self._taint_reason}"
            )

        # Reviewer sessions never inherit descriptor-default or ambient MCP servers.
        if self.binding.role == "reviewer":
            effective_mcp = [dict(server) for server in self.binding.allowed_mcp_servers]
        else:
            effective_mcp = [
                dict(server)
                for server in (*self.descriptor.mcp_servers, *self.binding.allowed_mcp_servers)
            ]

        try:
            response = await self._transport.send_request(
                "session/new",
                {
                    "cwd": str(self.binding.checkout_path),
                    "mcpServers": effective_mcp,
                },
                timeout_s=self.limits.startup_timeout_s,
                stage="session_new",
            )
        except AcpAuthRequiredError as exc:
            raise AcpAuthRequiredError(
                str(exc),
                auth_methods=self._negotiated.auth_methods,
                rpc_code=exc.rpc_code,
            ) from exc

        if not isinstance(response, Mapping):
            raise AcpProtocolError("ACP session/new response must be a JSON object")
        session_id = response.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            raise AcpProtocolError("ACP session/new response missing non-empty sessionId")
        self._active_sessions.append(session_id)
        return session_id

    async def cancel(self, session_id: str) -> None:
        """Send an ACP `session/cancel` notification for `session_id`."""

        if self._transport is None or not self._transport.is_running:
            return
        await self._transport.send_notification(
            "session/cancel",
            {"sessionId": session_id},
            timeout_s=self.limits.cancel_timeout_s,
            stage="cancel",
        )

    async def close_session(self, session_id: str) -> None:
        """Close `session_id` via `session/close` when advertised by the agent."""

        if session_id in self._active_sessions:
            self._active_sessions.remove(session_id)
        if (
            self._transport is None
            or self._negotiated is None
            or not self._negotiated.supports_session_close
            or not self._transport.is_running
        ):
            return
        try:
            await self._transport.send_request(
                "session/close",
                {"sessionId": session_id},
                timeout_s=min(2.0, self.limits.cancel_timeout_s),
                stage="close",
            )
        except AcpError:
            # Close is best-effort during teardown; process-group cleanup still runs.
            return

    async def prompt(
        self,
        session_id: str,
        prompt: str | Sequence[Mapping[str, Any]],
        *,
        on_update: UpdateCallback | None = None,
        timeout_s: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AcpPromptResult:
        """Execute one bounded `session/prompt` turn with streaming & policy enforcement."""

        if self._transport is None or self._negotiated is None:
            raise AcpTransportError("ACP client must be started before prompting")
        if self._tainted:
            raise AcpTransportError(
                f"ACP client is non-reusable after incomplete teardown: {self._taint_reason}"
            )
        if session_id not in self._active_sessions:
            raise AcpProtocolError(
                f"Unknown or closed ACP session_id {session_id!r}; "
                "open a fresh session with new_session() before prompting"
            )
        if self._prompt_in_flight:
            raise AcpProtocolError(
                "AcpClient allows only one active prompt() at a time; "
                "wait for the in-flight prompt to settle or open a separate AcpClient"
            )

        blocks = _normalize_prompt_blocks(prompt)
        if timeout_s is None:
            effective_timeout = self.limits.run_timeout_s
        else:
            if (
                isinstance(timeout_s, bool)
                or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s)
                or timeout_s <= 0
            ):
                raise AcpConfigError("timeout_s must be a finite positive number")
            effective_timeout = float(timeout_s)

        if cancel_event is not None and cancel_event.is_set():
            raise AcpCancelledError(
                "ACP prompt cancelled before dispatch",
                session_id=session_id,
                quiesced=True,
                forced_kill=False,
                uncertain_mutation=False,
                reconciliation_required=False,
            )

        self._prompt_in_flight = True
        turn = _PromptTurnState(session_id=session_id)
        self._active_turn = turn
        consumer_stop = asyncio.Event()
        consumer_task: asyncio.Task[None] | None = None
        rpc_task: asyncio.Task[Any] | None = None
        pause_task: asyncio.Task[bool] | None = None
        cancel_task: asyncio.Task[bool] | None = None
        prompt_succeeded = False
        propagating_error: AcpError | None = None

        try:
            self._clear_update_queue()
            dropped_before = self._dropped_updates

            collected: list[AcpUpdateEvent] = []
            dropped_retained_updates = 0
            consumer_error: list[BaseException] = []

            async def _consume_updates() -> None:
                nonlocal dropped_retained_updates
                try:
                    while True:
                        if not self._update_queue.empty():
                            event = self._update_queue.get_nowait()
                        elif consumer_stop.is_set():
                            break
                        else:
                            get_task = asyncio.create_task(self._update_queue.get())
                            stop_task = asyncio.create_task(consumer_stop.wait())
                            try:
                                done_wait, _pending_wait = await asyncio.wait(
                                    {get_task, stop_task},
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                            finally:
                                for waiter in (get_task, stop_task):
                                    if not waiter.done():
                                        waiter.cancel()
                                await asyncio.gather(
                                    get_task,
                                    stop_task,
                                    return_exceptions=True,
                                )
                            if (
                                get_task in done_wait
                                and not get_task.cancelled()
                                and get_task.exception() is None
                            ):
                                event = get_task.result()
                            elif not get_task.cancelled() and get_task.exception() is None:
                                event = get_task.result()
                            else:
                                continue
                        try:
                            if event.session_id == session_id:
                                if len(collected) < self.limits.max_retained_updates:
                                    collected.append(event)
                                else:
                                    dropped_retained_updates += 1
                                if on_update is not None:
                                    await self._invoke_callback(on_update, event)
                        finally:
                            self._update_queue.task_done()
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # pragma: no cover - defensive
                    consumer_error.append(exc)

            started_at = time.monotonic()
            deadline = started_at + effective_timeout
            consumer_task = asyncio.create_task(_consume_updates(), name="acp-update-consumer")
            rpc_task = asyncio.create_task(
                self._transport.send_request(
                    "session/prompt",
                    {"sessionId": session_id, "prompt": blocks},
                    # Allow prompt()'s asyncio.wait to own the primary run deadline so
                    # _cancel_and_quiesce can observe a cooperative cancelled response.
                    timeout_s=effective_timeout + self.limits.cancel_timeout_s + 5.0,
                    stage="prompt",
                ),
                name="acp-prompt-rpc",
            )
            pause_task = asyncio.create_task(turn.pause_trigger.wait(), name="acp-pause-wait")
            cancel_task = (
                asyncio.create_task(cancel_event.wait(), name="acp-cancel-wait")
                if cancel_event is not None
                else None
            )

            wait_set: set[asyncio.Task[Any]] = {rpc_task, pause_task, consumer_task}
            if cancel_task is not None:
                wait_set.add(cancel_task)

            done, _pending = await asyncio.wait(
                wait_set,
                timeout=effective_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if pause_task in done and turn.pause_error is not None:
                quiesced, forced_kill = await self._cancel_and_quiesce(session_id, rpc_task)
                uncertain = self._compute_uncertain_mutation(turn, quiesced=quiesced)
                paused = turn.pause_error
                raise AcpPermissionPausedError(
                    str(paused),
                    session_id=paused.session_id,
                    tool_call=paused.tool_call,
                    options=paused.options,
                    reason=paused.reason,
                    quiesced=quiesced,
                    forced_kill=forced_kill,
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )

            if cancel_task is not None and cancel_task in done:
                quiesced, forced_kill = await self._cancel_and_quiesce(session_id, rpc_task)
                uncertain = self._compute_uncertain_mutation(turn, quiesced=quiesced)
                raise AcpCancelledError(
                    "ACP prompt cancelled"
                    + (
                        " and quiesced cleanly"
                        if quiesced
                        else "; isolated agent process terminated after cancel timeout"
                    ),
                    session_id=session_id,
                    quiesced=quiesced,
                    forced_kill=forced_kill,
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )

            if consumer_task in done and rpc_task not in done:
                quiesced, forced_kill = await self._cancel_and_quiesce(session_id, rpc_task)
                uncertain = self._compute_uncertain_mutation(turn, quiesced=quiesced)
                if consumer_task.cancelled():
                    raise AcpTransportError(
                        "ACP update consumer task was cancelled before finishing update processing",
                        code="acp_update_consumer_cancelled",
                        detail={"quiesced": quiesced, "forced_kill": forced_kill},
                        uncertain_mutation=uncertain,
                        reconciliation_required=uncertain,
                    )
                if consumer_error:
                    raise AcpTransportError(
                        f"ACP update consumer callback failed: {consumer_error[0]}",
                        code="acp_update_consumer_failed",
                        detail={"quiesced": quiesced, "forced_kill": forced_kill},
                        uncertain_mutation=uncertain,
                        reconciliation_required=uncertain,
                    ) from consumer_error[0]
                raise AcpTransportError(
                    "ACP update consumer exited unexpectedly while prompt was active",
                    code="acp_update_consumer_failed",
                    detail={"quiesced": quiesced, "forced_kill": forced_kill},
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )

            if rpc_task not in done:
                quiesced, forced_kill = await self._cancel_and_quiesce(session_id, rpc_task)
                uncertain = self._compute_uncertain_mutation(turn, quiesced=quiesced)
                raise AcpTimeoutError(
                    f"ACP session/prompt timed out after {effective_timeout}s",
                    stage="prompt",
                    timeout_s=effective_timeout,
                    detail={"quiesced": quiesced, "forced_kill": forced_kill},
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )

            try:
                response = rpc_task.result()
            except AcpAuthRequiredError as exc:
                auth_err = AcpAuthRequiredError(
                    str(exc),
                    auth_methods=self._negotiated.auth_methods,
                    rpc_code=exc.rpc_code,
                )
                self._mark_reconciliation_if_uncertain(turn, auth_err)
                raise auth_err from exc
            except AcpTimeoutError as exc:
                quiesced, forced_kill = await self._cancel_and_quiesce(session_id, None)
                uncertain = self._compute_uncertain_mutation(turn, quiesced=quiesced)
                raise AcpTimeoutError(
                    str(exc),
                    stage="prompt",
                    timeout_s=effective_timeout,
                    detail={"quiesced": quiesced, "forced_kill": forced_kill},
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                ) from exc
            except AcpError as exc:
                self._mark_reconciliation_if_uncertain(turn, exc)
                raise

            if turn.pause_error is not None:
                paused = turn.pause_error
                uncertain = self._compute_uncertain_mutation(turn, quiesced=True)
                raise AcpPermissionPausedError(
                    str(paused),
                    session_id=paused.session_id,
                    tool_call=paused.tool_call,
                    options=paused.options,
                    reason=paused.reason,
                    quiesced=True,
                    forced_kill=False,
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )

            consumer_stop.set()
            remaining_drain = max(0.0, deadline - time.monotonic())
            drain_wait: set[asyncio.Task[Any]] = {consumer_task, pause_task}
            if cancel_task is not None:
                drain_wait.add(cancel_task)
            drain_done, _drain_pending = await asyncio.wait(
                drain_wait,
                timeout=remaining_drain,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if pause_task in drain_done and turn.pause_error is not None:
                consumer_task.cancel()
                paused = turn.pause_error
                uncertain = self._compute_uncertain_mutation(turn, quiesced=True)
                raise AcpPermissionPausedError(
                    str(paused),
                    session_id=paused.session_id,
                    tool_call=paused.tool_call,
                    options=paused.options,
                    reason=paused.reason,
                    quiesced=True,
                    forced_kill=False,
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )
            if cancel_task is not None and cancel_task in drain_done:
                consumer_task.cancel()
                uncertain = self._compute_uncertain_mutation(turn, quiesced=True)
                raise AcpCancelledError(
                    "ACP prompt cancelled while draining streamed updates",
                    session_id=session_id,
                    quiesced=True,
                    forced_kill=False,
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )
            if consumer_task not in drain_done:
                consumer_task.cancel()
                uncertain = self._compute_uncertain_mutation(turn, quiesced=True)
                raise AcpTimeoutError(
                    f"ACP update consumer exceeded run deadline ({effective_timeout}s)",
                    stage="prompt",
                    timeout_s=effective_timeout,
                    detail={
                        "quiesced": True,
                        "forced_kill": False,
                        "phase": "update_consumer",
                    },
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )

            if turn.pause_error is not None:
                paused = turn.pause_error
                uncertain = self._compute_uncertain_mutation(turn, quiesced=True)
                raise AcpPermissionPausedError(
                    str(paused),
                    session_id=paused.session_id,
                    tool_call=paused.tool_call,
                    options=paused.options,
                    reason=paused.reason,
                    quiesced=True,
                    forced_kill=False,
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )
            if consumer_task.cancelled():
                err = AcpTransportError(
                    "ACP update consumer task was cancelled before finishing update processing",
                    code="acp_update_consumer_cancelled",
                )
                self._mark_reconciliation_if_uncertain(turn, err)
                raise err
            if self._transport.fatal_error is not None:
                fatal = self._transport.fatal_error
                self._mark_reconciliation_if_uncertain(turn, fatal)
                raise fatal
            if turn.queue_error is not None:
                self._mark_reconciliation_if_uncertain(turn, turn.queue_error)
                raise turn.queue_error
            if consumer_error:
                err = AcpTransportError(
                    f"ACP update consumer callback failed: {consumer_error[0]}"
                )
                self._mark_reconciliation_if_uncertain(turn, err)
                raise err from consumer_error[0]

            try:
                stop_reason = _validate_prompt_response(response)
            except AcpProtocolError as exc:
                self._mark_reconciliation_if_uncertain(turn, exc)
                raise
            if stop_reason == "cancelled" and (
                self.binding.role == "builder"
                or turn.observed_approved_permission
                or turn.observed_tool_activity
            ):
                raise AcpCancelledError(
                    "ACP agent reported cancelled turn after mutation-capable prompt; "
                    "reconciliation is required",
                    session_id=session_id,
                    quiesced=True,
                    forced_kill=False,
                    uncertain_mutation=True,
                    reconciliation_required=True,
                    stop_reason="cancelled",
                )

            text_parts = [_extract_chunk_text(ev.payload) for ev in collected]
            output_text = "".join(text_parts)
            if not output_text and isinstance(response.get("text"), str):
                output_text = response["text"]

            sdk_meta = acp_sdk_info()
            elapsed_s = round(time.monotonic() - started_at, 6)
            result = AcpPromptResult(
                session_id=session_id,
                stop_reason=stop_reason,
                output_text=output_text,
                updates=tuple(collected),
                dropped_updates=self._dropped_updates - dropped_before,
                permission_events=tuple(turn.permission_events),
                negotiated=self._negotiated,
                binding_summary=self.binding.summary(),
                provenance={
                    "transport": "acp_stdio",
                    "protocol_version": self._negotiated.protocol_version,
                    "agent_id": self.descriptor.agent_id,
                    "agent_name": self._negotiated.agent_name,
                    "agent_version": self._negotiated.agent_version,
                    "model_id": self.descriptor.model_id,
                    "adapter_name": self.descriptor.adapter_name,
                    "adapter_version": self.descriptor.adapter_version,
                    "sdk_installed": sdk_meta["installed"],
                    "sdk_version": sdk_meta["version"],
                },
                stderr_excerpt=self._transport.stderr_excerpt,
                stderr_truncated=self._transport.stderr_truncated,
                elapsed_s=elapsed_s,
                updates_truncated=dropped_retained_updates > 0,
                dropped_retained_updates=dropped_retained_updates,
                permission_events_truncated=turn.dropped_permission_events > 0,
                dropped_permission_events=turn.dropped_permission_events,
                verdict=None,
            )
            prompt_succeeded = True
            return result
        except asyncio.CancelledError:
            try:
                quiesced, forced_kill = await self._cancel_and_quiesce(session_id, rpc_task)
            except asyncio.CancelledError:
                quiesced, forced_kill = False, True
                self._tainted = True
                self._taint_reason = "prompt cancellation quiescence interrupted by caller"
                if self._transport is not None:
                    self._transport.kill_process_group_nowait()
            uncertain = self._compute_uncertain_mutation(turn, quiesced=quiesced)
            propagating_error = AcpCancelledError(
                "ACP prompt task cancelled externally",
                session_id=session_id,
                quiesced=quiesced,
                forced_kill=forced_kill,
                uncertain_mutation=uncertain,
                reconciliation_required=uncertain,
            )
            raise propagating_error from None
        except AcpError as exc:
            propagating_error = exc
            raise
        finally:
            turn.active = False
            consumer_stop.set()
            cleanup_deadline = time.monotonic() + self.limits.cancel_timeout_s
            cleanup_timed_out = False
            teardown_cancelled = False
            for task in (pause_task, cancel_task, rpc_task, consumer_task):
                if task is not None and not task.done():
                    task.cancel()
            active_tasks = [
                t for t in (pause_task, cancel_task, rpc_task, consumer_task) if t is not None
            ]
            try:
                try:
                    if active_tasks:
                        done_tasks, pending_tasks = await asyncio.wait(
                            active_tasks,
                            timeout=max(0.0, cleanup_deadline - time.monotonic()),
                        )
                        for done_task in done_tasks:
                            if not done_task.cancelled():
                                done_task.exception()
                        if pending_tasks:
                            cleanup_timed_out = True
                    if self._transport is not None:
                        callbacks_settled = await self._transport.cancel_inflight_callbacks(
                            timeout_s=max(0.0, cleanup_deadline - time.monotonic())
                        )
                        if not callbacks_settled:
                            cleanup_timed_out = True
                    sync_callbacks_settled = await self._wait_for_sync_callbacks(
                        timeout_s=max(0.0, cleanup_deadline - time.monotonic())
                    )
                    if not sync_callbacks_settled:
                        cleanup_timed_out = True
                except asyncio.CancelledError:
                    teardown_cancelled = True
                    cleanup_timed_out = True
                    self._tainted = True
                    self._taint_reason = "prompt teardown cancelled by caller"
                    if self._transport is not None:
                        self._transport.kill_process_group_nowait()
                    try:
                        await asyncio.shield(self.close())
                    except BaseException:
                        pass

                if cleanup_timed_out and not teardown_cancelled:
                    self._tainted = True
                    self._taint_reason = (
                        f"prompt teardown timed out after {self.limits.cancel_timeout_s}s"
                    )
                    try:
                        if self._transport is not None:
                            await self._transport.force_kill_process_group()
                        await self.close()
                    except asyncio.CancelledError:
                        teardown_cancelled = True
                        if self._transport is not None:
                            self._transport.kill_process_group_nowait()
            finally:
                self._clear_update_queue()
                if self._active_turn is turn:
                    self._active_turn = None
                self._prompt_in_flight = False

            if cleanup_timed_out and propagating_error is not None:
                propagating_error.uncertain_mutation = True
                propagating_error.reconciliation_required = True
                propagating_error.detail["teardown_timed_out"] = True
                propagating_error.detail["tainted"] = True
                if teardown_cancelled:
                    propagating_error.detail["teardown_cancelled"] = True
                if hasattr(propagating_error, "quiesced"):
                    propagating_error.quiesced = False
                if hasattr(propagating_error, "forced_kill"):
                    propagating_error.forced_kill = True
                if hasattr(propagating_error, "quiesced") or "quiesced" in propagating_error.detail:
                    propagating_error.detail["quiesced"] = False
                if (
                    hasattr(propagating_error, "forced_kill")
                    or "forced_kill" in propagating_error.detail
                ):
                    propagating_error.detail["forced_kill"] = True

            if teardown_cancelled and propagating_error is None:
                uncertain = self._compute_uncertain_mutation(turn, quiesced=False)
                raise AcpCancelledError(
                    "ACP prompt task cancelled during teardown",
                    session_id=session_id,
                    quiesced=False,
                    forced_kill=True,
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                ) from None
            if cleanup_timed_out and prompt_succeeded and not teardown_cancelled:
                uncertain = self._compute_uncertain_mutation(turn, quiesced=False)
                raise AcpTimeoutError(
                    f"ACP prompt teardown timed out after {self.limits.cancel_timeout_s}s",
                    stage="cancel",
                    timeout_s=self.limits.cancel_timeout_s,
                    detail={
                        "phase": "teardown",
                        "tainted": True,
                        "quiesced": False,
                        "forced_kill": True,
                    },
                    uncertain_mutation=uncertain,
                    reconciliation_required=uncertain,
                )

    async def _run_sync_callback(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run a synchronous callback in a tracked daemon thread off the event loop."""

        loop = asyncio.get_running_loop()
        result_future: asyncio.Future[Any] = loop.create_future()
        completion_future: asyncio.Future[None] = loop.create_future()
        self._active_sync_callbacks.add(completion_future)

        def _finish(ok: bool, payload: Any) -> None:
            self._active_sync_callbacks.discard(completion_future)
            if not completion_future.done():
                completion_future.set_result(None)
            if ok:
                if not result_future.done():
                    result_future.set_result(payload)
                elif inspect.iscoroutine(payload):
                    payload.close()
            else:
                if not result_future.done():
                    result_future.set_exception(payload)

        def _worker() -> None:
            ok = False
            payload: Any = None
            try:
                payload = fn(*args)
                ok = True
            except BaseException as exc:
                payload = exc
            try:
                loop.call_soon_threadsafe(_finish, ok, payload)
            except RuntimeError:
                if ok and inspect.iscoroutine(payload):
                    payload.close()

        thread = threading.Thread(
            target=_worker,
            name="acp-sync-callback",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            self._active_sync_callbacks.discard(completion_future)
            if not completion_future.done():
                completion_future.set_result(None)
            raise
        return await result_future

    async def _invoke_callback(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run async callbacks on the event loop and isolate sync callbacks off-loop."""

        if _is_async_callable(fn):
            result = await fn(*args)
        else:
            result = await self._run_sync_callback(fn, *args)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _wait_for_sync_callbacks(self, timeout_s: float) -> bool:
        """Wait up to timeout_s for tracked synchronous callback threads to finish."""

        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            pending_futures = [f for f in self._active_sync_callbacks if not f.done()]
            if not pending_futures:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return False
            _done, still_pending = await asyncio.wait(
                pending_futures,
                timeout=remaining,
            )
            if still_pending:
                return False

    def _clear_update_queue(self) -> None:
        """Drain abandoned queued updates so they cannot leak into later prompts."""

        while True:
            try:
                self._update_queue.get_nowait()
                self._update_queue.task_done()
            except asyncio.QueueEmpty:
                break

    def _mark_reconciliation_if_uncertain(
        self,
        turn: _PromptTurnState,
        exc: AcpError,
    ) -> None:
        """Mark failed in-flight mutation-capable prompts for reconciliation."""

        if (
            self.binding.role == "builder"
            or turn.observed_approved_permission
            or turn.observed_tool_activity
        ):
            exc.uncertain_mutation = True
            exc.reconciliation_required = True

    def _compute_uncertain_mutation(
        self,
        turn: _PromptTurnState,
        *,
        quiesced: bool,
    ) -> bool:
        return bool(
            self.binding.role == "builder"
            or not quiesced
            or turn.observed_approved_permission
            or turn.observed_tool_activity
        )

    async def _cancel_and_quiesce(
        self,
        session_id: str,
        rpc_task: asyncio.Task[Any] | None,
    ) -> tuple[bool, bool]:
        """Send `session/cancel` and wait for quiescence or force-kill the process group."""

        if self._transport is not None:
            await self._transport.wait_inflight_callbacks(
                timeout_s=min(0.5, self.limits.cancel_timeout_s)
            )
        cancel_sent = True
        try:
            await self.cancel(session_id)
        except AcpError:
            cancel_sent = False

        quiesced = False
        if rpc_task is not None and cancel_sent:
            response: Any = None
            has_response = False
            if rpc_task.done():
                if not rpc_task.cancelled() and rpc_task.exception() is None:
                    response = rpc_task.result()
                    has_response = True
            else:
                try:
                    response = await asyncio.wait_for(
                        asyncio.shield(rpc_task),
                        timeout=self.limits.cancel_timeout_s,
                    )
                    has_response = True
                except (TimeoutError, AcpError, asyncio.CancelledError):
                    has_response = False
                except Exception:
                    has_response = False
            if has_response:
                try:
                    _validate_prompt_response(response)
                    quiesced = True
                except AcpProtocolError:
                    quiesced = False
        forced_kill = False
        if not quiesced and self._transport is not None:
            forced_kill = True
            await self._transport.force_kill_process_group()
        return quiesced, forced_kill

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        turn = self._active_turn
        session_id = str(params.get("sessionId") or "")
        if turn is None or not turn.active or session_id != turn.session_id:
            return
        raw_update = params.get("update")
        update_payload = dict(raw_update) if isinstance(raw_update, Mapping) else {}
        kind = str(update_payload.get("sessionUpdate") or "unknown")
        if kind in {"tool_call", "tool_call_update"}:
            turn.observed_tool_activity = True
        self._update_seq += 1
        event = AcpUpdateEvent(
            sequence=self._update_seq,
            session_id=session_id,
            kind=kind,
            payload=update_payload,
        )
        try:
            self._update_queue.put_nowait(event)
        except asyncio.QueueFull:
            if self.limits.queue_overflow_policy == "drop_oldest":
                try:
                    self._update_queue.get_nowait()
                    self._update_queue.task_done()
                except asyncio.QueueEmpty:
                    pass
                self._dropped_updates += 1
                try:
                    self._update_queue.put_nowait(event)
                except asyncio.QueueFull:
                    self._dropped_updates += 1
            else:
                err = AcpTransportError(
                    f"ACP update queue exceeded max_update_queue ({self.limits.max_update_queue})",
                    code="acp_update_queue_overflow",
                    detail={"max_update_queue": self.limits.max_update_queue},
                )
                if turn is not None and turn.active:
                    turn.queue_error = err
                raise err from None

    async def _handle_agent_request(
        self,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        if method == "session/request_permission":
            return await self._handle_permission_request(params)
        handler = self._client_handlers.get(method)
        if handler is None:
            raise JsonRpcResponseError(
                rpc_code=-32601,
                rpc_message=(
                    f"Client method {method!r} is not authorized by Code Mower execution layer"
                ),
            )
        result = await self._invoke_callback(handler, params)
        if not isinstance(result, Mapping):
            raise JsonRpcResponseError(
                rpc_code=-32603,
                rpc_message=f"Client handler for {method!r} returned non-object response",
            )
        return dict(result)

    async def _handle_permission_request(self, params: dict[str, Any]) -> dict[str, Any]:
        turn = self._active_turn
        session_id = str(params.get("sessionId") or "")
        if turn is None or not turn.active or session_id != turn.session_id:
            return {"outcome": {"outcome": "cancelled"}}
        raw_tool_call = params.get("toolCall")
        tool_call = dict(raw_tool_call) if isinstance(raw_tool_call, Mapping) else {}
        raw_options = params.get("options")
        options = tuple(
            dict(opt) for opt in (raw_options if isinstance(raw_options, list) else [])
            if isinstance(opt, Mapping)
        )
        request = AcpPermissionRequest(
            session_id=session_id,
            tool_call=tool_call,
            options=options,
            role=self.binding.role,
            job_id=self.binding.job_id,
            checkout_path=str(self.binding.checkout_path),
        )
        try:
            decision = await self._invoke_callback(self._permission_policy, request)
            if not isinstance(decision, AcpPermissionDecision):
                decision = AcpPermissionDecision.pause_for_owner(
                    "permission policy returned invalid decision object"
                )
        except Exception as exc:
            decision = AcpPermissionDecision.pause_for_owner(
                f"permission policy callback raised error: {exc}"
            )

        if not turn.active or self._active_turn is not turn:
            return {"outcome": {"outcome": "cancelled"}}

        event_record = {
            "session_id": session_id,
            "tool_call_id": str(tool_call.get("toolCallId") or ""),
            "tool_call_title": str(tool_call.get("title") or ""),
            "tool_call_kind": str(tool_call.get("kind") or ""),
            "action": decision.action,
            "option_id": decision.option_id,
            "reason": decision.reason,
            "requires_owner_action": decision.requires_owner_action,
        }
        if len(turn.permission_events) < self.limits.max_retained_permission_events:
            turn.permission_events.append(event_record)
        else:
            turn.dropped_permission_events += 1

        if decision.action == "approve":
            matched = find_option_by_id(options, decision.option_id)
            if matched is None or matched.get("kind") not in ALLOW_OPTION_KINDS:
                # Fail closed: never authorize an optionId that is unknown or not an allow option.
                turn.pause_error = AcpPermissionPausedError(
                    f"Permission policy approved non-allow or unknown optionId {decision.option_id!r}; failing closed",
                    session_id=session_id,
                    tool_call=tool_call,
                    options=options,
                    reason="invalid_option_id",
                )
                turn.pause_trigger.set()
                return {"outcome": {"outcome": "cancelled"}}
            turn.observed_approved_permission = True
            return {
                "outcome": {
                    "outcome": "selected",
                    "optionId": str(matched["optionId"]),
                }
            }

        if decision.action == "deny":
            chosen_id = decision.option_id
            if chosen_id is not None:
                matched = find_option_by_id(options, chosen_id)
                if matched is None or matched.get("kind") not in REJECT_OPTION_KINDS:
                    chosen_id = None
            if chosen_id is None:
                chosen_id = find_reject_option_id(options)
            if chosen_id is not None:
                return {
                    "outcome": {
                        "outcome": "selected",
                        "optionId": chosen_id,
                    }
                }
            return {"outcome": {"outcome": "cancelled"}}

        # pause_for_owner: respond cancelled on the wire so the agent cannot proceed,
        # and signal prompt() to cancel/quiesce and surface AcpPermissionPausedError.
        turn.pause_error = AcpPermissionPausedError(
            decision.reason or "ACP permission request paused for owner action",
            session_id=session_id,
            tool_call=tool_call,
            options=options,
            reason=decision.reason,
        )
        turn.pause_trigger.set()
        return {"outcome": {"outcome": "cancelled"}}

    async def run_once(
        self,
        prompt: str | Sequence[Mapping[str, Any]],
        *,
        on_update: UpdateCallback | None = None,
        timeout_s: float | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AcpPromptResult:
        """Start, open one fresh session, execute one prompt, and clean up."""

        try:
            await self.start()
            session_id = await self.new_session()
            try:
                return await self.prompt(
                    session_id,
                    prompt,
                    on_update=on_update,
                    timeout_s=timeout_s,
                    cancel_event=cancel_event,
                )
            finally:
                await self.close_session(session_id)
        finally:
            await self.close()

    async def _cleanup_resources(self) -> None:
        """Idempotently close transport and remove any ephemeral home directory."""

        cancelled = False
        try:
            if self._transport is not None:
                try:
                    await self._transport.close()
                except asyncio.CancelledError:
                    cancelled = True
                    self._transport.kill_process_group_nowait()
        finally:
            if self._prepared_env is not None:
                self._prepared_env.cleanup()
        if cancelled:
            raise asyncio.CancelledError

    async def close(self) -> None:
        """Close active sessions, terminate the child process group, and clean env."""

        already_closed = self._closed
        self._closed = True
        try:
            if not already_closed:
                for session_id in list(self._active_sessions):
                    await self.close_session(session_id)
            self._active_sessions.clear()
        finally:
            await self._cleanup_resources()


def run_acp_prompt(
    descriptor: AcpAgentDescriptor,
    binding: AcpRunBinding,
    prompt: str | Sequence[Mapping[str, Any]],
    *,
    limits: AcpClientLimits | None = None,
    permission_policy: PermissionPolicy | None = None,
    client_handlers: Mapping[str, ClientMethodHandler] | None = None,
    on_update: UpdateCallback | None = None,
    timeout_s: float | None = None,
) -> AcpPromptResult:
    """Synchronous convenience wrapper for executing a single isolated ACP prompt."""

    async def _run() -> AcpPromptResult:
        client = AcpClient(
            descriptor,
            binding,
            limits=limits,
            permission_policy=permission_policy,
            client_handlers=client_handlers,
        )
        return await client.run_once(
            prompt,
            on_update=on_update,
            timeout_s=timeout_s,
        )

    return asyncio.run(_run())
