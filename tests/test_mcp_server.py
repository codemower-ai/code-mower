"""Unit tests for the strictly read-only MCP `audit_verdict_get` server."""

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
        self.assertEqual([tool["name"] for tool in tools], ["audit_verdict_get"])
        self.assertTrue(tools[0]["annotations"]["readOnlyHint"])
        self.assertFalse(tools[0]["annotations"]["destructiveHint"])

        # Mutation or unknown tool calls are rejected.
        for tool_name in ("decide", "merge_pr", "dispatch_lane", "audit_verdict_write"):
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
                [t["name"] for t in responses[2]["result"]["tools"]], ["audit_verdict_get"]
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


if __name__ == "__main__":
    unittest.main()
