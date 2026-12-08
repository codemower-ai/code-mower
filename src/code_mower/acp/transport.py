"""Bounded async JSON-RPC 2.0 over stdio transport for ACP v1 agents.

Security and reliability invariants:
- Launches `argv` strictly via `create_subprocess_exec` (never `shell=True`).
- Enforces `max_frame_bytes` incrementally before JSON decoding.
- Continuously drains `stderr` into a bounded buffer to prevent pipe deadlocks.
- Dispatches incoming agent-to-client requests on concurrent bounded tasks so
  callbacks never block the stdout reader loop.
- Isolates child processes in a dedicated POSIX process group and guarantees
  SIGTERM -> bounded grace -> SIGKILL group termination with zero leaked
  children or zombies.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import json
import math
import os
from pathlib import Path
import signal
import time
from typing import Any

from .errors import (
    AcpAuthRequiredError,
    AcpError,
    AcpProtocolError,
    AcpTimeoutError,
    AcpTransportError,
)
from .models import ACP_AUTH_REQUIRED_CODE, AcpClientLimits

NotificationHandler = Callable[[str, dict[str, Any]], None]
RequestHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _reject_nonstandard_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant {token!r} is not allowed")


def _is_auth_required_rpc_error(code: Any, message: str, data: Any) -> bool:
    if code == ACP_AUTH_REQUIRED_CODE:
        return True
    if isinstance(data, Mapping):
        for key in ("code", "reason", "error"):
            value = str(data.get(key) or "").strip().lower()
            if value in {"auth_required", "authentication_required", "unauthenticated"}:
                return True
    lowered = message.lower()
    return "auth required" in lowered or "authentication required" in lowered


class JsonRpcResponseError(AcpTransportError):
    """Structured JSON-RPC error returned by the ACP agent."""

    def __init__(
        self,
        *,
        rpc_code: int,
        rpc_message: str,
        rpc_data: Any = None,
    ) -> None:
        super().__init__(
            f"ACP JSON-RPC error {rpc_code}: {rpc_message}",
            code="acp_jsonrpc_error",
            detail={"rpc_code": rpc_code, "rpc_message": rpc_message},
        )
        self.rpc_code = rpc_code
        self.rpc_message = rpc_message
        self.rpc_data = rpc_data


class JsonRpcStdioTransport:
    """Async newline-delimited JSON-RPC 2.0 stdio transport with strict bounds."""

    def __init__(
        self,
        *,
        argv: tuple[str, ...],
        cwd: Path,
        env: Mapping[str, str],
        limits: AcpClientLimits,
        on_notification: NotificationHandler,
        on_request: RequestHandler,
    ) -> None:
        self._argv = argv
        self._cwd = cwd
        self._env = dict(env)
        self._limits = limits
        self._on_notification = on_notification
        self._on_request = on_request

        self._proc: asyncio.subprocess.Process | None = None
        self._pgid: int | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._callback_tasks: set[asyncio.Task[None]] = set()
        self._callback_semaphore = asyncio.Semaphore(limits.max_concurrent_callbacks)
        self._write_lock = asyncio.Lock()

        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._read_buf = bytearray()
        self._stderr_buf = bytearray()
        self._stderr_truncated = False
        self._fatal_error: AcpError | None = None
        self._closed = False
        self._closing = False
        self._started = False

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode if self._proc is not None else None

    @property
    def fatal_error(self) -> AcpError | None:
        return self._fatal_error

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and not self._closed

    @property
    def stderr_excerpt(self) -> str:
        text = self._stderr_buf.decode("utf-8", errors="replace")
        max_bytes = self._limits.max_stderr_bytes
        encoded = text.encode("utf-8")
        if len(encoded) <= max_bytes:
            return text
        return encoded[:max_bytes].decode("utf-8", errors="ignore")

    @property
    def stderr_truncated(self) -> bool:
        if self._stderr_truncated:
            return True
        decoded = self._stderr_buf.decode("utf-8", errors="replace")
        return len(decoded.encode("utf-8")) > self._limits.max_stderr_bytes

    async def start(self) -> None:
        if self._closed:
            raise AcpTransportError("ACP transport is already closed")
        if self._started:
            return
        self._started = True
        try:
            coro = asyncio.create_subprocess_exec(
                *self._argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._cwd),
                env=self._env,
                start_new_session=(os.name == "posix"),
            )
            self._proc = await asyncio.wait_for(coro, timeout=self._limits.startup_timeout_s)
        except TimeoutError as exc:
            raise AcpTimeoutError(
                f"ACP agent process failed to start within {self._limits.startup_timeout_s}s",
                stage="startup",
                timeout_s=self._limits.startup_timeout_s,
            ) from exc
        except OSError as exc:
            raise AcpTransportError(
                f"Failed to launch ACP agent command {self._argv[0]!r}: {exc}",
                detail={"executable": self._argv[0]},
            ) from exc

        if os.name == "posix" and self._proc.pid is not None:
            self._pgid = self._proc.pid

        if self._closed:
            await self.force_kill_process_group()
            raise AcpTransportError("ACP transport was closed during startup")

        self._reader_task = asyncio.create_task(self._read_stdout_loop(), name="acp-stdout-reader")
        self._stderr_task = asyncio.create_task(self._drain_stderr_loop(), name="acp-stderr-drain")

    async def send_request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float,
        stage: str,
    ) -> Any:
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise AcpProtocolError("timeout_s must be a finite positive number")
        if self._fatal_error is not None:
            raise self._fatal_error
        if self._closed or self._proc is None or self._proc.stdin is None:
            raise AcpTransportError("ACP transport is not connected")

        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
        }
        if params is not None:
            payload["params"] = params

        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = future
        deadline = time.monotonic() + timeout_s
        try:
            await self._write_frame(
                payload,
                timeout_s=max(0.0, deadline - time.monotonic()),
                stage=stage,
            )
            remaining = max(0.0, deadline - time.monotonic())
            return await asyncio.wait_for(future, timeout=remaining)
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise AcpTimeoutError(
                f"ACP request {method!r} timed out after {timeout_s}s",
                stage=stage,
                timeout_s=timeout_s,
            ) from exc
        except BaseException:
            self._pending.pop(req_id, None)
            raise

    async def send_notification(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
        stage: str = "cancel",
    ) -> None:
        if self._closed or self._proc is None or self._proc.stdin is None:
            return
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        effective_timeout = self._limits.cancel_timeout_s if timeout_s is None else timeout_s
        await self._write_frame(payload, timeout_s=effective_timeout, stage=stage)

    async def _write_frame(
        self,
        payload: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
        stage: str = "write",
    ) -> None:
        try:
            encoded_json = json.dumps(
                payload,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            raw = (encoded_json + "\n").encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise AcpProtocolError(
                f"Failed to serialize ACP JSON-RPC frame: {exc}"
            ) from exc
        if len(raw) - 1 > self._limits.max_frame_bytes:
            raise AcpTransportError(
                f"Outgoing ACP JSON-RPC frame exceeded max_frame_bytes ({self._limits.max_frame_bytes})",
                code="acp_frame_too_large",
                detail={
                    "max_frame_bytes": self._limits.max_frame_bytes,
                    "frame_bytes": len(raw) - 1,
                },
            )
        if self._proc is None or self._proc.stdin is None:
            raise AcpTransportError("ACP stdin pipe is unavailable")

        deadline = None if timeout_s is None else (time.monotonic() + timeout_s)
        acquired = False
        try:
            if deadline is None:
                await self._write_lock.acquire()
            else:
                await asyncio.wait_for(
                    self._write_lock.acquire(),
                    timeout=max(0.0, deadline - time.monotonic()),
                )
            acquired = True
            if self._proc is None or self._proc.stdin is None or self._proc.stdin.is_closing():
                raise AcpTransportError("ACP stdin pipe is closed")
            self._proc.stdin.write(raw)
            drain_coro = self._proc.stdin.drain()
            if deadline is None:
                await drain_coro
            else:
                await asyncio.wait_for(
                    drain_coro,
                    timeout=max(0.0, deadline - time.monotonic()),
                )
        except TimeoutError as exc:
            assert timeout_s is not None
            raise AcpTimeoutError(
                f"Timed out writing ACP frame to agent stdin after {timeout_s}s",
                stage=stage,
                timeout_s=timeout_s,
            ) from exc
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            err = AcpTransportError(f"Failed writing to ACP agent stdin: {exc}")
            self._fail_pending(err)
            raise err from exc
        finally:
            if acquired:
                self._write_lock.release()

    async def _read_next_frame(self) -> bytes | None:
        assert self._proc is not None and self._proc.stdout is not None
        stdout = self._proc.stdout
        max_bytes = self._limits.max_frame_bytes
        chunk_size = min(65536, max_bytes + 1)

        while True:
            newline_idx = self._read_buf.find(b"\n")
            if newline_idx != -1:
                line = bytes(self._read_buf[:newline_idx])
                del self._read_buf[: newline_idx + 1]
                if line.endswith(b"\r"):
                    line = line[:-1]
                if len(line) > max_bytes:
                    raise AcpTransportError(
                        f"Incoming ACP JSON-RPC frame exceeded max_frame_bytes ({max_bytes})",
                        code="acp_frame_too_large",
                        detail={"max_frame_bytes": max_bytes, "frame_bytes": len(line)},
                    )
                if not line.strip():
                    continue
                return line

            buffered_limit = max_bytes + 1 if self._read_buf.endswith(b"\r") else max_bytes
            if len(self._read_buf) > buffered_limit:
                raise AcpTransportError(
                    f"Incoming ACP JSON-RPC frame exceeded max_frame_bytes ({max_bytes})",
                    code="acp_frame_too_large",
                    detail={"max_frame_bytes": max_bytes},
                )

            chunk = await stdout.read(chunk_size)
            if not chunk:
                if not self._read_buf.strip():
                    self._read_buf.clear()
                    return None
                trailing = bytes(self._read_buf)
                self._read_buf.clear()
                if len(trailing) > max_bytes:
                    raise AcpTransportError(
                        f"Incoming ACP JSON-RPC frame exceeded max_frame_bytes ({max_bytes})",
                        code="acp_frame_too_large",
                        detail={"max_frame_bytes": max_bytes},
                    )
                return trailing
            self._read_buf.extend(chunk)

    async def _read_stdout_loop(self) -> None:
        try:
            while True:
                frame = await self._read_next_frame()
                if frame is None:
                    break
                try:
                    text = frame.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise AcpProtocolError(
                        f"Incoming ACP frame is not valid UTF-8: {exc}"
                    ) from exc
                try:
                    message = json.loads(
                        text,
                        parse_constant=_reject_nonstandard_json_constant,
                    )
                except (json.JSONDecodeError, ValueError) as exc:
                    msg = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
                    raise AcpProtocolError(
                        f"Malformed JSON from ACP agent: {msg}"
                    ) from exc
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise AcpProtocolError(
                        "Invalid JSON-RPC 2.0 envelope from ACP agent"
                    )
                await self._dispatch_message(message)
        except asyncio.CancelledError:
            raise
        except AcpError as exc:
            self._fail_pending(exc)
            await self.force_kill_process_group()
        except Exception as exc:
            err = AcpTransportError(f"ACP stdout reader failed: {exc}")
            self._fail_pending(err)
            await self.force_kill_process_group()
        else:
            if not self._closing:
                code = self._proc.returncode if self._proc is not None else None
                err = AcpTransportError(
                    "ACP agent process closed stdout unexpectedly",
                    code="acp_unexpected_disconnect",
                    detail={
                        "returncode": code,
                        "stderr_excerpt": self.stderr_excerpt[:512],
                    },
                )
                self._fail_pending(err)

    async def _dispatch_message(self, message: dict[str, Any]) -> None:
        has_method = "method" in message
        has_id = "id" in message

        if has_method and has_id:
            method = message.get("method")
            if not isinstance(method, str) or not method:
                raise AcpProtocolError("Incoming JSON-RPC request has invalid method")
            params = message.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise AcpProtocolError(f"Incoming request {method!r} params must be an object")
            if len(self._callback_tasks) >= self._limits.max_pending_callbacks:
                overflow_response: dict[str, Any] = {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {
                        "code": -32001,
                        "message": (
                            "ACP client pending callback capacity exceeded "
                            f"({self._limits.max_pending_callbacks})"
                        ),
                    },
                }
                if not self._closed and not self._closing:
                    await self._write_frame(
                        overflow_response,
                        timeout_s=min(2.0, self._limits.cancel_timeout_s),
                        stage="callback_overflow_response",
                    )
                return
            task = asyncio.create_task(
                self._handle_incoming_request(message["id"], method, params),
                name=f"acp-cb-{method}",
            )
            self._callback_tasks.add(task)
            task.add_done_callback(self._callback_tasks.discard)
            return

        if has_method:
            method = message.get("method")
            if not isinstance(method, str) or not method:
                raise AcpProtocolError("Incoming JSON-RPC notification has invalid method")
            params = message.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise AcpProtocolError(
                    f"Incoming notification {method!r} params must be an object"
                )
            self._on_notification(method, params)
            return

        if has_id:
            req_id = message.get("id")
            if type(req_id) is not int:
                return
            future = self._pending.pop(req_id, None)
            if future is None or future.done():
                return
            has_result = "result" in message
            has_error = "error" in message
            if has_result and has_error:
                future.set_exception(
                    AcpProtocolError(
                        "JSON-RPC 2.0 response must not contain both 'result' and 'error'"
                    )
                )
                return
            if has_error:
                err_obj = message["error"]
                if not isinstance(err_obj, Mapping):
                    future.set_exception(
                        AcpProtocolError("JSON-RPC error response field must be an object")
                    )
                    return
                rpc_code = err_obj.get("code")
                rpc_message = err_obj.get("message")
                if type(rpc_code) is not int or not isinstance(rpc_message, str):
                    future.set_exception(
                        AcpProtocolError(
                            "JSON-RPC error response must contain integer 'code' and string 'message'"
                        )
                    )
                    return
                rpc_data = err_obj.get("data")
                if _is_auth_required_rpc_error(rpc_code, rpc_message, rpc_data):
                    future.set_exception(
                        AcpAuthRequiredError(
                            f"ACP agent requires authentication: {rpc_message}",
                            rpc_code=rpc_code,
                        )
                    )
                else:
                    future.set_exception(
                        JsonRpcResponseError(
                            rpc_code=rpc_code,
                            rpc_message=rpc_message,
                            rpc_data=rpc_data,
                        )
                    )
                return
            if not has_result:
                future.set_exception(
                    AcpProtocolError("JSON-RPC response missing both 'result' and 'error'")
                )
                return
            future.set_result(message["result"])
            return

        raise AcpProtocolError("JSON-RPC 2.0 message must contain 'method' or 'id'")

    async def _handle_incoming_request(
        self,
        req_id: Any,
        method: str,
        params: dict[str, Any],
    ) -> None:
        async with self._callback_semaphore:
            try:
                result = await self._on_request(method, params)
                response: dict[str, Any] = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": result,
                }
            except JsonRpcResponseError as exc:
                response = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": exc.rpc_code,
                        "message": exc.rpc_message,
                    },
                }
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                response = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32603,
                        "message": f"Client callback error for {method}: {exc}",
                    },
                }
            if not self._closed and not self._closing:
                try:
                    await self._write_frame(
                        response,
                        timeout_s=min(2.0, self._limits.cancel_timeout_s),
                        stage="callback_response",
                    )
                except AcpError as exc:
                    if isinstance(exc, AcpProtocolError) or exc.code == "acp_frame_too_large":
                        if exc.code == "acp_frame_too_large":
                            fallback_msg = "Client callback response exceeds max_frame_bytes"
                        else:
                            safe_detail = (
                                str(exc).encode("utf-8", errors="replace").decode("utf-8")[:160]
                            )
                            fallback_msg = (
                                f"Client callback response serialization error for {method}: "
                                f"{safe_detail}"
                            )
                        fallback: dict[str, Any] = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32603,
                                "message": fallback_msg,
                            },
                        }
                        try:
                            await self._write_frame(
                                fallback,
                                timeout_s=min(2.0, self._limits.cancel_timeout_s),
                                stage="callback_response",
                            )
                        except AcpError:
                            pass

    async def _drain_stderr_loop(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        stderr = self._proc.stderr
        max_bytes = self._limits.max_stderr_bytes
        try:
            while True:
                chunk = await stderr.read(4096)
                if not chunk:
                    break
                remaining = max_bytes - len(self._stderr_buf)
                if remaining > 0:
                    self._stderr_buf.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        self._stderr_truncated = True
                else:
                    self._stderr_truncated = True
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    def _fail_pending(self, error: AcpError) -> None:
        if self._fatal_error is None:
            self._fatal_error = error
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(error)

    def _pgid_alive(self) -> bool:
        if os.name != "posix" or self._pgid is None:
            return False
        try:
            os.killpg(self._pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _signal_group(self, *, force: bool) -> None:
        if os.name == "posix" and self._pgid is not None and hasattr(os, "killpg"):
            sig = getattr(signal, "SIGKILL", signal.SIGTERM) if force else signal.SIGTERM
            try:
                os.killpg(self._pgid, sig)
                return
            except ProcessLookupError:
                return
            except PermissionError:
                pass
        if self._proc is not None and self._proc.returncode is None:
            try:
                if force:
                    self._proc.kill()
                else:
                    self._proc.terminate()
            except ProcessLookupError:
                pass

    async def wait_inflight_callbacks(self, *, timeout_s: float = 0.5) -> None:
        """Wait briefly for in-flight agent-to-client callback responses to flush."""

        tasks = [task for task in self._callback_tasks if not task.done()]
        if not tasks:
            return
        await asyncio.wait(tasks, timeout=timeout_s)

    async def cancel_inflight_callbacks(self, *, timeout_s: float | None = None) -> bool:
        """Cancel and await outstanding callbacks; return False if any remain after timeout."""

        tasks = list(self._callback_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if not tasks:
            return True
        if timeout_s is None:
            await asyncio.gather(*tasks, return_exceptions=True)
            return True
        done, pending = await asyncio.wait(tasks, timeout=timeout_s)
        for task in done:
            if not task.cancelled():
                task.exception()
        return not pending

    def kill_process_group_nowait(self) -> None:
        """Immediately send a non-blocking force-kill signal to the process group."""

        self._signal_group(force=True)

    async def force_kill_process_group(self) -> None:
        """Terminate the entire child process group (SIGTERM -> grace -> SIGKILL)."""

        if self._proc is None:
            return
        if self._proc.returncode is None or self._pgid_alive():
            self._signal_group(force=False)
            deadline = time.monotonic() + self._limits.kill_grace_s
            if self._proc.returncode is None:
                try:
                    await asyncio.wait_for(
                        self._proc.wait(),
                        timeout=self._limits.kill_grace_s,
                    )
                except TimeoutError:
                    pass
            # Also wait briefly if grandchildren remain in the process group.
            while self._pgid_alive() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)

            if self._proc.returncode is None or self._pgid_alive():
                self._signal_group(force=True)
                if self._proc.returncode is None:
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                    except TimeoutError:
                        pass
                kill_deadline = time.monotonic() + 1.0
                while self._pgid_alive() and time.monotonic() < kill_deadline:
                    await asyncio.sleep(0.02)

    async def close(self) -> None:
        """Close stdin, guarantee process-group termination, and join tasks."""

        already_closed = self._closed
        self._closing = True
        self._closed = True

        if self._proc is not None and self._proc.stdin is not None:
            try:
                if not self._proc.stdin.is_closing():
                    self._proc.stdin.close()
            except OSError:
                pass

        if not already_closed and self._proc is not None and self._proc.returncode is None:
            try:
                await asyncio.wait_for(
                    self._proc.wait(),
                    timeout=min(0.25, self._limits.kill_grace_s),
                )
            except TimeoutError:
                pass

        await self.force_kill_process_group()

        tasks: list[asyncio.Task[Any]] = list(self._callback_tasks)
        for bg in (self._reader_task, self._stderr_task):
            if bg is not None and not bg.done():
                bg.cancel()
                tasks.append(bg)
        for task in list(self._callback_tasks):
            if not task.done():
                task.cancel()
        if tasks:
            done, _pending = await asyncio.wait(tasks, timeout=self._limits.cancel_timeout_s)
            for task in done:
                if not task.cancelled():
                    task.exception()
        self._callback_tasks.clear()

        if self._pending:
            self._fail_pending(AcpTransportError("ACP transport closed"))
