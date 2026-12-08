# Code Mower ACP v1 Stdio Transport

Code Mower provides a shared Python **Agent Client Protocol (ACP) v1** stdio
client under `code_mower.acp` so builder and reviewer runners can talk to
ACP-compatible agent CLIs (such as `devin acp --agent-type review --model <MODEL>`
or `grok agent stdio`) through one bounded, fail-closed transport.

> **Authority boundary:** A passing ACP handshake, capability negotiation, or
> protocol probe grants **no** review authority, **no** merge authority, and
> **no** filesystem, MCP, or terminal execution authority. Qualification,
> repository permissions, and merge gating remain exclusively in Code Mower's
> policy and execution layers.

## Installation Requirements

- **Base installation (`pip install code-mower`):** Keeps Code Mower's minimal
  base dependency set (`PyYAML`, `packaging`) unchanged. The shared
  `code_mower.acp` stdio client and its offline contract test suite run on the
  Python 3.12+ standard library with zero extra runtime dependencies and zero
  network calls.
- **Optional ACP SDK extra (`pip install 'code-mower[acp]'`):** Installs the
  pinned official ACP Python SDK (`agent-client-protocol>=1.0.0,<2`) for
  consumers that want optional Pydantic `acp.schema` validation via
  `code_mower.acp.validate_with_sdk_schema()` and `acp_sdk_info()`.

## Supported Transport Scope (ACP v1 over Stdio)

The shared client (`code_mower.acp.AcpClient`) implements stable ACP v1
newline-delimited JSON-RPC 2.0 over `stdio`:

- **No shell execution:** Launches configured `AcpAgentDescriptor.argv`
  directly via `asyncio.create_subprocess_exec` (shell strings and NUL bytes
  are rejected fail-closed).
- **Explicit environment isolation:** Copies only a minimal OS baseline plus
  explicitly declared `env_refs`, `auth_refs`, and run-scoped `extra_env_refs`.
  Reviewer runs always execute with an isolated `HOME`/`XDG_*` tree (never
  preserving ambient user config) and never inherit unselected descriptor-level
  MCP servers or ambient auth tokens.
- **Handshake and capability negotiation (`initialize`):** Negotiates only
  supported protocol versions (`protocolVersion: 1`). Unsupported required
  capabilities fail closed with `AcpUnsupportedCapabilityError`; unsupported
  optional capabilities are reported in `NegotiatedCapabilities.absent_optional`.
- **Fresh isolated sessions (`session/new`):** Every run opens a new session
  bound to the caller's isolated checkout (`cwd`), role (`builder` or
  `reviewer`), `job_id`, and 40-character `expected_head_sha`. `prompt()`
  verifies the `session_id` belongs to an active session opened on that client
  and validates `stopReason` against the ACP v1 enum (`end_turn`, `max_tokens`,
  `max_turn_requests`, `refusal`, `cancelled`). Reviewer runs never call
  `session/load` or `session/resume` on a builder conversation.
- **Streaming and non-blocking callbacks (`session/prompt`, `session/update`,
  `session/request_permission`):** Each `AcpClient` permits at most one active
  `prompt()` turn at a time (concurrent `prompt()` calls on the same client
  fail closed with `AcpProtocolError` so per-turn permission and update state
  cannot collide). Incoming agent-to-client requests run on bounded concurrent
  tasks with a strict `max_pending_callbacks` cap (overflows return JSON-RPC
  error `-32001`) so permission callbacks never stall stdout framing or grow
  unboundedly. The default permission policy (`default_permission_policy`) fails
  closed and pauses for owner action (`AcpPermissionPausedError`) rather than
  blanket auto-approving. Unsolicited `fs/*` or `terminal/*` client requests are
  rejected unless explicitly authorized by the execution layer.
- **Strict bounds and cleanup (`session/cancel`, `session/close`):** Enforces
  incremental `max_frame_bytes`, bounded `max_update_queue`, bounded
  `max_retained_updates` (retaining up to `max_retained_updates` updates in
  `AcpPromptResult.updates` and setting `updates_truncated` /
  `dropped_retained_updates` while continuing to stream to `on_update`),
  bounded `max_retained_permission_events` (retaining up to
  `max_retained_permission_events` entries in
  `AcpPromptResult.permission_events` and setting
  `permission_events_truncated` / `dropped_permission_events`), bounded
  `max_stderr_bytes`, and startup/run/cancel/kill timeouts across stdin
  writes/drains and update-consumer draining (honoring `cancel_event` during
  update draining as well). Outstanding agent callbacks and abandoned queued
  updates from cancelled or failed turns are settled/cleared before releasing
  the prompt guard. Cancellation sends `session/cancel`, waits up to
  `cancel_timeout_s` for quiescence, and escalates to full POSIX process-group
  termination (`SIGTERM` -> grace -> `SIGKILL`) so no child or grandchild
  processes leak. Any interrupted builder prompt or uncertain mutation
  (including mid-prompt disconnects, protocol errors, timeouts, non-quiesced
  cancellations, or agent-reported `stopReason: "cancelled"` on a
  mutation-capable turn) sets `uncertain_mutation=True` and
  `reconciliation_required=True` so Code Mower reconciles state instead of
  blindly replaying. Pre-set `cancel_event` stops dispatch before sending
  `session/prompt` with `reconciliation_required=False`.
- **Runtime error vs. review verdict separation:** Every `AcpPromptResult` and
  every `AcpError.to_runtime_record()` sets `verdict=None`. Downstream runners
  (`#1116`–`#1118`) validate structured output and provenance separately before
  emitting any review artifact.

## Offline Verification

Run the zero-network offline contract suite (powered by
`tests/fixtures/fake_acp_agent.py`):

```bash
python -m unittest tests/test_acp_client.py
```

See also the supporting research note in [ACP Bridge Spike](acp-bridge-spike.md).
