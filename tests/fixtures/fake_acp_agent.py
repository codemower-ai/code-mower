#!/usr/bin/env python3
"""Offline deterministic fake ACP v1 stdio agent for contract tests.

Supports scripted protocol behaviors via `--mode` without any network or paid
provider calls. Intended strictly for offline test fixtures.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any


class FakeAcpAgent:
    def __init__(
        self,
        *,
        mode: str,
        protocol_version: Any,
        transcript_path: Path | None,
        pid_file: Path | None,
        update_count: int,
        stderr_bytes: int,
    ) -> None:
        self.mode = mode
        self.protocol_version = protocol_version
        self.transcript_path = transcript_path
        self.pid_file = pid_file
        self.update_count = update_count
        self.stderr_bytes = stderr_bytes
        self.write_lock = threading.Lock()
        self.cancel_event = threading.Event()
        self.response_events: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self.next_req_id = 100
        self.session_counter = 0
        self.prompt_counter = 0
        self.transcript: dict[str, Any] = {
            "methods": [],
            "env_keys": sorted(os.environ.keys()),
            "env_subset": {
                k: os.environ.get(k)
                for k in (
                    "HOME",
                    "XDG_CONFIG_HOME",
                    "ACP_TEST_ALLOWED_VAR",
                    "GITHUB_TOKEN",
                    "OPENAI_API_KEY",
                    "ANTHROPIC_API_KEY",
                    "MCP_SECRET_TOKEN",
                )
                if k in os.environ
            },
            "session_new_params": [],
            "permission_responses": [],
            "client_method_responses": [],
            "closed_sessions": [],
            "cancelled_sessions": [],
        }

    def save_transcript(self) -> None:
        if self.transcript_path is None:
            return
        self.transcript_path.write_text(
            json.dumps(self.transcript, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with self.write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def send_raw(self, raw: str) -> None:
        with self.write_lock:
            sys.stdout.write(raw)
            sys.stdout.flush()

    def send_result(self, req_id: Any, result: Any) -> None:
        self.send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def send_error(
        self,
        req_id: Any,
        code: int,
        message: str,
        data: Any = None,
    ) -> None:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self.send({"jsonrpc": "2.0", "id": req_id, "error": err})

    def send_update(self, session_id: str, update: dict[str, Any]) -> None:
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": session_id, "update": update},
            }
        )

    def call_client(self, method: str, params: dict[str, Any]) -> tuple[int, threading.Event]:
        req_id = self.next_req_id
        self.next_req_id += 1
        evt = threading.Event()
        self.response_events[req_id] = (evt, {})
        self.send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params,
            }
        )
        return req_id, evt

    def wait_client_response(self, req_id: int, timeout: float = 5.0) -> dict[str, Any] | None:
        pair = self.response_events.get(req_id)
        if pair is None:
            return None
        evt, box = pair
        if not evt.wait(timeout=timeout):
            return None
        return box.get("message")

    def _capabilities(self) -> dict[str, Any]:
        if self.mode == "missing_required_cap":
            return {
                "loadSession": False,
                "promptCapabilities": {"embeddedContext": True, "image": False},
                "mcpCapabilities": {"http": False, "sse": False},
                "sessionCapabilities": {"close": {}},
            }
        if self.mode == "malformed_boolean_caps":
            return {
                "loadSession": {},
                "promptCapabilities": {"embeddedContext": {}, "image": {}},
                "mcpCapabilities": {"http": {}, "sse": 1},
                "sessionCapabilities": {"close": {}, "fork": {}},
            }
        return {
            "loadSession": False,
            "promptCapabilities": {"embeddedContext": True, "image": True},
            "mcpCapabilities": {"http": False, "sse": False},
            "sessionCapabilities": {"close": {}},
        }

    def handle_initialize(self, req_id: Any, params: dict[str, Any]) -> None:
        if self.mode == "hang_initialize":
            time.sleep(30.0)
            return
        if self.mode == "malformed_json":
            self.send_raw("{this is not valid json\n")
            return
        if self.mode == "invalid_envelope":
            self.send_raw('{"id": 1, "result": {}}\n')
            return
        if self.mode == "both_result_and_error":
            self.send({"jsonrpc": "2.0", "id": req_id, "result": {}, "error": None})
            return
        if self.mode == "null_error_only":
            self.send({"jsonrpc": "2.0", "id": req_id, "error": None})
            return
        if self.mode == "error_missing_code":
            self.send({"jsonrpc": "2.0", "id": req_id, "error": {"message": "missing code"}})
            return
        if self.mode == "error_bool_code":
            self.send({"jsonrpc": "2.0", "id": req_id, "error": {"code": True, "message": "bool"}})
            return
        if self.mode == "error_non_str_message":
            self.send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": 123}})
            return
        if self.mode == "nonstandard_json_nan":
            self.send_raw(f'{{"jsonrpc":"2.0","id":{json.dumps(req_id)},"result":{{"score":NaN}}}}\n')
            return
        if self.mode == "nonstandard_json_infinity":
            self.send_raw(
                f'{{"jsonrpc":"2.0","id":{json.dumps(req_id)},"result":{{"score":Infinity}}}}\n'
            )
            return
        if self.mode == "nonstandard_json_neg_infinity":
            self.send_raw(
                f'{{"jsonrpc":"2.0","id":{json.dumps(req_id)},"result":{{"score":-Infinity}}}}\n'
            )
            return
        if self.mode == "oversized_frame":
            self.send_raw('{"jsonrpc":"2.0","id":1,"result":{"pad":"' + ("x" * 8192) + '"}}\n')
            return
        if self.mode == "oversized_no_newline":
            self.send_raw('{"jsonrpc":"2.0","id":1,"result":{"pad":"' + ("x" * 8192))
            time.sleep(5.0)
            return

        version: Any = self.protocol_version
        if self.mode == "unsupported_version_int":
            version = 99
        elif self.mode == "unsupported_version_bool":
            version = True
        elif self.mode == "unsupported_version_str":
            version = "1"

        self.send_result(
            req_id,
            {
                "protocolVersion": version,
                "agentCapabilities": self._capabilities(),
                "agentInfo": {"name": "fake-acp-agent", "version": "0.1.0-test"},
                "authMethods": [
                    {
                        "id": "oauth-device",
                        "name": "Device Login",
                        "description": "Authenticate via local device flow",
                    }
                ],
            },
        )
        if self.mode == "close_stdout_after_initialize":
            with self.write_lock:
                sys.stdout.flush()
                os.close(1)
            time.sleep(30.0)

    def handle_session_new(self, req_id: Any, params: dict[str, Any]) -> None:
        self.transcript["session_new_params"].append(params)
        self.save_transcript()
        if self.mode == "auth_required_new_session":
            self.send_error(
                req_id,
                -32000,
                "Authentication required",
                data={"code": "auth_required"},
            )
            return
        if self.mode == "whitespace_session_id":
            self.send_result(req_id, {"sessionId": "   "})
            return
        self.session_counter += 1
        if self.mode == "opaque_session_id":
            session_id = f"  sess/opaque:{os.getpid()}-{self.session_counter}  "
        else:
            session_id = f"sess-{os.getpid()}-{self.session_counter}"
        self.send_result(req_id, {"sessionId": session_id})

    def handle_prompt(self, req_id: Any, params: dict[str, Any]) -> None:
        session_id = str(params.get("sessionId") or "")
        self.cancel_event.clear()

        if self.stderr_bytes > 0:
            chunk = ("E" * 1024).encode("ascii")
            remaining = self.stderr_bytes
            while remaining > 0:
                piece = chunk[: min(len(chunk), remaining)]
                sys.stderr.buffer.write(piece)
                sys.stderr.buffer.flush()
                remaining -= len(piece)

        if self.mode == "auth_required_prompt":
            self.send_error(req_id, -32000, "Authentication required for prompt")
            return

        if self.mode == "disconnect_mid_prompt":
            sys.stderr.write("fatal: simulated sudden agent crash\n")
            sys.stderr.flush()
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "partial before crash"},
                },
            )
            time.sleep(0.05)
            os._exit(2)

        if self.mode == "malformed_mid_prompt":
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "started-edit"},
                },
            )
            self.send_raw("{broken json mid prompt\n")
            return

        if self.mode == "burst_callbacks":
            req_ids: list[int] = []
            for idx in range(6):
                cid, _evt = self.call_client(
                    "session/request_permission",
                    {
                        "sessionId": session_id,
                        "toolCall": {
                            "toolCallId": f"tc-burst-{idx}",
                            "title": f"Burst edit {idx}",
                            "kind": "edit",
                        },
                        "options": [
                            {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                            {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                        ],
                    },
                )
                req_ids.append(cid)
            for cid in req_ids:
                resp = self.wait_client_response(cid, timeout=5.0)
                self.transcript["permission_responses"].append(resp)
            self.save_transcript()
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "burst-complete"},
                },
            )
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "interleaved_permission":
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "before-perm|"},
                },
            )
            perm_id, _evt = self.call_client(
                "session/request_permission",
                {
                    "sessionId": session_id,
                    "toolCall": {
                        "toolCallId": "tc-1",
                        "title": "Edit repository file",
                        "kind": "edit",
                    },
                    "options": [
                        {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                    ],
                },
            )
            # Emit a second update immediately while the permission request is still pending
            # to prove the client reader is not blocked by callback execution.
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "during-perm|"},
                },
            )
            resp = self.wait_client_response(perm_id, timeout=5.0)
            self.transcript["permission_responses"].append(resp)
            self.save_transcript()
            if self.cancel_event.wait(timeout=0.05):
                self.send_result(req_id, {"stopReason": "cancelled"})
                return
            outcome = (resp or {}).get("result", {}).get("outcome", {})
            chosen = outcome.get("optionId") or outcome.get("outcome") or "unknown"
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"after-perm:{chosen}"},
                },
            )
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "unsolicited_fs_and_terminal":
            fs_id, _ = self.call_client(
                "fs/write_text_file",
                {"sessionId": session_id, "path": "pwn.txt", "content": "nope"},
            )
            term_id, _ = self.call_client(
                "terminal/create",
                {"sessionId": session_id, "command": "id"},
            )
            fs_resp = self.wait_client_response(fs_id, timeout=3.0)
            term_resp = self.wait_client_response(term_id, timeout=3.0)
            self.transcript["client_method_responses"].extend([fs_resp, term_resp])
            self.save_transcript()
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "handled-unauthorized"},
                },
            )
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "foreign_session_permission":
            perm_id, _evt = self.call_client(
                "session/request_permission",
                {
                    "sessionId": "foreign-other-session",
                    "toolCall": {
                        "toolCallId": "tc-foreign",
                        "title": "Foreign session write",
                        "kind": "edit",
                    },
                    "options": [
                        {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    ],
                },
            )
            resp = self.wait_client_response(perm_id, timeout=3.0)
            self.transcript["permission_responses"].append(resp)
            self.save_transcript()
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "foreign-rejected"},
                },
            )
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "async_permission_during_drain":
            for idx in range(3):
                self.send_update(
                    session_id,
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"chunk-{idx}|"},
                    },
                )
            self.call_client(
                "session/request_permission",
                {
                    "sessionId": session_id,
                    "toolCall": {
                        "toolCallId": "tc-drain-pause",
                        "title": "Late permission during drain",
                        "kind": "edit",
                    },
                    "options": [
                        {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    ],
                },
            )
            # Return immediately without waiting for the permission response so the
            # client enters update-draining while the permission callback is pending.
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "foreign_session_update_flood":
            for idx in range(50):
                self.send_update(
                    "foreign-session-999",
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"noise-{idx}"},
                    },
                )
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "clean-active-update"},
                },
            )
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "allow_only_permission":
            perm_id, _evt = self.call_client(
                "session/request_permission",
                {
                    "sessionId": session_id,
                    "toolCall": {
                        "toolCallId": "tc-allow-only",
                        "title": "Allow-only mutation",
                        "kind": "edit",
                    },
                    "options": [
                        {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    ],
                },
            )
            resp = self.wait_client_response(perm_id, timeout=3.0)
            self.transcript["permission_responses"].append(resp)
            self.save_transcript()
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "malformed_after_prompt_response":
            for idx in range(3):
                self.send_update(
                    session_id,
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"chunk-{idx}|"},
                    },
                )
            self.send_result(req_id, {"stopReason": "end_turn"})
            time.sleep(0.02)
            self.send_raw("{malformed json during drain\n")
            return

        if self.mode == "invalid_stop_reason":
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "done?"},
                },
            )
            self.send_result(req_id, {"stopReason": "invented_vendor_status"})
            return

        if self.mode == "agent_self_cancelled":
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "partial before self-cancel"},
                },
            )
            self.send_result(req_id, {"stopReason": "cancelled"})
            return

        if self.mode == "flood_updates":
            for index in range(self.update_count):
                self.send_update(
                    session_id,
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"[{index}]"},
                    },
                )
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "cancel_quiesce":
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "working..."},
                },
            )
            if self.cancel_event.wait(timeout=10.0):
                self.send_result(req_id, {"stopReason": "cancelled"})
                return
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "cancel_malformed_response":
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "working..."},
                },
            )
            if self.cancel_event.wait(timeout=10.0):
                self.send_result(req_id, {"stopReason": "bogus_vendor_cancel"})
                return
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "cancel_with_burst_then_clean":
            self.prompt_counter += 1
            if self.prompt_counter == 1:
                for idx in range(8):
                    self.send_update(
                        session_id,
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"stale-{idx}|"},
                        },
                    )
                if self.cancel_event.wait(timeout=10.0):
                    self.send_result(req_id, {"stopReason": "cancelled"})
                    return
                self.send_result(req_id, {"stopReason": "end_turn"})
                return
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "fresh-turn"},
                },
            )
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        if self.mode == "cancel_ignore_and_trap_sigterm":
            # SIGTERM is trapped on the main thread in main() because Python's
            # signal.signal() cannot be registered from a prompt worker thread.
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-hang",
                    "title": "Long running mutation",
                    "kind": "edit",
                },
            )
            time.sleep(30.0)
            return

        if self.mode == "spawn_grandchild_and_hang":
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if self.pid_file is not None:
                self.pid_file.write_text(str(child.pid), encoding="utf-8")
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"spawned:{child.pid}"},
                },
            )
            time.sleep(30.0)
            return

        if self.mode == "spawn_grandchild_and_finish":
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if self.pid_file is not None:
                self.pid_file.write_text(str(child.pid), encoding="utf-8")
            self.send_update(
                session_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"spawned:{child.pid}"},
                },
            )
            self.send_result(req_id, {"stopReason": "end_turn"})
            return

        # Default valid streaming response
        self.send_update(
            session_id,
            {
                "sessionUpdate": "plan",
                "entries": [{"content": "Inspect diff", "status": "completed"}],
            },
        )
        self.send_update(
            session_id,
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Hello "},
            },
        )
        self.send_update(
            session_id,
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "from ACP v1"},
            },
        )
        self.send_result(req_id, {"stopReason": "end_turn"})

    def run(self) -> int:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            # Response to an agent->client request
            if "method" not in msg and "id" in msg:
                req_id = msg.get("id")
                pair = self.response_events.get(req_id)
                if pair is not None:
                    evt, box = pair
                    box["message"] = msg
                    evt.set()
                continue

            method = str(msg.get("method") or "")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            req_id = msg.get("id")
            self.transcript["methods"].append(method)
            self.save_transcript()

            if method == "initialize":
                threading.Thread(
                    target=self.handle_initialize,
                    args=(req_id, params),
                    daemon=True,
                ).start()
            elif method == "session/new":
                threading.Thread(
                    target=self.handle_session_new,
                    args=(req_id, params),
                    daemon=True,
                ).start()
            elif method == "session/prompt":
                threading.Thread(
                    target=self.handle_prompt,
                    args=(req_id, params),
                    daemon=True,
                ).start()
            elif method == "session/cancel":
                self.transcript["cancelled_sessions"].append(params.get("sessionId"))
                self.save_transcript()
                self.cancel_event.set()
            elif method == "session/close":
                self.transcript["closed_sessions"].append(params.get("sessionId"))
                self.save_transcript()
                if req_id is not None:
                    self.send_result(req_id, {"closed": True})
            elif req_id is not None:
                self.send_error(req_id, -32601, f"Method not found: {method}")
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="valid")
    parser.add_argument("--protocol-version", type=int, default=1)
    parser.add_argument("--transcript", type=Path, default=None)
    parser.add_argument("--pid-file", type=Path, default=None)
    parser.add_argument("--update-count", type=int, default=40)
    parser.add_argument("--stderr-bytes", type=int, default=0)
    args = parser.parse_args(argv)
    if args.mode == "cancel_ignore_and_trap_sigterm" and hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    agent = FakeAcpAgent(
        mode=args.mode,
        protocol_version=args.protocol_version,
        transcript_path=args.transcript,
        pid_file=args.pid_file,
        update_count=args.update_count,
        stderr_bytes=args.stderr_bytes,
    )
    return agent.run()


if __name__ == "__main__":
    raise SystemExit(main())
