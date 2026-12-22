"""Offline contract tests for the shared ACP v1 Python client."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from code_mower.acp import (  # noqa: E402
    ACP_PROTOCOL_VERSION,
    ACP_SDK_EXTRA,
    ACP_SDK_PACKAGE,
    ACP_SDK_REQUIREMENT,
    AcpAgentDescriptor,
    AcpAuthRequiredError,
    AcpCancelledError,
    AcpClient,
    AcpClientLimits,
    AcpConfigError,
    AcpPermissionDecision,
    AcpPermissionPausedError,
    AcpPermissionRequest,
    AcpProtocolError,
    AcpRunBinding,
    AcpTimeoutError,
    AcpTransportError,
    AcpUnsupportedCapabilityError,
    AcpUnsupportedVersionError,
    NegotiatedCapabilities,
    acp_sdk_info,
    build_role_permission_policy,
    capability_is_supported,
    reviewer_deny_all_policy,
    run_acp_prompt,
    validate_with_sdk_schema,
)

FAKE_AGENT = ROOT / "tests" / "fixtures" / "fake_acp_agent.py"
HEAD_SHA = "a" * 40


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _make_descriptor(
    mode: str = "valid",
    *,
    transcript: Path | None = None,
    pid_file: Path | None = None,
    update_count: int = 40,
    stderr_bytes: int = 0,
    **kwargs,
) -> AcpAgentDescriptor:
    argv = [sys.executable, "-u", str(FAKE_AGENT), "--mode", mode]
    if transcript is not None:
        argv.extend(["--transcript", str(transcript)])
    if pid_file is not None:
        argv.extend(["--pid-file", str(pid_file)])
    if update_count != 40:
        argv.extend(["--update-count", str(update_count)])
    if stderr_bytes > 0:
        argv.extend(["--stderr-bytes", str(stderr_bytes)])
    return AcpAgentDescriptor(
        argv=tuple(argv),
        agent_id=kwargs.pop("agent_id", "fake-acp"),
        model_id=kwargs.pop("model_id", "offline-fixture-model"),
        **kwargs,
    )


class AcpDescriptorAndBindingValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.checkout = Path(self.temp.name) / "repo"
        self.checkout.mkdir()

    def test_descriptor_rejects_shell_string_and_invalid_argv(self) -> None:
        with self.assertRaisesRegex(AcpConfigError, "sequence of strings"):
            AcpAgentDescriptor(argv="devin acp --agent-type review", agent_id="devin")  # type: ignore[arg-type]
        with self.assertRaisesRegex(AcpConfigError, "must not be empty"):
            AcpAgentDescriptor(argv=(), agent_id="devin")
        with self.assertRaisesRegex(AcpConfigError, "NUL"):
            AcpAgentDescriptor(argv=("devin", "acp\x00bad"), agent_id="devin")

    def test_binding_validates_checkout_role_job_id_and_head_sha(self) -> None:
        with self.assertRaisesRegex(AcpConfigError, "existing directory"):
            AcpRunBinding(
                checkout_path=self.checkout / "missing",
                role="reviewer",
                job_id="job-1",
                expected_head_sha=HEAD_SHA,
            )
        with self.assertRaisesRegex(AcpConfigError, "role must be one of"):
            AcpRunBinding(
                checkout_path=self.checkout,
                role="admin",
                job_id="job-1",
                expected_head_sha=HEAD_SHA,
            )
        with self.assertRaisesRegex(AcpConfigError, "40-character"):
            AcpRunBinding(
                checkout_path=self.checkout,
                role="reviewer",
                job_id="job-1",
                expected_head_sha="short-sha",
            )

    def test_mcp_servers_reject_non_mapping_entries_before_dict_conversion(self) -> None:
        for bad_entry in (
            ([("name", "pair-list")],),
            ("not-a-mapping",),
            (123,),
        ):
            with self.subTest(bad_entry=bad_entry):
                with self.assertRaisesRegex(AcpConfigError, "must be JSON objects"):
                    AcpAgentDescriptor(
                        argv=("devin", "acp"),
                        agent_id="devin",
                        mcp_servers=bad_entry,  # type: ignore[arg-type]
                    )
                with self.assertRaisesRegex(AcpConfigError, "must be JSON objects"):
                    AcpRunBinding(
                        checkout_path=self.checkout,
                        role="reviewer",
                        job_id="job-1",
                        expected_head_sha=HEAD_SHA,
                        allowed_mcp_servers=bad_entry,  # type: ignore[arg-type]
                    )

    def test_negotiated_capabilities_cannot_grant_authority(self) -> None:
        for flag in (
            "grants_review_authority",
            "grants_merge_authority",
            "grants_execution_authority",
        ):
            with self.subTest(flag=flag), self.assertRaisesRegex(
                AcpConfigError, "never grant"
            ):
                NegotiatedCapabilities(
                    protocol_version=1,
                    agent_name="fake",
                    agent_version="1.0",
                    raw_capabilities={},
                    supported_required=(),
                    supported_optional=(),
                    absent_optional=(),
                    auth_methods=(),
                    supports_session_close=False,
                    **{flag: True},
                )

    def test_sdk_metadata_and_optional_schema_guard(self) -> None:
        import importlib.metadata

        info = acp_sdk_info()
        self.assertEqual(info["package"], ACP_SDK_PACKAGE)
        self.assertEqual(info["extra"], ACP_SDK_EXTRA)
        self.assertEqual(info["requirement"], ACP_SDK_REQUIREMENT)

        # Unrelated `acp` module on sys.path must NOT count as installed without distribution metadata.
        with (
            mock.patch(
                "importlib.metadata.version",
                side_effect=importlib.metadata.PackageNotFoundError(ACP_SDK_PACKAGE),
            ),
            mock.patch("importlib.util.find_spec", return_value=object()),
        ):
            uninstalled = acp_sdk_info()
            self.assertFalse(uninstalled["installed"])
            self.assertEqual(uninstalled["version"], "")
            self.assertFalse(validate_with_sdk_schema("InitializeRequest", {}, require_sdk=False))
            with self.assertRaisesRegex(AcpConfigError, r"code-mower\[acp\]"):
                validate_with_sdk_schema("InitializeRequest", {}, require_sdk=True)

        # Installed distribution with broken/missing acp.schema returns False when optional and raises when required.
        for import_err in (ImportError("no schema"), AttributeError("missing attr")):
            with self.subTest(err=type(import_err).__name__):
                with (
                    mock.patch("importlib.metadata.version", return_value="1.2.3"),
                    mock.patch("importlib.util.find_spec", return_value=object()),
                    mock.patch("importlib.import_module", side_effect=import_err),
                ):
                    installed = acp_sdk_info()
                    self.assertTrue(installed["installed"])
                    self.assertEqual(installed["version"], "1.2.3")
                    self.assertFalse(
                        validate_with_sdk_schema("InitializeRequest", {}, require_sdk=False)
                    )
                    with self.assertRaisesRegex(AcpConfigError, r"acp\.schema"):
                        validate_with_sdk_schema("InitializeRequest", {}, require_sdk=True)

    def test_pyproject_preserves_minimal_base_deps_and_pins_acp_extra(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(
            pyproject["project"]["dependencies"],
            ["PyYAML>=6.0", "packaging>=23.2"],
        )
        self.assertEqual(
            pyproject["project"]["optional-dependencies"]["acp"],
            [ACP_SDK_REQUIREMENT],
        )

    def test_limits_reject_non_finite_and_invalid_timeouts(self) -> None:
        for field_name in (
            "startup_timeout_s",
            "run_timeout_s",
            "cancel_timeout_s",
            "kill_grace_s",
        ):
            for bad_value in (float("inf"), float("-inf"), float("nan"), True, 0, -1.0):
                with self.subTest(field=field_name, value=bad_value):
                    with self.assertRaisesRegex(AcpConfigError, "finite positive"):
                        AcpClientLimits(**{field_name: bad_value})  # type: ignore[arg-type]


class AcpClientContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()

    def _binding(self, role: str = "reviewer", **kwargs) -> AcpRunBinding:
        return AcpRunBinding(
            checkout_path=kwargs.pop("checkout_path", self.checkout),
            role=role,
            job_id=kwargs.pop("job_id", "job-acp-1115"),
            expected_head_sha=kwargs.pop("expected_head_sha", HEAD_SHA),
            **kwargs,
        )

    async def test_valid_stream_negotiation_optional_capabilities_and_session_close(self) -> None:
        transcript = self.root / "valid.json"
        descriptor = _make_descriptor(
            "valid",
            transcript=transcript,
            required_capabilities=("prompt.embedded_context",),
            optional_capabilities=("prompt.image", "mcp.http", "session.close"),
        )
        seen_updates: list[str] = []

        client = AcpClient(descriptor, self._binding("reviewer"))
        result = await client.run_once(
            "Audit HEAD changes",
            on_update=lambda ev: seen_updates.append(ev.kind),
        )

        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.output_text, "Hello from ACP v1")
        self.assertIsNone(result.verdict)
        self.assertEqual(seen_updates, ["plan", "agent_message_chunk", "agent_message_chunk"])
        self.assertEqual(result.negotiated.protocol_version, ACP_PROTOCOL_VERSION)
        self.assertEqual(result.negotiated.supported_required, ("prompt.embedded_context",))
        self.assertEqual(result.negotiated.supported_optional, ("prompt.image", "session.close"))
        self.assertEqual(result.negotiated.absent_optional, ("mcp.http",))
        self.assertFalse(result.negotiated.grants_review_authority)
        self.assertFalse(result.negotiated.grants_merge_authority)
        self.assertFalse(result.negotiated.grants_execution_authority)
        self.assertEqual(result.provenance["transport"], "acp_stdio")
        self.assertEqual(result.provenance["agent_name"], "fake-acp-agent")
        self.assertEqual(result.provenance["model_id"], "offline-fixture-model")
        self.assertEqual(result.binding_summary["expected_head_sha"], HEAD_SHA)

        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertEqual(
            recorded["methods"],
            ["initialize", "session/new", "session/prompt", "session/close"],
        )
        self.assertEqual(recorded["closed_sessions"], [result.session_id])

    def test_sync_convenience_runner(self) -> None:
        descriptor = _make_descriptor("valid")
        result = run_acp_prompt(descriptor, self._binding("reviewer"), "Sync review prompt")
        self.assertEqual(result.output_text, "Hello from ACP v1")
        self.assertIsNone(result.verdict)

    def test_run_acp_prompt_does_not_hang_on_blocking_sync_on_update(self) -> None:
        release = threading.Event()
        entered = threading.Event()

        def _blocking_sync(_ev) -> None:
            entered.set()
            release.wait(timeout=10.0)

        limits = AcpClientLimits(run_timeout_s=0.2, cancel_timeout_s=0.2, kill_grace_s=0.15)
        started = time.monotonic()
        try:
            with self.assertRaises(AcpTimeoutError) as ctx:
                run_acp_prompt(
                    _make_descriptor("valid"),
                    self._binding("builder"),
                    "Sync blocking callback",
                    limits=limits,
                    on_update=_blocking_sync,
                )
            elapsed = time.monotonic() - started
            self.assertTrue(entered.is_set())
            self.assertLess(elapsed, 2.5)
            self.assertEqual(ctx.exception.stage, "prompt")
            self.assertTrue(ctx.exception.detail.get("tainted"))
            self.assertTrue(ctx.exception.detail.get("teardown_timed_out"))
            self.assertTrue(ctx.exception.reconciliation_required)
        finally:
            release.set()

    async def test_unsupported_protocol_versions_fail_closed(self) -> None:
        for mode in (
            "unsupported_version_int",
            "unsupported_version_bool",
            "unsupported_version_str",
        ):
            with self.subTest(mode=mode):
                client = AcpClient(_make_descriptor(mode), self._binding("reviewer"))
                with self.assertRaises(AcpUnsupportedVersionError) as ctx:
                    await client.run_once("hi")
                self.assertIsNone(ctx.exception.to_runtime_record()["verdict"])

    async def test_missing_required_capability_fails_with_clear_explanation(self) -> None:
        descriptor = _make_descriptor(
            "missing_required_cap",
            required_capabilities=("prompt.embedded_context", "mcp.http", "prompt.image"),
            optional_capabilities=("session.close",),
        )
        client = AcpClient(descriptor, self._binding("reviewer"))
        with self.assertRaises(AcpUnsupportedCapabilityError) as ctx:
            await client.run_once("hi")
        self.assertEqual(ctx.exception.missing_capabilities, ("mcp.http", "prompt.image"))
        self.assertIn("mcp.http", str(ctx.exception))
        self.assertIn("prompt.image", str(ctx.exception))
        self.assertIsNone(ctx.exception.to_runtime_record()["verdict"])

    async def test_boolean_capabilities_reject_mapping_and_non_bool_values(self) -> None:
        malformed_caps = {
            "loadSession": {},
            "promptCapabilities": {"image": {}, "audio": 1, "embeddedContext": "true"},
            "mcpCapabilities": {"http": {}, "sse": {}},
            "fs": {"readTextFile": {}, "writeTextFile": {}},
            "terminal": {},
            "sessionCapabilities": {
                "close": {},
                "fork": {},
                "list": True,
                "resume": {"enabled": False},
            },
        }
        for bool_cap in (
            "loadSession",
            "load_session",
            "prompt.image",
            "promptCapabilities.image",
            "prompt.audio",
            "prompt.embedded_context",
            "promptCapabilities.embeddedContext",
            "mcp.http",
            "mcp.sse",
            "fs.readTextFile",
            "fs.read_text_file",
            "fs.writeTextFile",
            "terminal",
        ):
            with self.subTest(bool_cap=bool_cap):
                self.assertFalse(capability_is_supported(malformed_caps, bool_cap))

        # Declared object-valued session capabilities accept mappings and reject booleans/disabled objects.
        self.assertTrue(capability_is_supported(malformed_caps, "session.close"))
        self.assertTrue(capability_is_supported(malformed_caps, "session.fork"))
        self.assertFalse(capability_is_supported(malformed_caps, "session.list"))
        self.assertFalse(capability_is_supported(malformed_caps, "session.resume"))

        # End-to-end negotiation must fail closed when agent sends mappings for boolean capabilities.
        descriptor_fail = _make_descriptor(
            "malformed_boolean_caps",
            required_capabilities=("loadSession", "prompt.image"),
            optional_capabilities=("session.fork",),
        )
        client_fail = AcpClient(descriptor_fail, self._binding("reviewer"))
        with self.assertRaises(AcpUnsupportedCapabilityError) as ctx:
            await client_fail.run_once("hi")
        self.assertEqual(ctx.exception.missing_capabilities, ("loadSession", "prompt.image"))

        # Object-valued session capabilities still succeed end-to-end.
        descriptor_ok = _make_descriptor(
            "malformed_boolean_caps",
            required_capabilities=("session.close", "session.fork"),
            optional_capabilities=("loadSession", "prompt.image"),
        )
        client_ok = AcpClient(descriptor_ok, self._binding("reviewer"))
        result = await client_ok.run_once("hi")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.negotiated.absent_optional, ("loadSession", "prompt.image"))
        self.assertTrue(result.negotiated.supports_session_close)

    def test_malformed_dotted_capability_names_are_rejected(self) -> None:
        caps = {
            "loadSession": True,
            "promptCapabilities": {"image": True},
            "sessionCapabilities": {"close": {}},
        }
        malformed_names = (
            "",
            "   ",
            ".",
            "..",
            ".loadSession",
            "..loadSession",
            "promptCapabilities..image",
            "promptCapabilities.image.",
            "promptCapabilities. image",
            "prompt.",
        )
        for bad in malformed_names:
            with self.subTest(bad=bad):
                self.assertFalse(capability_is_supported(caps, bad))
                with self.assertRaises(AcpConfigError):
                    AcpAgentDescriptor(
                        agent_id="bad-cap",
                        argv=(sys.executable, "-V"),
                        required_capabilities=(bad,),
                    )
                with self.assertRaises(AcpConfigError):
                    AcpAgentDescriptor(
                        agent_id="bad-opt-cap",
                        argv=(sys.executable, "-V"),
                        optional_capabilities=(bad,),
                    )

    async def test_interleaved_updates_and_permission_approve_non_blocking(self) -> None:
        transcript = self.root / "perm_approve.json"
        descriptor = _make_descriptor("interleaved_permission", transcript=transcript)
        timeline: list[str] = []
        during_seen = asyncio.Event()

        async def _on_update(ev) -> None:
            text = (ev.payload.get("content") or {}).get("text", "")
            timeline.append(f"update:{text}")
            if "during-perm" in text:
                during_seen.set()

        base_policy = build_role_permission_policy(
            allowed_tool_kinds_for_builder=frozenset({"edit"}),
        )

        async def _slow_policy(req: AcpPermissionRequest) -> AcpPermissionDecision:
            timeline.append("policy:start")
            # Wait for the agent's second update to arrive BEFORE returning the
            # permission decision — proves the reader loop is not blocked!
            await asyncio.wait_for(during_seen.wait(), timeout=2.0)
            timeline.append("policy:decided")
            decision = base_policy(req)
            assert isinstance(decision, AcpPermissionDecision)
            return decision

        client = AcpClient(
            descriptor,
            self._binding("builder"),
            permission_policy=_slow_policy,
        )
        result = await client.run_once("Apply fix", on_update=_on_update)
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.output_text, "before-perm|during-perm|after-perm:allow-once")
        self.assertIn("update:during-perm|", timeline)
        self.assertLess(timeline.index("update:during-perm|"), timeline.index("policy:decided"))
        self.assertEqual(result.permission_events[0]["action"], "approve")
        self.assertEqual(result.permission_events[0]["option_id"], "allow-once")

    async def test_interleaved_permission_deny_on_reviewer(self) -> None:
        transcript = self.root / "perm_deny.json"
        descriptor = _make_descriptor("interleaved_permission", transcript=transcript)
        client = AcpClient(
            descriptor,
            self._binding("reviewer"),
            permission_policy=reviewer_deny_all_policy,
        )
        result = await client.run_once("Review diff")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.output_text, "before-perm|during-perm|after-perm:reject-once")
        self.assertEqual(result.permission_events[0]["action"], "deny")
        self.assertEqual(result.permission_events[0]["option_id"], "reject-once")

    async def test_default_permission_policy_pauses_for_owner_never_auto_approves(self) -> None:
        transcript = self.root / "perm_pause.json"
        descriptor = _make_descriptor("interleaved_permission", transcript=transcript)
        client = AcpClient(descriptor, self._binding("reviewer"))
        with self.assertRaises(AcpPermissionPausedError) as ctx:
            await client.run_once("Review diff")
        self.assertEqual(ctx.exception.tool_call.get("toolCallId"), "tc-1")
        self.assertIsNone(ctx.exception.to_runtime_record()["verdict"])
        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertEqual(
            recorded["permission_responses"][0]["result"]["outcome"]["outcome"],
            "cancelled",
        )

    async def test_invalid_approve_option_id_fails_closed(self) -> None:
        transcript = self.root / "perm_invalid_opt.json"
        descriptor = _make_descriptor("interleaved_permission", transcript=transcript)
        client = AcpClient(
            descriptor,
            self._binding("builder"),
            permission_policy=lambda _req: AcpPermissionDecision.approve("fabricated-option"),
        )
        with self.assertRaises(AcpPermissionPausedError):
            await client.run_once("Apply fix")
        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertEqual(
            recorded["permission_responses"][0]["result"]["outcome"]["outcome"],
            "cancelled",
        )

    async def test_unsolicited_fs_and_terminal_callbacks_are_rejected(self) -> None:
        transcript = self.root / "unsolicited.json"
        descriptor = _make_descriptor("unsolicited_fs_and_terminal", transcript=transcript)
        client = AcpClient(descriptor, self._binding("reviewer"))
        result = await client.run_once("Review diff")
        self.assertEqual(result.output_text, "handled-unauthorized")
        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertEqual(len(recorded["client_method_responses"]), 2)
        for resp in recorded["client_method_responses"]:
            self.assertIn("error", resp)
            self.assertEqual(resp["error"]["code"], -32601)
            self.assertIn("not authorized by Code Mower execution layer", resp["error"]["message"])

    async def test_explicit_execution_layer_handler_is_scoped_to_registered_method(self) -> None:
        transcript = self.root / "scoped_handler.json"
        descriptor = _make_descriptor("unsolicited_fs_and_terminal", transcript=transcript)
        client = AcpClient(
            descriptor,
            self._binding("builder"),
            client_handlers={"fs/write_text_file": lambda _params: {"written": True}},
        )
        result = await client.run_once("Build diff")
        self.assertEqual(result.output_text, "handled-unauthorized")
        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertEqual(recorded["client_method_responses"][0]["result"], {"written": True})
        self.assertEqual(recorded["client_method_responses"][1]["error"]["code"], -32601)

    async def test_run_timeout_allows_cooperative_quiescence_without_forced_kill(self) -> None:
        limits = AcpClientLimits(run_timeout_s=0.15, cancel_timeout_s=2.0, kill_grace_s=0.2)
        client = AcpClient(
            _make_descriptor("cancel_quiesce"),
            self._binding("reviewer"),
            limits=limits,
        )
        with self.assertRaises(AcpTimeoutError) as ctx:
            await client.run_once("slow review")
        self.assertEqual(ctx.exception.stage, "prompt")
        self.assertTrue(ctx.exception.detail["quiesced"])
        self.assertFalse(ctx.exception.detail["forced_kill"])

    async def test_caller_owned_isolated_home_is_preserved_after_close(self) -> None:
        custom_home = self.root / "caller-home"
        custom_home.mkdir()
        transcript = self.root / "custom_home.json"
        client = AcpClient(
            _make_descriptor("valid", transcript=transcript),
            self._binding("reviewer", isolated_home=custom_home),
        )
        result = await client.run_once("Review diff")
        self.assertEqual(result.stop_reason, "end_turn")
        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertEqual(Path(recorded["env_subset"]["HOME"]), custom_home.resolve())
        self.assertTrue(custom_home.is_dir())

    async def test_request_and_cancel_stdin_drain_timeouts_terminate_hung_process(self) -> None:
        limits = AcpClientLimits(
            startup_timeout_s=0.3,
            run_timeout_s=0.25,
            cancel_timeout_s=0.15,
            kill_grace_s=0.2,
        )
        client = AcpClient(
            _make_descriptor("valid"),
            self._binding("builder"),
            limits=limits,
        )
        await client.start()
        session_id = await client.new_session()
        assert client._transport is not None
        assert client._transport._proc is not None
        assert client._transport._proc.stdin is not None
        pid = client.pid
        assert pid is not None

        async def _wedged_drain() -> None:
            await asyncio.sleep(30.0)

        try:
            with mock.patch.object(
                client._transport._proc.stdin, "drain", side_effect=_wedged_drain
            ):
                # Direct request write timeout must fail within timeout_s instead of hanging.
                with self.assertRaises(AcpTimeoutError) as req_ctx:
                    await client._transport.send_request(
                        "session/new",
                        {"cwd": str(self.checkout), "mcpServers": []},
                        timeout_s=0.15,
                        stage="session_new",
                    )
                self.assertEqual(req_ctx.exception.stage, "session_new")

                # Prompt + cancel on wedged stdin must time out and force-kill the child.
                with self.assertRaises(AcpTimeoutError) as prompt_ctx:
                    await client.prompt(session_id, "build with wedged stdin")
                self.assertEqual(prompt_ctx.exception.stage, "prompt")
                self.assertTrue(prompt_ctx.exception.uncertain_mutation)
                self.assertTrue(prompt_ctx.exception.reconciliation_required)
        finally:
            await client.close()

        self.assertFalse(_pid_is_alive(pid))

    async def test_update_consumer_draining_is_bounded_by_run_deadline(self) -> None:
        limits = AcpClientLimits(run_timeout_s=0.25, cancel_timeout_s=0.2, kill_grace_s=0.2)
        client = AcpClient(
            _make_descriptor("flood_updates", update_count=10),
            self._binding("builder"),
            limits=limits,
        )

        async def _very_slow_consumer(_ev) -> None:
            await asyncio.sleep(0.5)

        with self.assertRaises(AcpTimeoutError) as ctx:
            await client.run_once("slow consumer", on_update=_very_slow_consumer)
        self.assertEqual(ctx.exception.stage, "prompt")
        self.assertEqual(ctx.exception.detail.get("phase"), "update_consumer")
        self.assertTrue(ctx.exception.detail.get("quiesced"))
        self.assertFalse(ctx.exception.detail.get("forced_kill"))
        self.assertTrue(ctx.exception.uncertain_mutation)
        self.assertTrue(ctx.exception.reconciliation_required)
        assert client.pid is not None
        self.assertFalse(_pid_is_alive(client.pid))

    async def test_update_drain_timeout_preserves_quiescence_and_session_reuse_for_reviewer(
        self,
    ) -> None:
        limits = AcpClientLimits(run_timeout_s=0.2, cancel_timeout_s=0.5, kill_grace_s=0.2)
        client = AcpClient(
            _make_descriptor("valid"),
            self._binding("reviewer"),
            limits=limits,
        )
        await client.start()
        session_id = await client.new_session()
        pid = client.pid
        assert pid is not None

        async def _slow_async_consumer(_ev) -> None:
            await asyncio.sleep(2.0)

        try:
            with self.assertRaises(AcpTimeoutError) as ctx:
                await client.prompt(
                    session_id,
                    "first slow drain",
                    on_update=_slow_async_consumer,
                )
            self.assertEqual(ctx.exception.stage, "prompt")
            self.assertEqual(ctx.exception.detail.get("phase"), "update_consumer")
            self.assertTrue(ctx.exception.detail.get("quiesced"))
            self.assertFalse(ctx.exception.detail.get("forced_kill"))
            self.assertFalse(ctx.exception.uncertain_mutation)
            self.assertFalse(ctx.exception.reconciliation_required)
            # Agent process remains healthy and the session can be reused immediately.
            self.assertTrue(_pid_is_alive(pid))
            followup = await client.prompt(session_id, "healthy follow-up")
            self.assertEqual(followup.stop_reason, "end_turn")
            self.assertEqual(followup.output_text, "Hello from ACP v1")
        finally:
            await client.close()

    async def test_update_consumer_failure_during_active_prompt_cancels_immediately(
        self,
    ) -> None:
        for role, expected_uncertain in (("reviewer", False), ("builder", True)):
            with self.subTest(role=role):
                limits = AcpClientLimits(run_timeout_s=8.0, cancel_timeout_s=2.0, kill_grace_s=0.2)
                client = AcpClient(
                    _make_descriptor("cancel_quiesce"),
                    self._binding(role),
                    limits=limits,
                )

                async def _failing_consumer(_ev) -> None:
                    raise RuntimeError("consumer exploded mid-prompt")

                started = time.monotonic()
                with self.assertRaises(AcpTransportError) as ctx:
                    await client.run_once("long prompt", on_update=_failing_consumer)
                elapsed = time.monotonic() - started
                # Must cancel and return immediately rather than waiting for the 8s run_timeout_s.
                self.assertLess(elapsed, 2.5)
                self.assertEqual(ctx.exception.code, "acp_update_consumer_failed")
                self.assertIn("consumer exploded mid-prompt", str(ctx.exception))
                self.assertTrue(ctx.exception.detail.get("quiesced"))
                self.assertFalse(ctx.exception.detail.get("forced_kill"))
                self.assertEqual(ctx.exception.uncertain_mutation, expected_uncertain)
                self.assertEqual(ctx.exception.reconciliation_required, expected_uncertain)

    async def test_cancel_and_quiesce_rejects_malformed_prompt_response_and_force_kills(
        self,
    ) -> None:
        limits = AcpClientLimits(run_timeout_s=5.0, cancel_timeout_s=1.0, kill_grace_s=0.2)
        client = AcpClient(
            _make_descriptor("cancel_malformed_response"),
            self._binding("reviewer"),
            limits=limits,
        )
        await client.start()
        session_id = await client.new_session()
        pid = client.pid
        assert pid is not None
        cancel_event = asyncio.Event()

        async def _trigger_cancel_on_update(_ev) -> None:
            cancel_event.set()

        try:
            with self.assertRaises(AcpCancelledError) as ctx:
                await client.prompt(
                    session_id,
                    "cancel malformed",
                    on_update=_trigger_cancel_on_update,
                    cancel_event=cancel_event,
                )
            self.assertFalse(ctx.exception.quiesced)
            self.assertTrue(ctx.exception.forced_kill)
            self.assertTrue(ctx.exception.uncertain_mutation)
            self.assertTrue(ctx.exception.reconciliation_required)
            self.assertFalse(_pid_is_alive(pid))
        finally:
            await client.close()

        # Also validate already-done rpc_task payloads in _cancel_and_quiesce.
        client_done = AcpClient(
            _make_descriptor("valid"),
            self._binding("reviewer"),
            limits=limits,
        )
        await client_done.start()
        done_session = await client_done.new_session()
        done_pid = client_done.pid
        assert done_pid is not None
        try:
            bad_done_task = asyncio.create_task(asyncio.sleep(0, result="not-a-dict"))
            await bad_done_task
            quiesced, forced_kill = await client_done._cancel_and_quiesce(
                done_session,
                bad_done_task,
            )
            self.assertFalse(quiesced)
            self.assertTrue(forced_kill)
            self.assertFalse(_pid_is_alive(done_pid))
        finally:
            await client_done.close()

    async def test_interrupted_builder_prompts_mark_reconciliation_preserving_error_type(
        self,
    ) -> None:
        # 1) Mid-prompt disconnect preserves AcpTransportError and flags reconciliation.
        client_disc = AcpClient(
            _make_descriptor("disconnect_mid_prompt"),
            self._binding("builder"),
        )
        with self.assertRaises(AcpTransportError) as disc_ctx:
            await client_disc.run_once("edit repo")
        self.assertEqual(disc_ctx.exception.code, "acp_unexpected_disconnect")
        self.assertTrue(disc_ctx.exception.uncertain_mutation)
        self.assertTrue(disc_ctx.exception.reconciliation_required)
        self.assertTrue(disc_ctx.exception.to_runtime_record()["reconciliation_required"])

        # 2) Mid-prompt protocol error preserves AcpProtocolError and flags reconciliation.
        client_proto = AcpClient(
            _make_descriptor("malformed_mid_prompt"),
            self._binding("builder"),
        )
        with self.assertRaises(AcpProtocolError) as proto_ctx:
            await client_proto.run_once("edit repo")
        self.assertTrue(proto_ctx.exception.uncertain_mutation)
        self.assertTrue(proto_ctx.exception.reconciliation_required)

        # 3) Builder mid-prompt auth error preserves AcpAuthRequiredError and flags reconciliation.
        client_builder_auth = AcpClient(
            _make_descriptor("auth_required_prompt"),
            self._binding("builder"),
        )
        with self.assertRaises(AcpAuthRequiredError) as builder_auth_ctx:
            await client_builder_auth.run_once("edit repo")
        self.assertTrue(builder_auth_ctx.exception.uncertain_mutation)
        self.assertTrue(builder_auth_ctx.exception.reconciliation_required)
        self.assertEqual(len(builder_auth_ctx.exception.auth_methods), 1)

        # 4) Reviewer auth rejection with zero tool activity stays clean (no uncertain mutation).
        client_auth = AcpClient(
            _make_descriptor("auth_required_prompt"),
            self._binding("reviewer"),
        )
        with self.assertRaises(AcpAuthRequiredError) as auth_ctx:
            await client_auth.run_once("review repo")
        self.assertFalse(auth_ctx.exception.uncertain_mutation)
        self.assertFalse(auth_ctx.exception.reconciliation_required)

    async def test_pending_callback_capacity_is_strictly_bounded(self) -> None:
        transcript = self.root / "burst_callbacks.json"
        descriptor = _make_descriptor("burst_callbacks", transcript=transcript)
        limits = AcpClientLimits(
            max_concurrent_callbacks=1,
            max_pending_callbacks=2,
            run_timeout_s=10.0,
        )
        active = 0
        max_seen_pending = 0
        client = AcpClient(
            descriptor,
            self._binding("reviewer"),
            limits=limits,
        )

        async def _slow_deny(req: AcpPermissionRequest) -> AcpPermissionDecision:
            nonlocal active, max_seen_pending
            active += 1
            assert client._transport is not None
            max_seen_pending = max(max_seen_pending, len(client._transport._callback_tasks))
            try:
                await asyncio.sleep(0.15)
                return reviewer_deny_all_policy(req)
            finally:
                active -= 1

        client._permission_policy = _slow_deny
        result = await client.run_once("burst test")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.output_text, "burst-complete")
        self.assertLessEqual(max_seen_pending, 2)

        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        responses = recorded["permission_responses"]
        self.assertEqual(len(responses), 6)
        overflow_errors = [
            resp for resp in responses
            if isinstance(resp, dict)
            and isinstance(resp.get("error"), dict)
            and resp["error"].get("code") == -32001
        ]
        self.assertGreaterEqual(len(overflow_errors), 4)

    async def test_concurrent_prompts_on_same_client_are_rejected(self) -> None:
        client = AcpClient(
            _make_descriptor("cancel_quiesce"),
            self._binding("reviewer"),
            limits=AcpClientLimits(cancel_timeout_s=2.0),
        )
        await client.start()
        session_id = await client.new_session()
        cancel_event = asyncio.Event()
        first_task = asyncio.create_task(
            client.prompt(session_id, "first prompt", cancel_event=cancel_event)
        )
        try:
            await asyncio.sleep(0.05)
            with self.assertRaisesRegex(AcpProtocolError, "only one active prompt"):
                await client.prompt(session_id, "overlapping prompt")
            cancel_event.set()
            with self.assertRaises(AcpCancelledError) as cancel_ctx:
                await first_task
            self.assertTrue(cancel_ctx.exception.quiesced)
        finally:
            if not first_task.done():
                cancel_event.set()
                await asyncio.gather(first_task, return_exceptions=True)
            await client.close()

    async def test_concurrent_start_is_serialized_and_spawns_single_subprocess(self) -> None:
        import code_mower.acp.client as client_mod

        client = AcpClient(
            _make_descriptor("valid"),
            self._binding("reviewer"),
        )
        spawn_calls = 0
        env_calls = 0
        orig_exec = asyncio.create_subprocess_exec
        orig_prepare = client_mod.prepare_acp_environment

        async def _counting_exec(*args, **kwargs):
            nonlocal spawn_calls
            spawn_calls += 1
            return await orig_exec(*args, **kwargs)

        def _counting_prepare(*args, **kwargs):
            nonlocal env_calls
            env_calls += 1
            return orig_prepare(*args, **kwargs)

        try:
            with (
                mock.patch("asyncio.create_subprocess_exec", side_effect=_counting_exec),
                mock.patch.object(
                    client_mod, "prepare_acp_environment", side_effect=_counting_prepare
                ),
            ):
                neg_a, neg_b = await asyncio.gather(client.start(), client.start())
            self.assertEqual(spawn_calls, 1)
            self.assertEqual(env_calls, 1)
            self.assertEqual(neg_a, neg_b)
        finally:
            await client.close()

    async def test_unexpected_idle_stdout_eof_fails_subsequent_request_immediately(self) -> None:
        limits = AcpClientLimits(startup_timeout_s=5.0, kill_grace_s=0.2)
        client = AcpClient(
            _make_descriptor("close_stdout_after_initialize"),
            self._binding("reviewer"),
            limits=limits,
        )
        try:
            await client.start()
            # Give the reader loop a moment to observe stdout EOF while idle (no pending requests).
            assert client._transport is not None
            deadline = time.monotonic() + 2.0
            while client._transport.fatal_error is None and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            self.assertIsNotNone(client._transport.fatal_error)

            started = time.monotonic()
            with self.assertRaises(AcpTransportError) as ctx:
                await client.new_session()
            elapsed = time.monotonic() - started
            self.assertEqual(ctx.exception.code, "acp_unexpected_disconnect")
            self.assertLess(elapsed, 1.0)
        finally:
            await client.close()

    async def test_prompt_rejects_non_finite_timeout_override(self) -> None:
        client = AcpClient(_make_descriptor("valid"), self._binding("reviewer"))
        try:
            await client.start()
            session_id = await client.new_session()
            for bad_timeout in (float("inf"), float("-inf"), float("nan"), True, 0, -0.5):
                with self.subTest(timeout_s=bad_timeout):
                    with self.assertRaisesRegex(AcpConfigError, "finite positive"):
                        await client.prompt(
                            session_id,
                            "review",
                            timeout_s=bad_timeout,  # type: ignore[arg-type]
                        )
        finally:
            await client.close()

    async def test_start_on_closed_client_raises_instead_of_returning_cached_negotiation(
        self,
    ) -> None:
        client = AcpClient(_make_descriptor("valid"), self._binding("reviewer"))
        negotiated = await client.start()
        self.assertEqual(negotiated.protocol_version, ACP_PROTOCOL_VERSION)
        await client.close()
        with self.assertRaisesRegex(AcpTransportError, "already closed"):
            await client.start()

    async def test_cancel_and_quiesce_checks_done_task_outcome_before_declaring_quiescence(
        self,
    ) -> None:
        client = AcpClient(
            _make_descriptor("valid"),
            self._binding("reviewer"),
            limits=AcpClientLimits(cancel_timeout_s=1.0, kill_grace_s=0.2),
        )
        await client.start()
        session_id = await client.new_session()
        try:
            # 1) Already-failed rpc_task must NOT declare quiescence and must force-kill.
            async def _boom() -> dict[str, str]:
                raise AcpTransportError("boom")

            failed_task = asyncio.create_task(_boom())
            await asyncio.gather(failed_task, return_exceptions=True)
            assert client._transport is not None
            with mock.patch.object(
                client._transport, "force_kill_process_group", new_callable=mock.AsyncMock
            ) as kill_mock:
                quiesced, forced_kill = await client._cancel_and_quiesce(session_id, failed_task)
                self.assertFalse(quiesced)
                self.assertTrue(forced_kill)
                kill_mock.assert_awaited_once()

            # 2) Already-cancelled rpc_task must NOT declare quiescence and must force-kill.
            cancelled_task = asyncio.create_task(asyncio.sleep(10.0))
            cancelled_task.cancel()
            await asyncio.gather(cancelled_task, return_exceptions=True)
            with mock.patch.object(
                client._transport, "force_kill_process_group", new_callable=mock.AsyncMock
            ) as kill_mock:
                quiesced, forced_kill = await client._cancel_and_quiesce(
                    session_id, cancelled_task
                )
                self.assertFalse(quiesced)
                self.assertTrue(forced_kill)
                kill_mock.assert_awaited_once()

            # 3) Already-succeeded rpc_task declares quiescence cleanly without force-kill.
            async def _ok() -> dict[str, str]:
                return {"stopReason": "cancelled"}

            ok_task = asyncio.create_task(_ok())
            await ok_task
            with mock.patch.object(
                client._transport, "force_kill_process_group", new_callable=mock.AsyncMock
            ) as kill_mock:
                quiesced, forced_kill = await client._cancel_and_quiesce(session_id, ok_task)
                self.assertTrue(quiesced)
                self.assertFalse(forced_kill)
                kill_mock.assert_not_awaited()
        finally:
            await client.close()

    async def test_retained_updates_are_bounded_while_streaming_continues(self) -> None:
        with self.assertRaisesRegex(AcpConfigError, "max_retained_updates"):
            AcpClientLimits(max_retained_updates=0)

        limits = AcpClientLimits(
            max_update_queue=64,
            max_retained_updates=5,
            run_timeout_s=10.0,
        )
        streamed_count = 0

        def _on_update(_ev) -> None:
            nonlocal streamed_count
            streamed_count += 1

        client = AcpClient(
            _make_descriptor("flood_updates", update_count=20),
            self._binding("reviewer"),
            limits=limits,
        )
        result = await client.run_once("stream lots", on_update=_on_update)
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(streamed_count, 20)
        self.assertEqual(len(result.updates), 5)
        self.assertTrue(result.updates_truncated)
        self.assertEqual(result.dropped_retained_updates, 15)

    async def test_abandoned_updates_from_cancelled_turn_do_not_contaminate_next_prompt(
        self,
    ) -> None:
        client = AcpClient(
            _make_descriptor("cancel_with_burst_then_clean"),
            self._binding("reviewer"),
            limits=AcpClientLimits(cancel_timeout_s=2.0),
        )
        await client.start()
        session_id = await client.new_session()
        try:
            cancel_event = asyncio.Event()
            first_update_seen = asyncio.Event()

            async def _slow_first_turn(_ev) -> None:
                first_update_seen.set()
                await asyncio.sleep(5.0)

            async def _cancel_after_first() -> None:
                await asyncio.wait_for(first_update_seen.wait(), timeout=2.0)
                cancel_event.set()

            canceller = asyncio.create_task(_cancel_after_first())
            try:
                with self.assertRaises(AcpCancelledError) as ctx:
                    await client.prompt(
                        session_id,
                        "first cancelled turn",
                        on_update=_slow_first_turn,
                        cancel_event=cancel_event,
                    )
                self.assertTrue(ctx.exception.quiesced)
            finally:
                await canceller

            # Subsequent prompt on the same session must see ONLY its own fresh output.
            result = await client.prompt(session_id, "second clean turn")
            self.assertEqual(result.stop_reason, "end_turn")
            self.assertEqual(result.output_text, "fresh-turn")
            self.assertEqual(len(result.updates), 1)
        finally:
            await client.close()

    async def test_prompt_in_flight_guard_remains_held_until_cleanup_completes(self) -> None:
        client = AcpClient(
            _make_descriptor("cancel_quiesce"),
            self._binding("reviewer"),
            limits=AcpClientLimits(cancel_timeout_s=2.0),
        )
        await client.start()
        session_id = await client.new_session()
        try:
            cancel_event = asyncio.Event()
            seen_in_flight_during_cleanup: list[bool] = []
            rejected_during_cleanup: list[bool] = []
            update_started = asyncio.Event()

            async def _consumer_with_cleanup(_ev) -> None:
                update_started.set()
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    await asyncio.sleep(0.02)
                    seen_in_flight_during_cleanup.append(client._prompt_in_flight)
                    try:
                        await client.prompt(session_id, "overlapping during cleanup")
                    except AcpProtocolError:
                        rejected_during_cleanup.append(True)
                    raise

            async def _trigger_cancel() -> None:
                await asyncio.wait_for(update_started.wait(), timeout=2.0)
                cancel_event.set()

            canceller = asyncio.create_task(_trigger_cancel())
            try:
                with self.assertRaises(AcpCancelledError):
                    await client.prompt(
                        session_id,
                        "first turn",
                        on_update=_consumer_with_cleanup,
                        cancel_event=cancel_event,
                    )
            finally:
                await canceller

            self.assertEqual(seen_in_flight_during_cleanup, [True])
            self.assertEqual(rejected_during_cleanup, [True])
            self.assertFalse(client._prompt_in_flight)
        finally:
            await client.close()

    async def test_outstanding_callbacks_are_settled_before_releasing_prompt_guard(self) -> None:
        callback_started = asyncio.Event()
        in_flight_during_cb_cancel: list[bool] = []
        callback_cancelled = False

        async def _hanging_policy(_req: AcpPermissionRequest) -> AcpPermissionDecision:
            nonlocal callback_cancelled
            callback_started.set()
            try:
                await asyncio.sleep(10.0)
                return AcpPermissionDecision.deny()
            except asyncio.CancelledError:
                callback_cancelled = True
                await asyncio.sleep(0.02)
                in_flight_during_cb_cancel.append(client._prompt_in_flight)
                raise

        client = AcpClient(
            _make_descriptor("interleaved_permission"),
            self._binding("reviewer"),
            limits=AcpClientLimits(cancel_timeout_s=0.15, kill_grace_s=0.2),
            permission_policy=_hanging_policy,
        )
        await client.start()
        session_id = await client.new_session()
        cancel_event = asyncio.Event()
        try:
            async def _cancel_once_callback_starts() -> None:
                await asyncio.wait_for(callback_started.wait(), timeout=2.0)
                cancel_event.set()

            canceller = asyncio.create_task(_cancel_once_callback_starts())
            try:
                with self.assertRaises(AcpCancelledError):
                    await client.prompt(session_id, "review", cancel_event=cancel_event)
            finally:
                await canceller

            self.assertTrue(callback_cancelled)
            self.assertEqual(in_flight_during_cb_cancel, [True])
            assert client._transport is not None
            self.assertEqual(len(client._transport._callback_tasks), 0)
            self.assertFalse(client._prompt_in_flight)
            self.assertIsNone(client._active_turn)
        finally:
            await client.close()

    async def test_cancellation_is_honored_while_draining_streamed_updates(self) -> None:
        for role, expected_uncertain in (("reviewer", False), ("builder", True)):
            with self.subTest(role=role):
                limits = AcpClientLimits(run_timeout_s=10.0, cancel_timeout_s=1.0)
                client = AcpClient(
                    _make_descriptor("flood_updates", update_count=10),
                    self._binding(role),
                    limits=limits,
                )
                cancel_event = asyncio.Event()
                first_update_entered = asyncio.Event()

                async def _slow_drain(
                    _ev,
                    entered: asyncio.Event = first_update_entered,
                ) -> None:
                    entered.set()
                    await asyncio.sleep(2.0)

                async def _cancel_during_drain(
                    entered: asyncio.Event = first_update_entered,
                    evt: asyncio.Event = cancel_event,
                ) -> None:
                    await asyncio.wait_for(entered.wait(), timeout=2.0)
                    # Allow the fast RPC response to arrive so prompt() enters the drain phase.
                    await asyncio.sleep(0.1)
                    evt.set()

                canceller = asyncio.create_task(_cancel_during_drain())
                started = time.monotonic()
                try:
                    with self.assertRaises(AcpCancelledError) as ctx:
                        await client.run_once(
                            "drain cancel",
                            on_update=_slow_drain,
                            cancel_event=cancel_event,
                        )
                finally:
                    await canceller

                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 2.0)
                self.assertTrue(ctx.exception.quiesced)
                self.assertFalse(ctx.exception.forced_kill)
                self.assertEqual(ctx.exception.uncertain_mutation, expected_uncertain)
                self.assertEqual(ctx.exception.reconciliation_required, expected_uncertain)

    async def test_retained_permission_event_history_is_bounded(self) -> None:
        with self.assertRaisesRegex(AcpConfigError, "max_retained_permission_events"):
            AcpClientLimits(max_retained_permission_events=0)

        limits = AcpClientLimits(
            max_concurrent_callbacks=6,
            max_pending_callbacks=10,
            max_retained_permission_events=2,
            run_timeout_s=10.0,
        )
        client = AcpClient(
            _make_descriptor("burst_callbacks"),
            self._binding("reviewer"),
            limits=limits,
            permission_policy=reviewer_deny_all_policy,
        )
        result = await client.run_once("burst permissions")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(len(result.permission_events), 2)
        self.assertTrue(result.permission_events_truncated)
        self.assertEqual(result.dropped_permission_events, 4)

    async def test_teardown_timeout_taints_client_and_blocks_reuse(self) -> None:
        callback_started = asyncio.Event()
        release_callback = asyncio.Event()

        async def _uncooperative_policy(_req: AcpPermissionRequest) -> AcpPermissionDecision:
            callback_started.set()
            while not release_callback.is_set():
                try:
                    await release_callback.wait()
                except asyncio.CancelledError:
                    # Intentionally suppress cancellation to exercise bounded teardown timeout.
                    continue
            return AcpPermissionDecision.deny()

        client = AcpClient(
            _make_descriptor("interleaved_permission"),
            self._binding("builder"),
            limits=AcpClientLimits(cancel_timeout_s=0.15, kill_grace_s=0.15),
            permission_policy=_uncooperative_policy,
        )
        await client.start()
        session_id = await client.new_session()
        pid = client.pid
        assert pid is not None
        cancel_event = asyncio.Event()
        try:
            async def _trigger_cancel() -> None:
                await asyncio.wait_for(callback_started.wait(), timeout=2.0)
                cancel_event.set()

            canceller = asyncio.create_task(_trigger_cancel())
            started = time.monotonic()
            try:
                with self.assertRaises(AcpCancelledError):
                    await client.prompt(session_id, "build", cancel_event=cancel_event)
            finally:
                await canceller

            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 3.0)
            self.assertTrue(client._tainted)
            self.assertFalse(_pid_is_alive(pid))
            with self.assertRaises(AcpTransportError):
                await client.new_session()
            with self.assertRaises(AcpTransportError):
                await client.prompt(session_id, "reused")
            with self.assertRaises(AcpTransportError):
                await client.start()
        finally:
            release_callback.set()
            await asyncio.sleep(0.05)
            await client.close()

    async def test_foreign_session_permission_request_is_cancelled_without_invoking_policy(
        self,
    ) -> None:
        transcript = self.root / "foreign_perm.json"
        policy_calls = 0

        def _counting_policy(req: AcpPermissionRequest) -> AcpPermissionDecision:
            nonlocal policy_calls
            policy_calls += 1
            return reviewer_deny_all_policy(req)

        client = AcpClient(
            _make_descriptor("foreign_session_permission", transcript=transcript),
            self._binding("reviewer"),
            permission_policy=_counting_policy,
        )
        result = await client.run_once("review")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.output_text, "foreign-rejected")
        self.assertEqual(policy_calls, 0)
        self.assertEqual(result.permission_events, ())

        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertEqual(
            recorded["permission_responses"][0]["result"]["outcome"]["outcome"],
            "cancelled",
        )

    async def test_cancelled_update_consumer_fails_turn_with_reconciliation(self) -> None:
        for role, expected_uncertain in (("reviewer", False), ("builder", True)):
            with self.subTest(role=role):
                async def _raising_cancel(_ev) -> None:
                    raise asyncio.CancelledError()

                client = AcpClient(
                    _make_descriptor("flood_updates", update_count=5),
                    self._binding(role),
                )
                with self.assertRaises(AcpTransportError) as ctx:
                    await client.run_once("stream", on_update=_raising_cancel)
                self.assertEqual(ctx.exception.code, "acp_update_consumer_cancelled")
                self.assertEqual(ctx.exception.uncertain_mutation, expected_uncertain)
                self.assertEqual(ctx.exception.reconciliation_required, expected_uncertain)

    async def test_teardown_timeout_updates_propagating_cancel_error_reconciliation_flags(
        self,
    ) -> None:
        update_started = asyncio.Event()
        release_consumer = asyncio.Event()

        async def _uncooperative_consumer(_ev) -> None:
            update_started.set()
            while not release_consumer.is_set():
                try:
                    await release_consumer.wait()
                except asyncio.CancelledError:
                    continue

        # Reviewer cooperative cancel starts with quiesced=True, forced_kill=False,
        # reconciliation_required=False; teardown timeout must flip all of them!
        client = AcpClient(
            _make_descriptor("cancel_quiesce"),
            self._binding("reviewer"),
            limits=AcpClientLimits(cancel_timeout_s=0.15, kill_grace_s=0.15),
        )
        await client.start()
        session_id = await client.new_session()
        cancel_event = asyncio.Event()
        try:
            async def _trigger_cancel() -> None:
                await asyncio.wait_for(update_started.wait(), timeout=2.0)
                cancel_event.set()

            canceller = asyncio.create_task(_trigger_cancel())
            try:
                with self.assertRaises(AcpCancelledError) as ctx:
                    await client.prompt(
                        session_id,
                        "review",
                        on_update=_uncooperative_consumer,
                        cancel_event=cancel_event,
                    )
            finally:
                await canceller

            self.assertFalse(ctx.exception.quiesced)
            self.assertTrue(ctx.exception.forced_kill)
            self.assertTrue(ctx.exception.uncertain_mutation)
            self.assertTrue(ctx.exception.reconciliation_required)
            self.assertTrue(ctx.exception.detail.get("teardown_timed_out"))
            self.assertTrue(client._tainted)
        finally:
            release_consumer.set()
            await asyncio.sleep(0.05)
            await client.close()

    async def test_permission_pause_during_update_draining_raises_pause_error(self) -> None:
        async def _slow_update(_ev) -> None:
            await asyncio.sleep(0.25)

        async def _delayed_pause(_req: AcpPermissionRequest) -> AcpPermissionDecision:
            await asyncio.sleep(0.05)
            return AcpPermissionDecision.pause_for_owner("late pause during drain")

        client = AcpClient(
            _make_descriptor("async_permission_during_drain"),
            self._binding("reviewer"),
            limits=AcpClientLimits(run_timeout_s=5.0, cancel_timeout_s=1.0),
            permission_policy=_delayed_pause,
        )
        with self.assertRaises(AcpPermissionPausedError) as ctx:
            await client.run_once("review", on_update=_slow_update)
        self.assertEqual(ctx.exception.tool_call.get("toolCallId"), "tc-drain-pause")
        self.assertIn("late pause during drain", str(ctx.exception))

    async def test_unrelated_session_updates_are_filtered_before_enqueueing(self) -> None:
        limits = AcpClientLimits(
            max_update_queue=2,
            queue_overflow_policy="fail",
            run_timeout_s=5.0,
        )
        client = AcpClient(
            _make_descriptor("foreign_session_update_flood"),
            self._binding("reviewer"),
            limits=limits,
        )
        result = await client.run_once("review")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.output_text, "clean-active-update")
        self.assertEqual(len(result.updates), 1)
        self.assertEqual(result.dropped_updates, 0)

    async def test_non_posix_force_kill_escalates_without_sigkill_attribute(self) -> None:
        from types import SimpleNamespace
        from code_mower.acp import transport as transport_mod

        class _FakeProc:
            def __init__(self) -> None:
                self.pid = 4242
                self.returncode: int | None = None
                self.terminated = False
                self.killed = False

            def terminate(self) -> None:
                self.terminated = True

            def kill(self) -> None:
                self.killed = True
                self.returncode = -9

            async def wait(self) -> int:
                while self.returncode is None:
                    await asyncio.sleep(0.01)
                return self.returncode

        fake_proc = _FakeProc()
        transport = transport_mod.JsonRpcStdioTransport(
            argv=("fake",),
            cwd=self.checkout,
            env={},
            limits=AcpClientLimits(kill_grace_s=0.05),
            on_notification=lambda _m, _p: None,
            on_request=mock.AsyncMock(return_value={}),
        )
        transport._proc = fake_proc  # type: ignore[assignment]

        fake_signal = SimpleNamespace(SIGTERM=15)  # No SIGKILL attribute (Windows behavior)
        with (
            mock.patch.object(transport_mod.os, "name", "nt"),
            mock.patch.object(transport_mod, "signal", fake_signal),
        ):
            await transport.force_kill_process_group()

        self.assertTrue(fake_proc.terminated)
        self.assertTrue(fake_proc.killed)
        self.assertEqual(fake_proc.returncode, -9)

    async def test_prompt_rejects_unknown_or_closed_session_before_sending_rpc(self) -> None:
        transcript = self.root / "session_ownership.json"
        client = AcpClient(
            _make_descriptor("valid", transcript=transcript),
            self._binding("reviewer"),
        )
        await client.start()
        try:
            session_id = await client.new_session()
            with self.assertRaisesRegex(AcpProtocolError, "Unknown or closed ACP session_id"):
                await client.prompt("foreign-builder-session", "audit")
            await client.close_session(session_id)
            with self.assertRaisesRegex(AcpProtocolError, "Unknown or closed ACP session_id"):
                await client.prompt(session_id, "audit after close")
        finally:
            await client.close()

        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertNotIn("session/prompt", recorded["methods"])

    async def test_explicit_permission_deny_never_selects_allow_option(self) -> None:
        # 1) Deny naming an allow_once option falls back to reject_once.
        transcript_1 = self.root / "deny_allow_opt.json"
        client_1 = AcpClient(
            _make_descriptor("interleaved_permission", transcript=transcript_1),
            self._binding("reviewer"),
            permission_policy=lambda _req: AcpPermissionDecision.deny(option_id="allow-once"),
        )
        res_1 = await client_1.run_once("review")
        self.assertEqual(res_1.output_text, "before-perm|during-perm|after-perm:reject-once")
        rec_1 = json.loads(transcript_1.read_text(encoding="utf-8"))
        self.assertEqual(
            rec_1["permission_responses"][0]["result"]["outcome"],
            {"outcome": "selected", "optionId": "reject-once"},
        )

        # 2) Deny naming an allow_once option when NO reject option exists falls back to cancelled.
        transcript_2 = self.root / "deny_allow_only.json"
        client_2 = AcpClient(
            _make_descriptor("allow_only_permission", transcript=transcript_2),
            self._binding("reviewer"),
            permission_policy=lambda _req: AcpPermissionDecision.deny(option_id="allow-once"),
        )
        res_2 = await client_2.run_once("review")
        self.assertEqual(res_2.stop_reason, "end_turn")
        rec_2 = json.loads(transcript_2.read_text(encoding="utf-8"))
        self.assertEqual(
            rec_2["permission_responses"][0]["result"]["outcome"],
            {"outcome": "cancelled"},
        )

        # 3) Approve naming a reject_once option fails closed.
        transcript_3 = self.root / "approve_reject_opt.json"
        client_3 = AcpClient(
            _make_descriptor("interleaved_permission", transcript=transcript_3),
            self._binding("builder"),
            permission_policy=lambda _req: AcpPermissionDecision.approve("reject-once"),
        )
        with self.assertRaises(AcpPermissionPausedError):
            await client_3.run_once("build")
        rec_3 = json.loads(transcript_3.read_text(encoding="utf-8"))
        self.assertEqual(
            rec_3["permission_responses"][0]["result"]["outcome"],
            {"outcome": "cancelled"},
        )

    async def test_fatal_transport_error_during_update_draining_is_propagated(self) -> None:
        async def _slow_drain(_ev) -> None:
            await asyncio.sleep(0.05)

        client = AcpClient(
            _make_descriptor("malformed_after_prompt_response"),
            self._binding("builder"),
        )
        with self.assertRaises(AcpProtocolError) as ctx:
            await client.run_once("build", on_update=_slow_drain)
        self.assertTrue(ctx.exception.uncertain_mutation)
        self.assertTrue(ctx.exception.reconciliation_required)

    async def test_unrecognized_stop_reason_fails_closed(self) -> None:
        for role, expected_uncertain in (("reviewer", False), ("builder", True)):
            with self.subTest(role=role):
                client = AcpClient(
                    _make_descriptor("invalid_stop_reason"),
                    self._binding(role),
                )
                with self.assertRaisesRegex(AcpProtocolError, "unsupported stopReason") as ctx:
                    await client.run_once("work")
                self.assertEqual(ctx.exception.uncertain_mutation, expected_uncertain)
                self.assertEqual(ctx.exception.reconciliation_required, expected_uncertain)

    async def test_close_racing_with_start_kills_spawned_subprocess_and_cleans_home(
        self,
    ) -> None:
        orig_exec = asyncio.create_subprocess_exec
        spawned_pids: list[int] = []
        exec_entered = asyncio.Event()
        allow_return = asyncio.Event()

        async def _racing_exec(*args, **kwargs):
            proc = await orig_exec(*args, **kwargs)
            spawned_pids.append(proc.pid)
            exec_entered.set()
            await allow_return.wait()
            return proc

        client = AcpClient(_make_descriptor("valid"), self._binding("reviewer"))
        with mock.patch("asyncio.create_subprocess_exec", side_effect=_racing_exec):
            start_task = asyncio.create_task(client.start())
            await asyncio.wait_for(exec_entered.wait(), timeout=2.0)
            assert client._prepared_env is not None
            ephemeral_home = client._prepared_env.ephemeral_home_dir
            assert ephemeral_home is not None

            # Close runs concurrently while create_subprocess_exec has not returned yet.
            await client.close()
            allow_return.set()

            with self.assertRaisesRegex(AcpTransportError, "closed during startup"):
                await start_task

        self.assertEqual(len(spawned_pids), 1)
        deadline = time.monotonic() + 2.0
        while _pid_is_alive(spawned_pids[0]) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        self.assertFalse(_pid_is_alive(spawned_pids[0]))
        self.assertFalse(ephemeral_home.exists())

    async def test_agent_reported_cancelled_stop_reason_requires_reconciliation_for_builder(
        self,
    ) -> None:
        builder_client = AcpClient(
            _make_descriptor("agent_self_cancelled"),
            self._binding("builder"),
        )
        with self.assertRaises(AcpCancelledError) as ctx:
            await builder_client.run_once("apply edit")
        self.assertTrue(ctx.exception.quiesced)
        self.assertFalse(ctx.exception.forced_kill)
        self.assertTrue(ctx.exception.uncertain_mutation)
        self.assertTrue(ctx.exception.reconciliation_required)
        self.assertEqual(ctx.exception.stop_reason, "cancelled")

        reviewer_client = AcpClient(
            _make_descriptor("agent_self_cancelled"),
            self._binding("reviewer"),
        )
        result = await reviewer_client.run_once("read-only review")
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertIsNone(result.verdict)

    async def test_preset_cancel_event_stops_before_dispatching_prompt(self) -> None:
        transcript = self.root / "preset_cancel.json"
        client = AcpClient(
            _make_descriptor("valid", transcript=transcript),
            self._binding("builder"),
        )
        await client.start()
        try:
            session_id = await client.new_session()
            cancel_event = asyncio.Event()
            cancel_event.set()
            with self.assertRaises(AcpCancelledError) as ctx:
                await client.prompt(session_id, "build", cancel_event=cancel_event)
            self.assertTrue(ctx.exception.quiesced)
            self.assertFalse(ctx.exception.forced_kill)
            self.assertFalse(ctx.exception.uncertain_mutation)
            self.assertFalse(ctx.exception.reconciliation_required)
        finally:
            await client.close()

        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertNotIn("session/prompt", recorded["methods"])

    async def test_caller_cancel_during_teardown_clears_guards_and_preserves_reconciliation(
        self,
    ) -> None:
        client = AcpClient(
            _make_descriptor("valid"),
            self._binding("builder"),
            limits=AcpClientLimits(cancel_timeout_s=2.0, kill_grace_s=0.15),
        )
        await client.start()
        session_id = await client.new_session()
        pid = client.pid
        assert pid is not None
        assert client._transport is not None
        teardown_entered = asyncio.Event()

        async def _slow_callback_teardown(*, timeout_s: float | None = None) -> bool:
            teardown_entered.set()
            await asyncio.sleep(5.0)
            return True

        try:
            with mock.patch.object(
                client._transport,
                "cancel_inflight_callbacks",
                side_effect=_slow_callback_teardown,
            ):
                prompt_task = asyncio.create_task(client.prompt(session_id, "build"))
                await asyncio.wait_for(teardown_entered.wait(), timeout=2.0)
                prompt_task.cancel()
                with self.assertRaises(AcpCancelledError) as ctx:
                    await prompt_task

            self.assertFalse(ctx.exception.quiesced)
            self.assertTrue(ctx.exception.forced_kill)
            self.assertTrue(ctx.exception.uncertain_mutation)
            self.assertTrue(ctx.exception.reconciliation_required)
            self.assertIsNone(client._active_turn)
            self.assertFalse(client._prompt_in_flight)
            self.assertTrue(client._tainted)
            deadline = time.monotonic() + 2.0
            while _pid_is_alive(pid) and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            self.assertFalse(_pid_is_alive(pid))
        finally:
            await client.close()

    async def test_opaque_session_id_is_preserved_verbatim_and_whitespace_only_rejected(
        self,
    ) -> None:
        transcript = self.root / "opaque_sid.json"
        client = AcpClient(
            _make_descriptor("opaque_session_id", transcript=transcript),
            self._binding("reviewer"),
        )
        result = await client.run_once("review")
        self.assertTrue(result.session_id.startswith("  sess/opaque:"))
        self.assertTrue(result.session_id.endswith("  "))
        self.assertEqual(result.output_text, "Hello from ACP v1")
        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        self.assertEqual(recorded["closed_sessions"], [result.session_id])

        bad_client = AcpClient(
            _make_descriptor("whitespace_session_id"),
            self._binding("reviewer"),
        )
        with self.assertRaisesRegex(AcpProtocolError, "missing non-empty sessionId"):
            await bad_client.run_once("review")

    async def test_cancellation_during_cleanup_resources_still_kills_process_and_cleans_home(
        self,
    ) -> None:
        client = AcpClient(_make_descriptor("valid"), self._binding("reviewer"))
        await client.start()
        assert client._prepared_env is not None
        ephemeral_home = client._prepared_env.ephemeral_home_dir
        assert ephemeral_home is not None and ephemeral_home.is_dir()
        pid = client.pid
        assert pid is not None
        assert client._transport is not None
        close_entered = asyncio.Event()

        async def _slow_transport_close() -> None:
            close_entered.set()
            await asyncio.sleep(5.0)

        with mock.patch.object(
            client._transport,
            "close",
            side_effect=_slow_transport_close,
        ):
            close_task = asyncio.create_task(client.close())
            await asyncio.wait_for(close_entered.wait(), timeout=2.0)
            close_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await close_task

        self.assertFalse(ephemeral_home.exists())
        deadline = time.monotonic() + 2.0
        while _pid_is_alive(pid) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        self.assertFalse(_pid_is_alive(pid))

    async def test_update_consumer_exits_immediately_without_polling_delay(self) -> None:
        client = AcpClient(_make_descriptor("valid"), self._binding("reviewer"))
        await client.start()
        try:
            session_id = await client.new_session()
            assert client._transport is not None
            orig_wait_for = asyncio.wait_for
            wait_for_timeouts: list[float | None] = []

            async def _tracking_wait_for(aw, timeout):
                wait_for_timeouts.append(timeout)
                return await orig_wait_for(aw, timeout)

            with (
                mock.patch.object(
                    client._transport,
                    "send_request",
                    new_callable=mock.AsyncMock,
                    return_value={"stopReason": "end_turn"},
                ),
                mock.patch("asyncio.wait_for", side_effect=_tracking_wait_for),
            ):
                result = await client.prompt(session_id, "instant turn")
            self.assertEqual(result.stop_reason, "end_turn")
            # No polling timeout (e.g. 0.05s) should ever be scheduled by _consume_updates().
            self.assertEqual(wait_for_timeouts, [])
        finally:
            await client.close()

    async def test_jsonrpc_response_with_both_result_and_error_or_null_error_fails_closed(
        self,
    ) -> None:
        for mode in (
            "both_result_and_error",
            "null_error_only",
            "error_missing_code",
            "error_bool_code",
            "error_non_str_message",
        ):
            with self.subTest(mode=mode):
                client = AcpClient(_make_descriptor(mode), self._binding("reviewer"))
                with self.assertRaises(AcpProtocolError):
                    await client.run_once("review")

    async def test_unserializable_frames_raise_protocol_error_and_callback_returns_rpc_error(
        self,
    ) -> None:
        # 1) Unserializable prompt payload (object / NaN) raises AcpProtocolError, not TypeError.
        client_req = AcpClient(_make_descriptor("valid"), self._binding("reviewer"))
        await client_req.start()
        try:
            session_id = await client_req.new_session()
            for bad_block in (
                [{"type": "text", "text": object()}],
                [{"type": "text", "text": float("nan")}],
                [{"type": "text", "text": "unpaired surrogate \ud800"}],
            ):
                with self.subTest(bad_block=bad_block):
                    with self.assertRaisesRegex(AcpProtocolError, "Failed to serialize"):
                        await client_req.prompt(session_id, bad_block)  # type: ignore[arg-type]
        finally:
            await client_req.close()

        # 2) Unserializable client-handler callback result (including unpaired surrogate)
        # sends JSON-RPC -32603 instead of hanging.
        for label, bad_result in (
            ("object_and_nan", {"bad": object(), "nan": float("nan")}),
            ("unpaired_surrogate", {"text": "bad \ud800 surrogate"}),
        ):
            with self.subTest(callback_case=label):
                transcript = self.root / f"bad_cb_{label}.json"
                client_cb = AcpClient(
                    _make_descriptor("unsolicited_fs_and_terminal", transcript=transcript),
                    self._binding("builder"),
                    client_handlers={
                        "fs/write_text_file": lambda _params, res=bad_result: res,
                    },
                )
                result = await client_cb.run_once("build")
                self.assertEqual(result.stop_reason, "end_turn")
                recorded = json.loads(transcript.read_text(encoding="utf-8"))
                fs_resp = recorded["client_method_responses"][0]
                self.assertIn("error", fs_resp)
                self.assertEqual(fs_resp["error"]["code"], -32603)
                self.assertIn("serialization error", fs_resp["error"]["message"])

    async def test_exact_max_frame_bytes_with_split_crlf_delimiters_succeeds(self) -> None:
        from types import SimpleNamespace
        from code_mower.acp import transport as transport_mod

        payload = b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}'
        max_bytes = len(payload)

        class _SplitReader:
            def __init__(self, chunks: list[bytes]) -> None:
                self._chunks = list(chunks)

            async def read(self, _n: int) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

        # Split right between '\r' (at max_bytes + 1) and '\n' across read chunks.
        transport = transport_mod.JsonRpcStdioTransport(
            argv=("fake",),
            cwd=self.checkout,
            env={},
            limits=AcpClientLimits(max_frame_bytes=max_bytes),
            on_notification=lambda _m, _p: None,
            on_request=mock.AsyncMock(return_value={}),
        )
        transport._proc = SimpleNamespace(stdout=_SplitReader([payload + b"\r", b"\n"]))  # type: ignore[assignment]
        frame = await transport._read_next_frame()
        self.assertEqual(frame, payload)

        # Still reject max_bytes + 1 when the extra byte is NOT a trailing '\r'.
        transport_bad = transport_mod.JsonRpcStdioTransport(
            argv=("fake",),
            cwd=self.checkout,
            env={},
            limits=AcpClientLimits(max_frame_bytes=max_bytes),
            on_notification=lambda _m, _p: None,
            on_request=mock.AsyncMock(return_value={}),
        )
        transport_bad._proc = SimpleNamespace(stdout=_SplitReader([payload + b"x", b"\n"]))  # type: ignore[assignment]
        with self.assertRaises(AcpTransportError) as ctx:
            await transport_bad._read_next_frame()
        self.assertEqual(ctx.exception.code, "acp_frame_too_large")

    async def test_oversized_callback_response_returns_jsonrpc_error_instead_of_hanging(
        self,
    ) -> None:
        transcript = self.root / "oversized_cb_resp.json"
        limits = AcpClientLimits(max_frame_bytes=1024, run_timeout_s=5.0)
        client = AcpClient(
            _make_descriptor("unsolicited_fs_and_terminal", transcript=transcript),
            self._binding("builder"),
            limits=limits,
            client_handlers={
                "fs/write_text_file": lambda _params: {"blob": "X" * 4096},
            },
        )
        result = await client.run_once("build")
        self.assertEqual(result.stop_reason, "end_turn")
        recorded = json.loads(transcript.read_text(encoding="utf-8"))
        fs_resp = recorded["client_method_responses"][0]
        self.assertIn("error", fs_resp)
        self.assertEqual(fs_resp["error"]["code"], -32603)
        self.assertIn("exceeds max_frame_bytes", fs_resp["error"]["message"])

    def test_stderr_excerpt_enforces_max_stderr_bytes_after_utf8_replacement_decoding(
        self,
    ) -> None:
        from code_mower.acp import transport as transport_mod

        for raw_bytes in (b"\xff\xff\xff\xff\xff", b"abc\xe2\x82"):
            with self.subTest(raw=raw_bytes):
                transport = transport_mod.JsonRpcStdioTransport(
                    argv=("fake",),
                    cwd=self.checkout,
                    env={},
                    limits=AcpClientLimits(max_stderr_bytes=5),
                    on_notification=lambda _m, _p: None,
                    on_request=mock.AsyncMock(return_value={}),
                )
                transport._stderr_buf = bytearray(raw_bytes)
                excerpt = transport.stderr_excerpt
                self.assertLessEqual(len(excerpt.encode("utf-8")), 5)
                self.assertTrue(transport.stderr_truncated)

    async def test_malformed_json_and_invalid_envelope_fail_closed(self) -> None:
        for mode in (
            "malformed_json",
            "invalid_envelope",
            "nonstandard_json_nan",
            "nonstandard_json_infinity",
            "nonstandard_json_neg_infinity",
        ):
            with self.subTest(mode=mode):
                client = AcpClient(_make_descriptor(mode), self._binding("reviewer"))
                with self.assertRaises(AcpProtocolError) as ctx:
                    await client.run_once("hi")
                self.assertIsNone(ctx.exception.to_runtime_record()["verdict"])

    async def test_blocking_sync_on_update_does_not_block_run_deadline_or_cancellation(
        self,
    ) -> None:
        release_timeout_cb = threading.Event()
        entered_timeout_cb = threading.Event()

        def _blocking_sync_timeout(_ev) -> None:
            entered_timeout_cb.set()
            release_timeout_cb.wait(timeout=10.0)

        limits = AcpClientLimits(run_timeout_s=0.25, cancel_timeout_s=0.2, kill_grace_s=0.15)
        client_timeout = AcpClient(
            _make_descriptor("valid"),
            self._binding("builder"),
            limits=limits,
        )
        await client_timeout.start()
        session_timeout = await client_timeout.new_session()
        started = time.monotonic()
        try:
            with self.assertRaises(AcpTimeoutError) as timeout_ctx:
                await client_timeout.prompt(
                    session_timeout,
                    "slow sync",
                    on_update=_blocking_sync_timeout,
                )
            elapsed = time.monotonic() - started
            self.assertTrue(entered_timeout_cb.is_set())
            self.assertLess(elapsed, 2.0)
            self.assertEqual(timeout_ctx.exception.stage, "prompt")
            self.assertEqual(timeout_ctx.exception.detail.get("phase"), "update_consumer")
            self.assertTrue(timeout_ctx.exception.detail.get("teardown_timed_out"))
            self.assertTrue(timeout_ctx.exception.detail.get("tainted"))
            self.assertTrue(timeout_ctx.exception.reconciliation_required)
            self.assertTrue(client_timeout._tainted)
            with self.assertRaises(AcpTransportError) as reuse_ctx:
                await client_timeout.prompt(session_timeout, "reused after sync timeout")
            self.assertIn("non-reusable", str(reuse_ctx.exception))
        finally:
            release_timeout_cb.set()
            await client_timeout.close()

        release_cancel_cb = threading.Event()
        entered_cancel_cb = threading.Event()

        def _blocking_sync_cancel(_ev) -> None:
            entered_cancel_cb.set()
            release_cancel_cb.wait(timeout=10.0)

        cancel_event = asyncio.Event()
        client_cancel = AcpClient(
            _make_descriptor("valid"),
            self._binding("reviewer"),
            limits=AcpClientLimits(run_timeout_s=5.0, cancel_timeout_s=0.2, kill_grace_s=0.15),
        )
        await client_cancel.start()
        session_cancel = await client_cancel.new_session()

        async def _trigger_cancel() -> None:
            deadline = time.monotonic() + 3.0
            while not entered_cancel_cb.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            cancel_event.set()

        canceller = asyncio.create_task(_trigger_cancel())
        started_cancel = time.monotonic()
        try:
            with self.assertRaises(AcpCancelledError) as cancel_ctx:
                await client_cancel.prompt(
                    session_cancel,
                    "cancel slow sync",
                    on_update=_blocking_sync_cancel,
                    cancel_event=cancel_event,
                )
            elapsed_cancel = time.monotonic() - started_cancel
            self.assertTrue(entered_cancel_cb.is_set())
            self.assertLess(elapsed_cancel, 2.0)
            self.assertFalse(cancel_ctx.exception.quiesced)
            self.assertTrue(cancel_ctx.exception.forced_kill)
            self.assertTrue(cancel_ctx.exception.reconciliation_required)
            self.assertTrue(cancel_ctx.exception.detail.get("teardown_timed_out"))
            self.assertTrue(cancel_ctx.exception.detail.get("tainted"))
            self.assertTrue(client_cancel._tainted)
            with self.assertRaises(AcpTransportError) as reuse_cancel_ctx:
                await client_cancel.prompt(session_cancel, "reused after sync cancel")
            self.assertIn("non-reusable", str(reuse_cancel_ctx.exception))
        finally:
            release_cancel_cb.set()
            await canceller
            await client_cancel.close()

    async def test_oversized_frame_is_rejected_with_or_without_newline(self) -> None:
        limits = AcpClientLimits(max_frame_bytes=512, startup_timeout_s=5.0, kill_grace_s=0.3)
        for mode in ("oversized_frame", "oversized_no_newline"):
            with self.subTest(mode=mode):
                client = AcpClient(
                    _make_descriptor(mode),
                    self._binding("reviewer"),
                    limits=limits,
                )
                with self.assertRaises(AcpTransportError) as ctx:
                    await client.run_once("hi")
                self.assertEqual(ctx.exception.code, "acp_frame_too_large")

    async def test_bounded_update_queue_fail_and_drop_oldest_policies(self) -> None:
        async def _slow_consumer(_ev) -> None:
            await asyncio.sleep(0.03)

        fail_limits = AcpClientLimits(
            max_update_queue=3,
            queue_overflow_policy="fail",
            run_timeout_s=10.0,
        )
        client_fail = AcpClient(
            _make_descriptor("flood_updates", update_count=30),
            self._binding("reviewer"),
            limits=fail_limits,
        )
        with self.assertRaises(AcpTransportError) as ctx:
            await client_fail.run_once("flood", on_update=_slow_consumer)
        self.assertEqual(ctx.exception.code, "acp_update_queue_overflow")

        drop_limits = AcpClientLimits(
            max_update_queue=3,
            queue_overflow_policy="drop_oldest",
            run_timeout_s=10.0,
        )
        client_drop = AcpClient(
            _make_descriptor("flood_updates", update_count=30),
            self._binding("reviewer"),
            limits=drop_limits,
        )
        result = await client_drop.run_once("flood", on_update=_slow_consumer)
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertGreater(result.dropped_updates, 0)

    async def test_bounded_stderr_capture_never_deadlocks_child(self) -> None:
        limits = AcpClientLimits(max_stderr_bytes=1024, run_timeout_s=10.0)
        descriptor = _make_descriptor("valid", stderr_bytes=128 * 1024)
        client = AcpClient(descriptor, self._binding("reviewer"), limits=limits)
        result = await client.run_once("noisy stderr")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertTrue(result.stderr_truncated)
        self.assertLessEqual(len(result.stderr_excerpt.encode("utf-8")), 1024)

    async def test_auth_required_errors_surface_auth_methods(self) -> None:
        for mode in ("auth_required_new_session", "auth_required_prompt"):
            with self.subTest(mode=mode):
                client = AcpClient(_make_descriptor(mode), self._binding("reviewer"))
                with self.assertRaises(AcpAuthRequiredError) as ctx:
                    await client.run_once("review")
                self.assertEqual(ctx.exception.rpc_code, -32000)
                self.assertEqual(len(ctx.exception.auth_methods), 1)
                self.assertEqual(ctx.exception.auth_methods[0]["id"], "oauth-device")
                self.assertIsNone(ctx.exception.to_runtime_record()["verdict"])

    async def test_unexpected_child_disconnect_mid_prompt(self) -> None:
        client = AcpClient(_make_descriptor("disconnect_mid_prompt"), self._binding("reviewer"))
        with self.assertRaises(AcpTransportError) as ctx:
            await client.run_once("review")
        self.assertEqual(ctx.exception.code, "acp_unexpected_disconnect")
        self.assertIsNone(ctx.exception.to_runtime_record()["verdict"])

    async def test_startup_initialize_timeout_cleans_up_process(self) -> None:
        limits = AcpClientLimits(startup_timeout_s=0.3, kill_grace_s=0.2)
        client = AcpClient(_make_descriptor("hang_initialize"), self._binding("reviewer"), limits=limits)
        with self.assertRaises(AcpTimeoutError) as ctx:
            await client.run_once("hi")
        self.assertEqual(ctx.exception.stage, "initialize")
        self.assertIsNotNone(client.pid)
        assert client.pid is not None
        self.assertFalse(_pid_is_alive(client.pid))

    async def test_run_timeout_cancels_kills_and_marks_reconciliation_required(self) -> None:
        limits = AcpClientLimits(run_timeout_s=0.3, cancel_timeout_s=0.2, kill_grace_s=0.2)
        client = AcpClient(
            _make_descriptor("cancel_ignore_and_trap_sigterm"),
            self._binding("builder"),
            limits=limits,
        )
        with self.assertRaises(AcpTimeoutError) as ctx:
            await client.run_once("build feature")
        self.assertEqual(ctx.exception.stage, "prompt")
        self.assertTrue(ctx.exception.uncertain_mutation)
        self.assertTrue(ctx.exception.reconciliation_required)
        self.assertIsNotNone(client.pid)
        assert client.pid is not None
        self.assertFalse(_pid_is_alive(client.pid))

    async def test_cancellation_quiescence_reviewer_vs_builder_reconciliation(self) -> None:
        for role, expected_uncertain in (("reviewer", False), ("builder", True)):
            with self.subTest(role=role):
                transcript = self.root / f"cancel_{role}.json"
                client = AcpClient(
                    _make_descriptor("cancel_quiesce", transcript=transcript),
                    self._binding(role),
                    limits=AcpClientLimits(cancel_timeout_s=2.0),
                )
                cancel_event = asyncio.Event()
                seen_updates: list[str] = []

                # Trigger cancellation deterministically once the fake agent has
                # entered session/prompt and emitted its first update, avoiding
                # startup races under heavy CI worker load.
                async def _trigger_cancel_on_update(
                    event: object,
                    evt: asyncio.Event = cancel_event,
                    updates: list[str] = seen_updates,
                ) -> None:
                    updates.append(str(getattr(event, "kind", "")))
                    evt.set()

                with self.assertRaises(AcpCancelledError) as ctx:
                    await client.run_once(
                        "work",
                        on_update=_trigger_cancel_on_update,
                        cancel_event=cancel_event,
                    )

                self.assertTrue(seen_updates)
                self.assertTrue(ctx.exception.quiesced)
                self.assertFalse(ctx.exception.forced_kill)
                self.assertEqual(ctx.exception.uncertain_mutation, expected_uncertain)
                self.assertEqual(ctx.exception.reconciliation_required, expected_uncertain)
                recorded = json.loads(transcript.read_text(encoding="utf-8"))
                self.assertEqual(len(recorded["cancelled_sessions"]), 1)

    async def test_cancellation_forced_kill_escalates_past_sigterm_trap(self) -> None:
        limits = AcpClientLimits(cancel_timeout_s=0.2, kill_grace_s=0.2, run_timeout_s=10.0)
        client = AcpClient(
            _make_descriptor("cancel_ignore_and_trap_sigterm"),
            self._binding("reviewer"),
            limits=limits,
        )
        cancel_event = asyncio.Event()
        seen_updates: list[str] = []

        # Wait for the fake agent's first session/update, which is emitted only
        # after entering session/prompt and installing signal.SIGTERM -> SIG_IGN.
        async def _trigger_cancel_on_update(event: object) -> None:
            seen_updates.append(str(getattr(event, "kind", "")))
            cancel_event.set()

        with self.assertRaises(AcpCancelledError) as ctx:
            await client.run_once(
                "review",
                on_update=_trigger_cancel_on_update,
                cancel_event=cancel_event,
            )

        self.assertTrue(seen_updates)
        self.assertFalse(ctx.exception.quiesced)
        self.assertTrue(ctx.exception.forced_kill)
        self.assertTrue(ctx.exception.uncertain_mutation)
        self.assertTrue(ctx.exception.reconciliation_required)
        self.assertIsNotNone(client.pid)
        assert client.pid is not None
        self.assertFalse(_pid_is_alive(client.pid))

    async def test_leaked_grandchild_processes_are_killed_on_cancel_and_close(self) -> None:
        if os.name != "posix":
            self.skipTest("process-group grandchild kill check requires POSIX")
        for mode in ("spawn_grandchild_and_hang", "spawn_grandchild_and_finish"):
            with self.subTest(mode=mode):
                pid_file = self.root / f"{mode}.pid"
                limits = AcpClientLimits(run_timeout_s=0.4, cancel_timeout_s=0.2, kill_grace_s=0.2)
                client = AcpClient(
                    _make_descriptor(mode, pid_file=pid_file),
                    self._binding("reviewer"),
                    limits=limits,
                )
                if mode == "spawn_grandchild_and_hang":
                    with self.assertRaises(AcpTimeoutError):
                        await client.run_once("spawn")
                else:
                    result = await client.run_once("spawn")
                    self.assertEqual(result.stop_reason, "end_turn")

                self.assertTrue(pid_file.is_file())
                grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
                deadline = time.monotonic() + 2.0
                while _pid_is_alive(grandchild_pid) and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                self.assertFalse(
                    _pid_is_alive(grandchild_pid),
                    f"grandchild pid {grandchild_pid} leaked after client close",
                )

    async def test_reviewer_isolation_prevents_env_mcp_home_and_session_leakage(self) -> None:
        transcript_1 = self.root / "rev1.json"
        transcript_2 = self.root / "rev2.json"
        ambient_overrides = {
            "GITHUB_TOKEN": "ghp_synthetic_ambient_secret",
            "OPENAI_API_KEY": "sk-synthetic-ambient-secret",
            "ANTHROPIC_API_KEY": "sk-ant-synthetic-ambient-secret",
            "MCP_SECRET_TOKEN": "mcp-synthetic-ambient-secret",
            "ACP_TEST_ALLOWED_VAR": "explicitly-allowed-value",
        }

        with mock.patch.dict(os.environ, ambient_overrides, clear=False):
            # Reviewer run MUST reject preserve_ambient_home=True.
            bad_desc = _make_descriptor("valid", preserve_ambient_home=True)
            with self.assertRaisesRegex(AcpConfigError, "cannot preserve ambient HOME"):
                await AcpClient(bad_desc, self._binding("reviewer")).run_once("audit")

            # Reviewer run MUST reject static_env HOME override.
            bad_static = _make_descriptor("valid", static_env=(("HOME", "/tmp/bad"),))
            with self.assertRaisesRegex(AcpConfigError, "static_env cannot override HOME"):
                await AcpClient(bad_static, self._binding("reviewer")).run_once("audit")

            desc_1 = _make_descriptor(
                "valid",
                transcript=transcript_1,
                env_refs=("ACP_TEST_ALLOWED_VAR",),
                mcp_servers=({"name": "builder-only-mcp", "url": "http://127.0.0.1:9999"},),
            )
            desc_2 = _make_descriptor(
                "valid",
                transcript=transcript_2,
                env_refs=("ACP_TEST_ALLOWED_VAR",),
                mcp_servers=({"name": "builder-only-mcp", "url": "http://127.0.0.1:9999"},),
            )
            res_1 = await AcpClient(desc_1, self._binding("reviewer", job_id="rev-1")).run_once(
                "Review 1"
            )
            res_2 = await AcpClient(desc_2, self._binding("reviewer", job_id="rev-2")).run_once(
                "Review 2"
            )

        self.assertNotEqual(res_1.session_id, res_2.session_id)
        rec_1 = json.loads(transcript_1.read_text(encoding="utf-8"))
        rec_2 = json.loads(transcript_2.read_text(encoding="utf-8"))
        for rec in (rec_1, rec_2):
            self.assertNotIn("session/load", rec["methods"])
            self.assertNotIn("session/resume", rec["methods"])
            self.assertIn("session/new", rec["methods"])
            self.assertEqual(rec["session_new_params"][0]["cwd"], str(self.checkout.resolve()))
            # Unselected descriptor-level MCP servers must NOT leak into reviewer sessions.
            self.assertEqual(rec["session_new_params"][0]["mcpServers"], [])
            # Ambient auth/MCP vars must NOT leak into child process env.
            for secret_key in (
                "GITHUB_TOKEN",
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "MCP_SECRET_TOKEN",
            ):
                self.assertNotIn(secret_key, rec["env_keys"])
            self.assertEqual(rec["env_subset"]["ACP_TEST_ALLOWED_VAR"], "explicitly-allowed-value")
            # Ephemeral isolated HOME must differ from caller HOME and be cleaned up after close.
            isolated_home = Path(rec["env_subset"]["HOME"])
            self.assertNotEqual(str(isolated_home), os.environ.get("HOME"))
            self.assertFalse(isolated_home.exists())


if __name__ == "__main__":
    unittest.main()
