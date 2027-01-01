"""Unit tests for the strictly read-only MCP server."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest

from code_mower import cli
from code_mower import mcp_server
from code_mower.provider_runners.verdict_artifacts import write_audit_verdict_artifact

REPO = "owner/private-repo"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40


def _write_fixture_artifact(
    cache_root: Path,
    *,
    repo: str = REPO,
    pr: int = 42,
    head_sha: str = HEAD,
    lane_id: str = "claude-audit",
    verdict: str = "BLOCKED",
    findings: list[dict] | None = None,
    comment_body: str | None = None,
    quarantine_reason: str | None = None,
    duration_seconds: float = 4.25,
) -> Path:
    body = comment_body or (
        "## Claude audit (merge-authority lane)\n\n"
        f"Head SHA: `{head_sha}`\n"
        "Summary:\nPrivate summary text that must never leave raw.\n\n"
        "Findings:\n\n"
        "- [P1] Unchecked permission check -- `src/auth.py:19`\n\n"
        "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->\n"
    )
    old = os.environ.get("CODE_MOWER_VERDICT_ARTIFACT_DIR")
    os.environ["CODE_MOWER_VERDICT_ARTIFACT_DIR"] = str(cache_root)
    try:
        path = write_audit_verdict_artifact(
            lane_id=lane_id,
            repo=repo,
            pr_number=pr,
            head_sha_start=head_sha,
            head_sha_end=head_sha,
            verdict=verdict,
            trailer=f"<!-- {lane_id.split('-')[0].upper()}_AUDIT_STATE: {lane_id}-blocked -->",
            comment_body=body,
            quarantine_reason=quarantine_reason,
            duration_seconds=duration_seconds,
            findings=findings,
        )
        assert path is not None
        return path
    finally:
        if old is None:
            os.environ.pop("CODE_MOWER_VERDICT_ARTIFACT_DIR", None)
        else:
            os.environ["CODE_MOWER_VERDICT_ARTIFACT_DIR"] = old


class AuditVerdictGetLookupTests(unittest.TestCase):
    def test_happy_path_returns_sanitized_verdict_and_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            secret_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
            local_tmp_path = "/private/var/folders/xx/T/runner/work/src/auth.py"
            _write_fixture_artifact(
                root,
                findings=[
                    {
                        "finding_id": "F1",
                        "severity": "P1",
                        "file": "src/auth.py",
                        "line": 19,
                        "title": (
                            f"Leaks {secret_token} at {local_tmp_path} "
                            "and ```python\nsecret()\n``` diff --git a/x b/x"
                        ),
                        "detail": "RAW_DETAIL_MUST_NOT_APPEAR_IN_MCP_RESPONSE",
                    }
                ],
                comment_body=(
                    "## Claude audit (merge-authority lane)\n\n"
                    "RAW_COMMENT_BODY_AND_TRANSCRIPT_MUST_NOT_APPEAR\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->\n"
                ),
            )
            result = mcp_server.audit_verdict_get(
                REPO, 42, HEAD, "claude", cache_root=root
            )
            self.assertEqual(result["schema"], mcp_server.MCP_VERDICT_SCHEMA)
            self.assertTrue(result["found"])
            self.assertEqual(result["repo"], REPO)
            self.assertEqual(result["pr"], 42)
            self.assertEqual(result["head_sha"], HEAD)
            self.assertEqual(result["lane"], "claude")
            self.assertEqual(result["lane_id"], "claude-audit")
            self.assertEqual(result["verdict"], "BLOCKED")
            self.assertEqual(result["finding_count"], 1)
            self.assertFalse(result["findings_truncated"])
            self.assertEqual(len(result["findings"]), 1)
            finding = result["findings"][0]
            self.assertEqual(
                set(finding), {"finding_id", "severity", "file", "line", "title"}
            )
            self.assertEqual(finding["finding_id"], "F1")
            self.assertEqual(finding["severity"], "P1")
            self.assertEqual(finding["file"], "src/auth.py")
            self.assertEqual(finding["line"], 19)
            serialized = json.dumps(result)
            for forbidden in (
                secret_token,
                local_tmp_path,
                "RAW_DETAIL_MUST_NOT_APPEAR",
                "RAW_COMMENT_BODY_AND_TRANSCRIPT",
                str(root),
                "diff --git",
                "```",
            ):
                self.assertNotIn(forbidden, serialized)

    def test_legacy_artifact_without_findings_array_extracts_bounded_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            _write_fixture_artifact(root, findings=None)
            result = mcp_server.audit_verdict_get(
                REPO, 42, HEAD, "claude-audit", cache_root=root
            )
            self.assertTrue(result["found"])
            self.assertEqual(result["lane"], "claude")
            self.assertEqual(result["finding_count"], 1)
            self.assertEqual(result["findings"][0]["file"], "src/auth.py")
            self.assertEqual(result["findings"][0]["line"], 19)
            self.assertNotIn("Private summary text", json.dumps(result))

    def test_selects_newest_matching_and_ignores_quarantined_or_mismatched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            first = _write_fixture_artifact(
                root, verdict="BLOCKED", findings=[{"severity": "P1", "file": "src/a.py", "line": 1, "title": "Older blocker"}]
            )
            # Rewrite timestamps so ordering is deterministic.
            first_data = json.loads(first.read_text(encoding="utf-8"))
            first_data["created_at"] = "2026-10-01T10:00:00Z"
            first.write_text(json.dumps(first_data), encoding="utf-8")

            second_path = first.parent / "20261001T110000Z-claude-audit-pass.json"
            second_data = dict(first_data)
            second_data["created_at"] = "2026-10-01T11:00:00Z"
            second_data["verdict"] = "PASS"
            second_data["findings"] = []
            second_path.write_text(json.dumps(second_data), encoding="utf-8")

            # Quarantined newer artifact must be skipped.
            quarantined_path = first.parent / "20261001T120000Z-claude-audit-blocked.json"
            quarantined_data = dict(first_data)
            quarantined_data["created_at"] = "2026-10-01T12:00:00Z"
            quarantined_data["quarantined"] = True
            quarantined_data["quarantine_reason"] = "fixture"
            quarantined_path.write_text(json.dumps(quarantined_data), encoding="utf-8")

            result = mcp_server.audit_verdict_get(
                REPO, 42, HEAD, "claude", cache_root=root
            )
            self.assertTrue(result["found"])
            self.assertEqual(result["verdict"], "PASS")
            self.assertEqual(result["findings"], [])

            # Different head or missing lane returns found=False cleanly.
            missing = mcp_server.audit_verdict_get(
                REPO, 42, OTHER_HEAD, "claude", cache_root=root
            )
            self.assertFalse(missing["found"])
            missing_lane = mcp_server.audit_verdict_get(
                REPO, 42, HEAD, "codex", cache_root=root
            )
            self.assertFalse(missing_lane["found"])

    def test_recognizes_devin_cli_lane_id_and_normalizes_or_rejects_created_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            devin_path = _write_fixture_artifact(
                root,
                lane_id="devin_cli",
                verdict="BLOCKED",
                findings=[
                    {
                        "finding_id": "F1",
                        "severity": "P1",
                        "file": "a/devin_target.py",
                        "line": 27,
                        "title": "Unbounded retry loop",
                    }
                ],
            )
            # Offset ISO-8601 timestamp is normalized to UTC Z.
            data = json.loads(devin_path.read_text(encoding="utf-8"))
            data["created_at"] = "2026-10-01T12:30:00+02:00"
            devin_path.write_text(json.dumps(data), encoding="utf-8")

            for requested_lane in ("devin", "devin-cli", "devin_cli"):
                with self.subTest(requested_lane=requested_lane):
                    res = mcp_server.audit_verdict_get(
                        REPO, 42, HEAD, requested_lane, cache_root=root
                    )
                    self.assertTrue(res["found"])
                    self.assertEqual(res["lane"], "devin-cli")
                    self.assertEqual(res["lane_id"], "devin_cli")
                    self.assertEqual(res["created_at"], "2026-10-01T10:30:00Z")
                    self.assertEqual(res["findings"][0]["file"], "a/devin_target.py")

            # Malformed or naive created_at timestamps are rejected/skipped.
            for bad_ts in ("not-a-timestamp", "2026-10-01T10:30:00", "2026-10-01\nInjected", ""):
                with self.subTest(bad_ts=bad_ts):
                    bad_data = dict(data, created_at=bad_ts)
                    devin_path.write_text(json.dumps(bad_data), encoding="utf-8")
                    res = mcp_server.audit_verdict_get(
                        REPO, 42, HEAD, "devin-cli", cache_root=root
                    )
                    self.assertFalse(res["found"])

    def test_claude_blocked_artifact_with_empty_findings_list_falls_back_to_comment_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            _write_fixture_artifact(root, lane_id="claude-audit", verdict="BLOCKED", findings=[])
            res = mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root)
            self.assertTrue(res["found"])
            self.assertEqual(res["verdict"], "BLOCKED")
            self.assertEqual(res["finding_count"], 1)
            self.assertEqual(res["findings"][0]["severity"], "P1")
            self.assertEqual(res["findings"][0]["file"], "src/auth.py")
            self.assertEqual(res["findings"][0]["line"], 19)

    def test_filters_candidates_by_lane_before_scan_cap_and_sanitizes_finding_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            secret_id = "AKIA1234567890ABCDEF"
            claude_path = _write_fixture_artifact(
                root,
                lane_id="claude-audit",
                verdict="BLOCKED",
                findings=[
                    {
                        "finding_id": secret_id,
                        "severity": "P1",
                        "file": "src/target.py",
                        "line": 11,
                        "title": "Older claude finding must not be starved",
                    }
                ],
            )
            head_dir = claude_path.parent
            # Rename claude artifact to an older timestamp and flood with > MAX_SCAN_FILES newer codex artifacts.
            older_claude = head_dir / "20260101T000000Z-claude-audit-blocked.json"
            claude_data = json.loads(claude_path.read_text(encoding="utf-8"))
            claude_data["created_at"] = "2026-01-01T00:00:00Z"
            older_claude.write_text(json.dumps(claude_data), encoding="utf-8")
            claude_path.unlink()

            codex_template = dict(
                claude_data,
                lane_id="codex-audit",
                verdict="PASS",
                trailer="<!-- CODEX_AUDIT_STATE: codex-audit-done -->",
                findings=[],
            )
            for idx in range(mcp_server.MAX_SCAN_FILES + 15):
                name = f"20261201T{idx:06d}Z-codex-audit-pass.json"
                (head_dir / name).write_text(json.dumps(codex_template), encoding="utf-8")

            res = mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root)
            self.assertTrue(res["found"])
            self.assertEqual(res["lane"], "claude")
            self.assertEqual(res["verdict"], "BLOCKED")
            self.assertEqual(res["findings"][0]["finding_id"], "F1")
            self.assertNotIn(secret_id, json.dumps(res))

    def test_refuses_context_bound_verdict_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            _write_fixture_artifact(
                root,
                lane_id="claude-audit",
                verdict="PASS",
                findings=None,
                comment_body=(
                    "## Claude audit (merge-authority lane)\n\n"
                    f"Head SHA: `{HEAD}`\n"
                    "Verdict: PASS\n"
                    '<!-- CODE_MOWER_CONTEXT_REVIEW: {"schema":"code_mower.contextReview.v1","required":true} -->\n'
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->\n"
                ),
            )
            with self.assertRaises(mcp_server.VerdictLookupError) as ctx:
                mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root)
            self.assertEqual(ctx.exception.code, "CONTEXT_BOUND_ARTIFACT")

            server = mcp_server.ReadOnlyMcpServer(cache_root=root)
            resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "audit_verdict_get",
                        "arguments": {
                            "repo": REPO,
                            "pr": 42,
                            "head_sha": HEAD,
                            "lane": "claude",
                        },
                    },
                }
            )
            assert resp is not None
            self.assertTrue(resp["result"]["isError"])
            payload = json.loads(resp["result"]["content"][0]["text"])
            self.assertEqual(payload["error"], "CONTEXT_BOUND_ARTIFACT")

    def test_excludes_legacy_fixture_shaped_artifacts_without_quarantine_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            real_path = _write_fixture_artifact(
                root,
                lane_id="claude-audit",
                verdict="BLOCKED",
                findings=[
                    {
                        "finding_id": "F1",
                        "severity": "P1",
                        "file": "src/auth.py",
                        "line": 19,
                        "title": "Real audit finding",
                    }
                ],
            )
            real_data = json.loads(real_path.read_text(encoding="utf-8"))
            real_data["created_at"] = "2026-10-01T10:00:00Z"
            real_path.write_text(json.dumps(real_data), encoding="utf-8")

            # Newer legacy fixture-shaped artifact with NO quarantined/quarantine_reason fields.
            fixture_path = real_path.parent / "20261001T120000Z-claude-audit-blocked.json"
            fixture_data = {
                "schema": "code_mower.auditVerdictArtifact.v1",
                "lane_id": "claude-audit",
                "repo": REPO,
                "pr_number": 42,
                "head_sha_start": HEAD,
                "head_sha_end": HEAD,
                "verdict": "BLOCKED",
                "trailer": "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->",
                "comment_body": (
                    "## Claude audit (merge-authority lane)\n\n"
                    "Summary:\n\ntest\n\nFindings:\n\n- [P1] test -- `a.py:1`\n\n"
                    "<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->\n"
                ),
                "created_at": "2026-10-01T12:00:00Z",
                "posted_comment_url": None,
            }
            fixture_path.write_text(json.dumps(fixture_data), encoding="utf-8")

            res = mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root)
            self.assertTrue(res["found"])
            self.assertEqual(res["created_at"], "2026-10-01T10:00:00Z")
            self.assertEqual(res["findings"][0]["title"], "Real audit finding")

    def test_preserves_findings_total_and_propagates_upstream_findings_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            artifact_path = _write_fixture_artifact(
                root,
                lane_id="codex-audit",
                verdict="BLOCKED",
                findings=[
                    {
                        "finding_id": f"F{idx}",
                        "severity": "P1",
                        "file": f"src/mod_{idx}.py",
                        "line": idx,
                        "title": f"Truncated finding {idx}",
                    }
                    for idx in range(1, 6)
                ],
            )
            data = json.loads(artifact_path.read_text(encoding="utf-8"))
            data["findings_total"] = 60
            data["findings_truncated"] = True
            artifact_path.write_text(json.dumps(data), encoding="utf-8")

            res = mcp_server.audit_verdict_get(REPO, 42, HEAD, "codex", cache_root=root)
            self.assertTrue(res["found"])
            self.assertEqual(len(res["findings"]), 5)
            self.assertEqual(res["finding_count"], 60)
            self.assertTrue(res["findings_truncated"])

    def test_invalid_inputs_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            bad_cases = [
                # Invalid repo slugs / traversal
                ("../etc", 42, HEAD, "claude"),
                ("owner/.", 42, HEAD, "claude"),
                ("owner/..", 42, HEAD, "claude"),
                ("owner/repo/extra", 42, HEAD, "claude"),
                ("owner/a..b", 42, HEAD, "claude"),
                ("owner\\repo", 42, HEAD, "claude"),
                (" owner/repo", 42, HEAD, "claude"),
                ("owner/repo\x00", 42, HEAD, "claude"),
                ("justrepo", 42, HEAD, "claude"),
                # Invalid PR numbers
                (REPO, 0, HEAD, "claude"),
                (REPO, -5, HEAD, "claude"),
                (REPO, True, HEAD, "claude"),
                (REPO, "42", HEAD, "claude"),
                (REPO, 42.5, HEAD, "claude"),
                # Invalid head SHAs
                (REPO, 42, "a" * 39, "claude"),
                (REPO, 42, "A" * 40, "claude"),
                (REPO, 42, "g" * 40, "claude"),
                (REPO, 42, "../" + "a" * 37, "claude"),
                # Invalid / non-allowlisted lanes
                (REPO, 42, HEAD, ""),
                (REPO, 42, HEAD, "unknown-lane"),
                (REPO, 42, HEAD, "../claude"),
                (REPO, 42, HEAD, "*"),
                (REPO, 42, HEAD, "claude/../../etc"),
            ]
            for repo, pr, head_sha, lane in bad_cases:
                with self.subTest(repo=repo, pr=pr, head_sha=head_sha, lane=lane):
                    with self.assertRaises(mcp_server.VerdictLookupError):
                        mcp_server.audit_verdict_get(
                            repo, pr, head_sha, lane, cache_root=root  # type: ignore[arg-type]
                        )

    def test_symlink_escape_and_symlink_root_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            secret_file = outside / "secret.json"
            secret_file.write_text(
                json.dumps(
                    {
                        "schema": "code_mower.auditVerdictArtifact.v1",
                        "lane_id": "claude-audit",
                        "repo": REPO,
                        "pr_number": 42,
                        "head_sha_start": HEAD,
                        "head_sha_end": HEAD,
                        "verdict": "PASS",
                        "trailer": "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->",
                        "comment_body": "secret",
                        "created_at": "2026-10-01T10:00:00Z",
                    }
                ),
                encoding="utf-8",
            )

            # 1. Symlinked cache root is refused.
            symlink_root = base / "verdicts-link"
            symlink_root.symlink_to(outside)
            with self.assertRaises(mcp_server.VerdictLookupError) as ctx:
                mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=symlink_root)
            self.assertEqual(ctx.exception.code, "PATH_CONTAINMENT")

            # 2. Symlinked repo directory inside cache root is refused.
            root1 = base / "verdicts1"
            root1.mkdir()
            (root1 / "owner__private-repo").symlink_to(outside)
            with self.assertRaises(mcp_server.VerdictLookupError) as ctx:
                mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root1)
            self.assertEqual(ctx.exception.code, "PATH_CONTAINMENT")

            # 3. Symlinked head directory inside cache root is refused.
            root2 = base / "verdicts2"
            pr_dir = root2 / "owner__private-repo" / "pr-42"
            pr_dir.mkdir(parents=True)
            (pr_dir / HEAD[:16]).symlink_to(outside)
            with self.assertRaises(mcp_server.VerdictLookupError) as ctx:
                mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root2)
            self.assertEqual(ctx.exception.code, "PATH_CONTAINMENT")

            # 4. Symlinked artifact JSON file inside head directory is refused.
            root3 = base / "verdicts3"
            head_dir = root3 / "owner__private-repo" / "pr-42" / HEAD[:16]
            head_dir.mkdir(parents=True)
            (head_dir / "20261001T100000Z-claude-audit-pass.json").symlink_to(secret_file)
            with self.assertRaises(mcp_server.VerdictLookupError) as ctx:
                mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root3)
            self.assertEqual(ctx.exception.code, "PATH_CONTAINMENT")
            self.assertNotIn(str(outside), ctx.exception.public_message)

            # 5. Non-regular FIFO (named pipe) inside head directory fails immediately without blocking.
            if hasattr(os, "mkfifo"):
                root4 = base / "verdicts4"
                fifo_dir = root4 / "owner__private-repo" / "pr-42" / HEAD[:16]
                fifo_dir.mkdir(parents=True)
                os.mkfifo(fifo_dir / "20261001T100000Z-claude-audit-pass.json")
                with self.assertRaises(mcp_server.VerdictLookupError) as ctx:
                    mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root4)
                self.assertEqual(ctx.exception.code, "PATH_CONTAINMENT")


class McpProtocolAndCliTests(unittest.TestCase):
    def test_tools_list_exposes_only_read_only_audit_verdict_get_and_blocks_mutations(self) -> None:
        server = mcp_server.ReadOnlyMcpServer()
        listed = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        )
        assert listed is not None
        tools = listed["result"]["tools"]
        self.assertEqual(
            [tool["name"] for tool in tools],
            [
                "audit_verdict_get", "gate", "calibration_report", "doctor", "policy_summary",
                "mower_context", "mower_needs_you", "mower_fleet_prs", "mower_pr_status",
                "mower_check_overlap", "mower_work_in_progress", "mower_fleet_health", "mower_insights",
                "mower_agent_inbox", "mower_request_status",
            ],
        )
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])
            self.assertTrue(tool["annotations"]["idempotentHint"])
            self.assertIs(tool["inputSchema"]["additionalProperties"], False)

        # Mutation or unknown tool calls are rejected.
        for tool_name in ("decide", "merge_pr", "dispatch_lane", "audit_verdict_write", "doctor_fix", "fleet_upgrade"):
            resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {}},
                }
            )
            assert resp is not None
            self.assertEqual(resp["error"]["code"], -32601)

        # Extra unexpected arguments are rejected.
        extra = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "audit_verdict_get",
                    "arguments": {
                        "repo": REPO,
                        "pr": 42,
                        "head_sha": HEAD,
                        "lane": "claude",
                        "cache_root": "/etc",
                    },
                },
            }
        )
        assert extra is not None
        self.assertEqual(extra["error"]["code"], -32602)

    def test_notifications_suppress_responses_across_all_methods(self) -> None:
        server = mcp_server.ReadOnlyMcpServer()
        notifications = [
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "ping"},
            {"jsonrpc": "2.0", "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": "audit_verdict_get",
                    "arguments": {"repo": REPO, "pr": 42, "head_sha": HEAD, "lane": "claude"},
                },
            },
            {"jsonrpc": "2.0", "method": "unknown/method"},
        ]
        for msg in notifications:
            with self.subTest(method=msg["method"]):
                self.assertIsNone(server.handle_message(msg))

        stdin = BytesIO(("\n".join(json.dumps(m) for m in notifications) + "\n").encode("utf-8"))
        stdout = StringIO()
        self.assertEqual(server.serve_stdio(stdin=stdin, stdout=stdout), 0)
        self.assertEqual(stdout.getvalue(), "")

    def test_stdio_round_trip_and_cli_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            _write_fixture_artifact(
                root,
                findings=[
                    {
                        "finding_id": "F1",
                        "severity": "P2",
                        "file": "src/handler.py",
                        "line": 88,
                        "title": "Missing timeout bound on upstream request",
                    }
                ],
            )
            requests = [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05"},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "audit_verdict_get",
                            "arguments": {
                                "repo": REPO,
                                "pr": 42,
                                "head_sha": HEAD,
                                "lane": "claude",
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "audit_verdict_get",
                            "arguments": {
                                "repo": "../escape",
                                "pr": 42,
                                "head_sha": HEAD,
                                "lane": "claude",
                            },
                        },
                    }
                ),
                "not-json",
            ]
            stdin = BytesIO(("\n".join(requests) + "\n").encode("utf-8"))
            stdout = StringIO()
            server = mcp_server.ReadOnlyMcpServer(cache_root=root)
            self.assertEqual(server.serve_stdio(stdin=stdin, stdout=stdout), 0)
            responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
            self.assertEqual(len(responses), 6)  # notification yields no response
            self.assertEqual(responses[0]["id"], 1)
            self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "code-mower-mcp")
            self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": 2, "result": {}})
            self.assertEqual(
                [t["name"] for t in responses[2]["result"]["tools"]],
                [
                    "audit_verdict_get", "gate", "calibration_report", "doctor", "policy_summary",
                    "mower_context", "mower_needs_you", "mower_fleet_prs", "mower_pr_status",
                    "mower_check_overlap", "mower_work_in_progress", "mower_fleet_health", "mower_insights",
                "mower_agent_inbox", "mower_request_status",
                ],
            )
            call_ok = responses[3]["result"]
            self.assertFalse(call_ok["isError"])
            self.assertTrue(call_ok["structuredContent"]["found"])
            self.assertEqual(call_ok["structuredContent"]["findings"][0]["finding_id"], "F1")
            call_err = responses[4]["result"]
            self.assertTrue(call_err["isError"])
            self.assertEqual(json.loads(call_err["content"][0]["text"])["error"], "INVALID_INPUT")
            self.assertEqual(responses[5]["error"]["code"], -32700)

            # Verify CLI entrypoint `code-mower mcp audit-verdict-get`.
            cli_out, cli_err = StringIO(), StringIO()
            with redirect_stdout(cli_out), redirect_stderr(cli_err):
                code = cli.main(
                    [
                        "mcp",
                        "audit-verdict-get",
                        "--repo",
                        REPO,
                        "--pr",
                        "42",
                        "--head-sha",
                        HEAD,
                        "--lane",
                        "claude",
                        "--verdict-dir",
                        str(root),
                    ]
                )
            self.assertEqual(code, 0, cli_err.getvalue())
            parsed = json.loads(cli_out.getvalue())
            self.assertTrue(parsed["found"])
            self.assertEqual(parsed["findings"][0]["file"], "src/handler.py")

            bad_out, bad_err = StringIO(), StringIO()
            with redirect_stdout(bad_out), redirect_stderr(bad_err):
                bad_code = cli.main(
                    [
                        "mcp",
                        "audit-verdict-get",
                        "--repo",
                        "../escape",
                        "--pr",
                        "42",
                        "--head-sha",
                        HEAD,
                        "--lane",
                        "claude",
                        "--verdict-dir",
                        str(root),
                    ]
                )
            self.assertEqual(bad_code, 1)
            self.assertEqual(json.loads(bad_err.getvalue())["error"], "INVALID_INPUT")

    def test_case_insensitive_repo_matching_and_symlink_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            _write_fixture_artifact(
                root,
                repo="Owner/Private-Repo",
                findings=[
                    {
                        "finding_id": "F1",
                        "severity": "P1",
                        "file": "src/auth.py",
                        "line": 12,
                        "title": "Case-insensitive repo lookup works",
                    }
                ],
            )
            for query_repo in ("owner/private-repo", "OWNER/PRIVATE-REPO", "Owner/Private-Repo"):
                with self.subTest(query_repo=query_repo):
                    result = mcp_server.audit_verdict_get(
                        query_repo, 42, HEAD, "claude", cache_root=root
                    )
                    self.assertTrue(result["found"])
                    self.assertEqual(result["repo"], query_repo)
                    self.assertEqual(result["verdict"], "BLOCKED")
                    self.assertEqual(result["findings"][0]["finding_id"], "F1")

        # Mixed-case symlink under cache root must still fail closed with PATH_CONTAINMENT.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (root / "Owner__Private-Repo").symlink_to(outside)
            with self.assertRaises(mcp_server.VerdictLookupError) as ctx:
                mcp_server.audit_verdict_get(
                    "owner/private-repo", 42, HEAD, "claude", cache_root=root
                )
            self.assertEqual(ctx.exception.code, "PATH_CONTAINMENT")

    def test_string_pr_number_matches_and_vanishing_file_during_scan_is_skipped(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            older_path = _write_fixture_artifact(
                root,
                verdict="BLOCKED",
                findings=[
                    {
                        "finding_id": "F1",
                        "severity": "P1",
                        "file": "src/auth.py",
                        "line": 15,
                        "title": "String PR number artifact survives scan",
                    }
                ],
            )
            data = json.loads(older_path.read_text(encoding="utf-8"))
            data["pr_number"] = "42"
            data["created_at"] = "2026-10-01T10:00:00Z"
            older_path.write_text(json.dumps(data), encoding="utf-8")

            # 1. Valid cached artifact with numeric string pr_number ("42") matches PR 42.
            res = mcp_server.audit_verdict_get(REPO, 42, HEAD, "claude", cache_root=root)
            self.assertTrue(res["found"])
            self.assertEqual(res["pr"], 42)
            self.assertEqual(res["verdict"], "BLOCKED")
            self.assertEqual(res["findings"][0]["finding_id"], "F1")

            # 2. If a newer candidate file disappears between directory enumeration and
            #    resolve(strict=True), lookup skips it cleanly and still returns the remaining artifact.
            vanishing_path = older_path.parent / "20261001T110000Z-claude-audit-pass.json"
            vanishing_data = dict(data, created_at="2026-10-01T11:00:00Z", verdict="PASS")
            vanishing_path.write_text(json.dumps(vanishing_data), encoding="utf-8")

            real_resolve = Path.resolve

            def _vanish_on_resolve(self_path: Path, strict: bool = False) -> Path:
                if strict and self_path.name == vanishing_path.name and self_path.exists():
                    self_path.unlink()
                return real_resolve(self_path, strict=strict)

            with patch.object(Path, "resolve", _vanish_on_resolve):
                res_after_vanish = mcp_server.audit_verdict_get(
                    REPO, 42, HEAD, "claude", cache_root=root
                )
            self.assertTrue(res_after_vanish["found"])
            self.assertEqual(res_after_vanish["verdict"], "BLOCKED")
            self.assertEqual(res_after_vanish["findings"][0]["finding_id"], "F1")

    def test_accepts_dot_prefixed_repo_names_and_rejects_dot_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "verdicts"
            root.mkdir()
            _write_fixture_artifact(
                root,
                repo="OWNER/.github",
                findings=[
                    {
                        "finding_id": "F1",
                        "severity": "P2",
                        "file": "workflows/ci.yml",
                        "line": 7,
                        "title": "Dot-prefixed repository name supported",
                    }
                ],
            )
            for query_repo in ("OWNER/.github", "owner/.github"):
                with self.subTest(query_repo=query_repo):
                    res = mcp_server.audit_verdict_get(
                        query_repo, 42, HEAD, "claude", cache_root=root
                    )
                    self.assertTrue(res["found"])
                    self.assertEqual(res["repo"], query_repo)
                    self.assertEqual(res["findings"][0]["file"], "workflows/ci.yml")

            for traversal_repo in ("OWNER/.", "OWNER/.."):
                with self.subTest(traversal_repo=traversal_repo):
                    with self.assertRaises(mcp_server.VerdictLookupError) as ctx:
                        mcp_server.audit_verdict_get(
                            traversal_repo, 42, HEAD, "claude", cache_root=root
                        )
                    self.assertEqual(ctx.exception.code, "PATH_TRAVERSAL")


class ReadOnlyMcpExpandedToolsTests(unittest.TestCase):
    def _call(self, server: mcp_server.ReadOnlyMcpServer, name: str, arguments: dict | None = None) -> dict:
        resp = server.handle_message({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": name, **({"arguments": arguments} if arguments is not None else {})}})
        assert resp is not None
        return resp

    def _err_code(self, server: mcp_server.ReadOnlyMcpServer, name: str, arguments: dict) -> str:
        res = self._call(server, name, arguments)["result"]
        self.assertTrue(res["isError"])
        return json.loads(res["content"][0]["text"])["error"]

    def test_gate_tool_aggregates_verdicts_config_and_enforces_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            verdicts, ws, outside = base / "verdicts", base / "ws", base / "outside"
            for d in (verdicts, ws, outside):
                d.mkdir()
            valid_cfg = (
                "version: 1\nproject:\n  name: demo\n  state_dir: .cache/cm\nrepositories:\n  - slug: owner/private-repo\n    default_branch: main\n"
                "audit:\n  policy_profile: solo\n  p2_round_limit: 4\nlanes:\n"
                "  codex:\n    type: audit\n    driver: local_cli\n    provider: codex\n    merge_authority: true\n    labels:\n      needs: needs-codex-audit\n      done: codex-audit-done\n      blocked: codex-audit-blocked\n    token_env:\n      - GITHUB_TOKEN\n"
                "  claude_audit:\n    type: audit\n    driver: local_cli\n    provider: claude\n    trailer_lane: claude\n    merge_authority: true\n    labels:\n      needs: needs-claude-audit\n      done: claude-audit-done\n      blocked: claude-audit-blocked\n    token_env:\n      - GITHUB_TOKEN\n"
            )
            (ws / "code-mower.yml").write_text(valid_cfg, encoding="utf-8")
            (ws / "invalid.yml").write_text("version: 1\nlanes:\n  codex:\n    merge_authority: true\n", encoding="utf-8")
            server = mcp_server.ReadOnlyMcpServer(verdict_dir=verdicts, workspace_dir=ws)
            _write_fixture_artifact(verdicts, lane_id="claude-audit", verdict="PASS", findings=[])
            pending = self._call(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD})["result"]
            self.assertFalse(pending["isError"])
            sc = pending["structuredContent"]
            self.assertTrue(sc["read_only"])
            self.assertEqual((sc["overall_verdict"], sc["passing_lanes"], sc["missing_lanes"], sc["policy"]["p2_round_limit"], sc["policy"]["blocker_severities"]), ("PENDING", ["claude"], ["codex"], 4, ["P0", "P1"]))
            # Author exclusion: codex-authored PR excludes codex so claude PASS satisfies gate.
            ex = self._call(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "builder": "codex"})["result"]["structuredContent"]
            self.assertEqual((ex["overall_verdict"], ex["excluded_lanes"], ex["passing_lanes"], ex["missing_lanes"]), ("PASS", ["codex"], ["claude"], []))
            # Invalid config, mismatched repo, and context-required config fail closed.
            self.assertEqual(self._err_code(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "invalid.yml"}), "INVALID_CONFIG")
            self.assertEqual(self._err_code(server, "gate", {"repo": "other/repo", "pr": 42, "head_sha": HEAD, "config_path": "code-mower.yml"}), "INVALID_CONFIG")
            (ws / "ctx.yml").write_text(valid_cfg + "context:\n  schema: code_mower.contextPolicy.v1\n  connection: docs\n  policy_version: v1\n  required: true\n", encoding="utf-8")
            self.assertEqual(self._err_code(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "ctx.yml"}), "CONTEXT_BOUND_ARTIFACT")
            # Active profile retains opt-in (enabled_by_default: false) merge-authority lane; author_lane drives builder exclusion.
            (ws / "prof.yml").write_text(valid_cfg + "  muse_cli:\n    type: audit\n    driver: local_cli\n    provider: muse\n    author_lane: antigravity\n    merge_authority: true\n    enabled_by_default: false\n    labels:\n      needs: needs-muse-audit\n      done: muse-audit-done\n      blocked: muse-audit-blocked\n    token_env:\n      - GITHUB_TOKEN\nprofiles:\n  recommended:\n    description: opt-in profile\n    lanes:\n      - claude_audit\n      - muse_cli\n", encoding="utf-8")
            opt_in = self._call(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "prof.yml"})["result"]["structuredContent"]
            self.assertEqual((opt_in["overall_verdict"], opt_in["passing_lanes"], opt_in["missing_lanes"]), ("PENDING", ["claude"], ["muse-cli"]))
            opt_ex = self._call(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "prof.yml", "builder": "antigravity"})["result"]["structuredContent"]
            self.assertEqual((opt_ex["overall_verdict"], opt_ex["excluded_lanes"], opt_ex["passing_lanes"], opt_ex["missing_lanes"]), ("PASS", ["muse-cli"], ["claude"], []))
            # Two required lanes colliding on the same canonical verdict lane fail closed.
            (ws / "collide.yml").write_text(valid_cfg + "  codex_two:\n    type: audit\n    driver: local_cli\n    provider: codex\n    author_lane: antigravity\n    merge_authority: true\n    labels:\n      needs: needs-codex2-audit\n      done: codex2-audit-done\n      blocked: codex2-audit-blocked\n    token_env:\n      - GITHUB_TOKEN\n", encoding="utf-8")
            self.assertEqual(self._err_code(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "collide.yml"}), "INVALID_CONFIG")
            _write_fixture_artifact(verdicts, lane_id="codex-audit", verdict="BLOCKED", findings=[{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 3, "title": "Blocker"}])
            blocked = self._call(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "code-mower.yml"})["result"]["structuredContent"]
            self.assertEqual((blocked["overall_verdict"], blocked["blocking_lanes"], blocked["passing_lanes"]), ("BLOCKED", ["codex"], ["claude"]))
            _write_fixture_artifact(verdicts, lane_id="codex-audit", verdict="PASS", findings=[])
            passed = self._call(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD})["result"]["structuredContent"]
            self.assertEqual((passed["overall_verdict"], passed["passing_lanes"], passed["blocking_lanes"], passed["missing_lanes"]), ("PASS", ["claude", "codex"], [], []))
            self.assertEqual(self._call(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "extra": 1})["error"]["code"], -32602)
            self.assertEqual(self._err_code(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "../outside/x.yml"}), "PATH_TRAVERSAL")
            ext_cfg = outside / "ext.yml"
            ext_cfg.write_text("version: 1\n", encoding="utf-8")
            (ws / "link.yml").symlink_to(ext_cfg)
            self.assertEqual(self._err_code(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "link.yml"}), "PATH_CONTAINMENT")
            (ws / "big.yml").write_bytes(b"a" * (130 * 1024))
            self.assertEqual(self._err_code(server, "gate", {"repo": REPO, "pr": 42, "head_sha": HEAD, "config_path": "big.yml"}), "INVALID_ARTIFACT")

    def test_calibration_report_tool_sanitizes_and_enforces_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reports, outside = base / "reports", base / "outside"
            (reports / "nested").mkdir(parents=True)
            outside.mkdir()
            secret, local_priv = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8", "/private/var/folders/xx/T/runner/priv"
            (reports / "scorecard.json").write_text(json.dumps({"schema": "code_mower.calibrationScorecard.v1", "suite_id": f"seeded {local_priv} {secret}", "repo": "owner/repo", "cases_total": 8, "seeded_defects_total": 6, "raw_secret_dump": f"Bearer {secret} /private/var/secret", "vendors": [{"vendor_id": "codex", "cases_evaluated": 8, "recall": 0.833333, "precision": 0.9, "clean_control_fpr": 0.0, "block_rate": 0.75, "true_positives": 5, "false_negatives": 1, "false_positives": 0, "blocking_false_positives": 0}], "cost_attribution": {"unit": "per_run", "records_total": 8, "builder_usd": None, "reviewer_usd": 1.25, "ci_infra_usd": 0.1, "measured_total_usd": 1.35, "builder_measured_count": 0, "reviewer_measured_count": 8, "ci_infra_measured_count": 8, "unmeasured_count": 8, "complete_records": 0, "incomplete_records": 8, "coverage_ratio": 0.666667}, "drift": {"baseline_compared": True, "any_invalidated": False, "any_drift_detected": False}}), encoding="utf-8")
            (reports / "nested" / "value.json").write_text(json.dumps({"mode": "code-mower-reviewer-value-report", "corpus_name": "dogfood", "source_item_count": 4, "metrics": {"profiles": {"claude": {"runs": 4, "useful_rate": 0.8, "known_blocked_caught_runs": 3, "known_blocked_missed_runs": 1, "cost_usd": 0.42}}}, "policy": {"policies": {"claude": {"recommended_role": "merge-authority"}}}}), encoding="utf-8")
            (reports / "empty_metrics.json").write_text(json.dumps({"vendors": [{"vendor_id": "codex"}]}), encoding="utf-8")
            server = mcp_server.ReadOnlyMcpServer(cache_root=base / "v", report_dir=reports)
            sc = self._call(server, "calibration_report", {"report_name": "scorecard.json"})["result"]["structuredContent"]
            self.assertTrue(sc["read_only"])
            self.assertEqual((sc["metrics"][0]["vendor_id"], sc["metrics"][0]["recall"], sc["metrics"][0]["block_rate"], sc["cost_attribution"]["builder_usd"], sc["cost_attribution"]["reviewer_usd"]), ("codex", 0.833333, 0.75, None, 1.25))
            dumped = json.dumps(sc)
            for forbidden in (secret, local_priv, "raw_secret_dump", "/private/var/secret"):
                self.assertNotIn(forbidden, dumped)
            val = self._call(server, "calibration_report", {"report_path": "nested/value.json"})["result"]["structuredContent"]
            self.assertEqual((val["metrics"][0]["vendor_id"], val["metrics"][0]["recall"], val["metrics"][0]["precision"], val["metrics"][0]["useful_rate"], val["metrics"][0]["recommended_role"]), ("claude", 0.75, None, 0.8, "merge-authority"))
            self.assertEqual(self._err_code(server, "calibration_report", {"report_name": "empty_metrics.json"}), "INVALID_ARTIFACT")
            for bad_args in ({}, {"report_name": "a.json", "report_path": "a.json"}, {"report_name": "a.json", "extra": 1}):
                self.assertEqual(self._call(server, "calibration_report", bad_args)["error"]["code"], -32602)
            for bad_rel in ("../outside/s.json", "/etc/passwd", "nested/value.json"):
                self.assertEqual(self._err_code(server, "calibration_report", {"report_name": bad_rel}), "PATH_TRAVERSAL")
            ext = outside / "s.json"
            ext.write_text('{"metrics":{"recall":1.0}}', encoding="utf-8")
            (reports / "link.json").symlink_to(ext)
            (reports / "dirlink").symlink_to(outside)
            self.assertEqual(self._err_code(server, "calibration_report", {"report_name": "link.json"}), "PATH_CONTAINMENT")
            self.assertEqual(self._err_code(server, "calibration_report", {"report_path": "dirlink/s.json"}), "PATH_CONTAINMENT")
            (reports / "huge.json").write_bytes(b" " * (mcp_server.MAX_ARTIFACT_BYTES + 16))
            self.assertEqual(self._err_code(server, "calibration_report", {"report_name": "huge.json"}), "INVALID_ARTIFACT")
            if hasattr(os, "mkfifo"):
                os.mkfifo(reports / "pipe.json")
                self.assertEqual(self._err_code(server, "calibration_report", {"report_name": "pipe.json"}), "PATH_CONTAINMENT")

    def test_policy_summary_formats_redaction_and_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            policy, legacy = root / ".code-mower/policy.yml", root / "code-mower.yml"
            policy.parent.mkdir(parents=True)
            server = mcp_server.ReadOnlyMcpServer(workspace_dir=tmp)
            secret, local = "sk-" + "a" * 22, "~/private/file"

            def call(**args) -> dict:
                reply = self._call(server, "policy_summary", {"cwd": "repo", **args})
                for forbidden in (tmp, secret, local):
                    self.assertNotIn(forbidden, json.dumps(reply))
                return reply

            def refused(code: str, **args) -> None:
                result = call(**args)["result"]
                self.assertTrue(result["isError"])
                self.assertEqual(json.loads(result["content"][0]["text"])["error"], code)

            refused("NOT_FOUND")
            policy.write_text("version: 2\npreset: solo\ngate_publisher: cloud_app\nauto_approve:\n  enabled: true\n  allowed_path_prefixes: [docs/]\n", encoding="utf-8")
            view = call()["result"]["structuredContent"]
            self.assertEqual((view["schema"], view["view_schema"]), ("code_mower.mcpPolicySummary.v1", "code_mower.policyControlKnobs.v1"))
            self.assertIs(view["read_only"], True)
            self.assertIs(view["auto_approve"]["enabled"], True)
            self.assertEqual((view["source_format"], view["gate_publisher"]), ("policy_v2", "cloud_app"))
            self.assertEqual((view["profile"]["name"], view["severities"]["blocking"]), ("solo", ["P0", "P1"]))
            legacy.write_text("version: 1\nproject: {name: demo, state_dir: .cache/cm}\nrepositories: []\nlanes: {}\n"
                              f"owner_surface: {{owner_login: {secret}}}\naudit: {{protected_paths: ['{local}']}}\n", encoding="utf-8")
            refused("INVALID_CONFIG")
            config = call(config_path="code-mower.yml")["result"]["structuredContent"]
            self.assertEqual(config["source_format"], "config_v1")
            self.assertEqual(config["gate"]["owner_login"], ["[redacted]"])
            self.assertEqual(config["protected_paths"]["paths"], ["[redacted-path]"])
            policy.unlink()
            self.assertEqual(call(cwd=str(root))["result"]["structuredContent"], config)
            for invalid in (f"version: [{secret}", "version: 1\nlanes: {}\n"):
                legacy.write_text(invalid, encoding="utf-8")
                refused("INVALID_CONFIG")
            legacy.write_bytes(b"x" * (mcp_server.code_mower_config.MAX_TRUSTED_CONFIG_BYTES + 1))
            refused("INVALID_ARTIFACT")
            policy.symlink_to(root / "missing")
            refused("INVALID_CONFIG")
            legacy.unlink()
            refused("PATH_CONTAINMENT")
            (root / "alias").symlink_to(policy.parent, target_is_directory=True)
            refused("PATH_CONTAINMENT", cwd="repo/alias")
            refused("PATH_CONTAINMENT", config_path="alias/policy.yml")
            refused("PATH_CONTAINMENT", config_path=".code-mower")
            refused("PATH_CONTAINMENT", cwd=str(root.parent.parent))
            refused("PATH_TRAVERSAL", config_path="../code-mower.yml")
            self.assertEqual(call(extra=secret)["error"]["code"], -32602)

    def test_doctor_tool_read_only_and_cwd_containment(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ws, missing_cache, outside = base / "ws", base / "missing-verdicts", base / "outside"
            ws.mkdir()
            outside.mkdir()
            secret_cmd = "ghp_" + "S3cr3tT0k3nValu31234567890"
            (ws / "code-mower.yml").write_text(f"version: 1\nlanes:\n  codex:\n    type: audit\n    driver: local_cli\n    provider: codex\n    merge_authority: true\n    provider_config:\n      command: {secret_cmd}\n  custom_lane:\n    type: audit\n    driver: local_cli\n    provider: claude\n    merge_authority: true\n    provider_config:\n      command: my-claude-bin\n", encoding="utf-8")
            server = mcp_server.ReadOnlyMcpServer(cache_root=missing_cache, workspace_dir=ws)
            with patch.object(mcp_server.shutil, "which", lambda cmd: f"/bin/{cmd}" if cmd in {"git", "my-claude-bin"} else None):
                doc = self._call(server, "doctor", {})["result"]["structuredContent"]
            self.assertTrue(doc["read_only"])
            self.assertEqual((doc["cli_version"], doc["config"]["present"], doc["providers"]["custom_lane"]["available"], doc["providers"]["codex"]["available"]), (mcp_server.__version__, True, True, False))
            self.assertFalse(missing_cache.exists())  # Strictly zero mutations.
            self.assertEqual(next(c["status"] for c in doc["checks"] if c["name"] == "provider_binaries"), "warn")
            # Optional-only local_cli config does not fail/warn provider_binaries when no local merge-authority lane is required.
            opt_ws = base / "opt_ws"
            opt_ws.mkdir()
            (opt_ws / "code-mower.yml").write_text("version: 1\nlanes:\n  muse_cli:\n    type: audit\n    driver: local_cli\n    provider: muse\n    informational: true\n    provider_config:\n      command: missing-muse\n", encoding="utf-8")
            with patch.object(mcp_server.shutil, "which", lambda _cmd: None):
                opt_doc = self._call(mcp_server.ReadOnlyMcpServer(cache_root=missing_cache, workspace_dir=opt_ws), "doctor", {})["result"]["structuredContent"]
            self.assertEqual(next(c["status"] for c in opt_doc["checks"] if c["name"] == "provider_binaries"), "pass")
            dumped = json.dumps(doc)
            for forbidden in (str(ws), str(missing_cache), secret_cmd):
                self.assertNotIn(forbidden, dumped)
            self.assertEqual(self._call(server, "doctor", {"fix": True})["error"]["code"], -32602)
            link_dir = ws / "link-dir"
            link_dir.symlink_to(outside)
            self.assertEqual(self._err_code(server, "doctor", {"cwd": str(link_dir)}), "PATH_CONTAINMENT")
            self.assertEqual(self._err_code(server, "doctor", {"cwd": "../outside"}), "PATH_TRAVERSAL")
            self.assertEqual(self._err_code(server, "doctor", {"cwd": str(outside)}), "PATH_CONTAINMENT")
            # Default workspace (when workspace_dir is None) still refuses outside directories.
            self.assertEqual(self._err_code(mcp_server.ReadOnlyMcpServer(cache_root=missing_cache), "doctor", {"cwd": str(outside)}), "PATH_CONTAINMENT")


if __name__ == "__main__":
    unittest.main()
