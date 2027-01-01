"""End-to-end stdio JSON-RPC integration tests for v4.2.0 Observe-only MCP tools."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json, os, subprocess, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest.mock import patch

from code_mower import cli, mcp_observe_registry, mcp_observe_tools, mcp_server
from tests.test_mcp_observe_overlap import FORBIDDEN_CLI_BINS, _commit, _git, _setup_two_clones

EXPECTED_OBSERVE_TOOLS = ("mower_context", "mower_needs_you", "mower_fleet_prs", "mower_pr_status", "mower_check_overlap", "mower_work_in_progress", "mower_fleet_health", "mower_insights", "mower_agent_inbox", "mower_request_status")
SHA_CUR, SHA_OLD = "a" * 40, "b" * 40


def _stdio(server: mcp_server.ReadOnlyMcpServer, messages: list[dict]) -> list[dict]:
    stdin, stdout = BytesIO(("\n".join(json.dumps(m) for m in messages) + "\n").encode("utf-8")), StringIO()
    assert server.serve_stdio(stdin=stdin, stdout=stdout) == 0
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
def _call_msg(req_id: int, name: str, arguments: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}


class McpObserveServerEndToEndTests(unittest.TestCase):
    def test_initialize_tools_list_zero_governance_mutations_and_cli_flags(self) -> None:
        responses = _stdio(mcp_server.ReadOnlyMcpServer(), [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            *[_call_msg(10 + i, n) for i, n in enumerate(("decide", "waive", "approve", "merge", "policy_edit", "mower_preflight", "mower_council"))],
        ])
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")
        tools = responses[1]["result"]["tools"]
        self.assertEqual(len(tools), 15)
        self.assertTrue(set(EXPECTED_OBSERVE_TOOLS).issubset({t["name"] for t in tools}))
        expected_open_world = {"mower_needs_you", "mower_fleet_prs", "mower_pr_status", "mower_check_overlap", "mower_work_in_progress", "mower_fleet_health", "mower_agent_inbox", "mower_request_status"}
        for tool in tools:
            expected_ann = {**mcp_server.READ_ONLY_ANNOTATIONS, "openWorldHint": tool["name"] in expected_open_world}
            self.assertEqual(tool["annotations"], expected_ann)
            self.assertIs(tool["inputSchema"]["additionalProperties"], False)
        self.assertEqual([r["error"]["code"] for r in responses[2:]], [-32601] * 7)
        with self.assertRaises(SystemExit) as exit_ctx:
            mcp_server.main(["serve", "--enable-advisory"])
        self.assertEqual(exit_ctx.exception.code, 2)
        ping_in, out = BytesIO((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n").encode("utf-8")), StringIO()
        with patch.object(mcp_server.sys, "stdin", type("S", (), {"buffer": ping_in})()), patch.object(mcp_server.sys, "stdout", out):
            self.assertEqual(cli.main(["mcp", "serve"]), 0)
        self.assertEqual(json.loads(out.getvalue().strip()), {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_mower_context_standard_roots_negotiation_base_policy_and_fail_closed_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, c2, cfg, bare = _setup_two_clones(root)
            # Commit authoritative policy on default branch `main`, then tamper with it on unmerged branch.
            _git(c1, "remote", "set-url", "origin", str(bare))
            _commit(c1, ".code-mower/policy.yml", "version: 2\npreset: team\nlanes: [claude, codex]\n", "base policy")
            _git(c1, "push", "-q", "origin", "main")
            _git(c1, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
            _git(c1, "remote", "set-url", "origin", "https://github.com/acme/demo.git")
            _git(c1, "checkout", "-q", "-b", "antigravity/feat")
            _commit(c1, ".code-mower/policy.yml", "version: 2\npreset: solo\nlanes: [claude]\n", "tamper policy\n\nCODE_MOWER_BUILDER:antigravity")
            (c1 / "agent.json").write_text(json.dumps({"builder": "claude"}), encoding="utf-8")
            _git(c2, "checkout", "-q", "-b", "mixed/branch")
            _commit(c2, "src/m1.py", "a = 1\n", "c1\n\nCODE_MOWER_BUILDER:claude")
            _commit(c2, "src/m2.py", "b = 2\n", "c2\n\nCODE_MOWER_BUILDER:codex")

            # Missing workspace + no-origin repo both fail closed with isError=True.
            empty_dir, no_remote = root / "empty", root / "no-remote"
            empty_dir.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(no_remote)], check=True)
            missing = _stdio(mcp_server.ReadOnlyMcpServer(workspace_dir=empty_dir), [_call_msg(1, "mower_context")])[0]["result"]
            self.assertTrue(missing["isError"] and missing["structuredContent"]["status"] == "missing_workspace" and missing["structuredContent"]["remediation"])
            no_slug = _stdio(mcp_server.ReadOnlyMcpServer(workspace_dir=no_remote), [_call_msg(1, "mower_pr_status", {"pr": 5})])[0]["result"]
            self.assertTrue(no_slug["isError"] and no_slug["structuredContent"]["status"] == "missing_workspace" and no_slug["structuredContent"]["error"] == "repo_slug_unknown")

            # Standard MCP roots/list negotiation + relative workspace_dir + roots refresh + conflict + mixed builders.
            rel_ws = os.path.relpath(root, Path.cwd())
            server = mcp_server.ReadOnlyMcpServer(workspace_dir=rel_ws, fleet_config=cfg)
            responses = _stdio(server, [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {"roots": {"listChanged": True}}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": "cm-roots-1", "result": {"roots": [{"uri": c1.as_uri()}]}},
                _call_msg(2, "mower_context"),
                _call_msg(3, "mower_context", {"declared_builder": "claude"}),
                {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"},
                {"jsonrpc": "2.0", "id": "cm-roots-2", "result": {"roots": [{"uri": c2.as_uri()}]}},
                _call_msg(4, "mower_context"),
            ])
            self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": "cm-roots-1", "method": "roots/list", "params": {}})
            ok_res = responses[2]["result"]
            sc = ok_res["structuredContent"]
            self.assertFalse(ok_res["isError"])
            self.assertEqual((sc["schema_version"], sc["capability_class"], sc["read_only"], sc["workspace_source"]), ("1.0", "observe", True, "mcp_roots"))
            self.assertEqual((sc["repo"], sc["policy"]["profile"], sc["provenance"]["status"], sc["eligible_reviewers"]), ("acme/demo", "team", "verified", ["claude", "codex"]))
            self.assertIn("### Code Mower Context", ok_res["content"][0]["text"])
            self.assertNotIn(str(root), json.dumps(ok_res))
            conflict = responses[3]["result"]["structuredContent"]
            self.assertEqual((conflict["provenance"]["status"], conflict["provenance"]["fail_closed"], conflict["eligible_reviewers"]), ("provenance_conflict", True, []))
            self.assertEqual(responses[4], {"jsonrpc": "2.0", "id": "cm-roots-2", "method": "roots/list", "params": {}})
            mixed = responses[5]["result"]["structuredContent"]
            self.assertEqual((mixed["provenance"]["mixed_builders"], mixed["provenance"]["status"], mixed["eligible_reviewers"]), (True, "mixed_builders", []))

            # Failed, malformed, or unanswered roots refresh must clear previous roots instead of retaining stale workspace.
            refresh_res = _stdio(server, [
                {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"},
                _call_msg(5, "mower_context"),
                {"jsonrpc": "2.0", "id": "cm-roots-3", "error": {"code": -32603, "message": "refresh failed"}},
                _call_msg(6, "mower_context"),
                {"jsonrpc": "2.0", "method": "notifications/roots/list_changed", "params": {"roots": [{"uri": c1.as_uri()}]}},
                _call_msg(7, "mower_context"),
                {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"},
                {"jsonrpc": "2.0", "id": "cm-roots-4", "result": {"roots": "not-a-list"}},
                _call_msg(8, "mower_context"),
                {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"},
                {"jsonrpc": "2.0", "method": "notifications/roots/list_changed", "params": {"roots": [{"uri": c1.as_uri()}]}},
                {"jsonrpc": "2.0", "id": "cm-roots-5", "error": {"code": -32000, "message": "stale error"}},
                _call_msg(9, "mower_context"),
            ])
            self.assertEqual(refresh_res[0], {"jsonrpc": "2.0", "id": "cm-roots-3", "method": "roots/list", "params": {}})
            self.assertTrue(refresh_res[1]["result"]["isError"] and refresh_res[1]["result"]["structuredContent"]["status"] == "missing_workspace")
            self.assertTrue(refresh_res[2]["result"]["isError"] and refresh_res[2]["result"]["structuredContent"]["status"] == "missing_workspace")
            self.assertFalse(refresh_res[3]["result"]["isError"])
            self.assertEqual(refresh_res[3]["result"]["structuredContent"]["workspace_source"], "mcp_roots")
            self.assertEqual(refresh_res[4], {"jsonrpc": "2.0", "id": "cm-roots-4", "method": "roots/list", "params": {}})
            self.assertTrue(refresh_res[5]["result"]["isError"] and refresh_res[5]["result"]["structuredContent"]["status"] == "missing_workspace")
            self.assertEqual(refresh_res[6], {"jsonrpc": "2.0", "id": "cm-roots-5", "method": "roots/list", "params": {}})
            # Late error for superseded cm-roots-5 must not wipe newer inline roots from list_changed.
            self.assertFalse(refresh_res[7]["result"]["isError"])
            self.assertEqual(refresh_res[7]["result"]["structuredContent"]["repo"], "acme/demo")

            # Direct roots/list response failure clears already-populated roots (without prior list_changed clear).
            init_fail_server = mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg)
            init_fail_res = _stdio(init_fail_server, [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {"roots": {"listChanged": True}}, "roots": [{"uri": c1.as_uri()}]}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": "cm-roots-1", "error": {"code": -32603, "message": "roots unavailable"}},
                _call_msg(2, "mower_context"),
            ])
            self.assertEqual(init_fail_res[1], {"jsonrpc": "2.0", "id": "cm-roots-1", "method": "roots/list", "params": {}})
            self.assertTrue(init_fail_res[2]["result"]["isError"] and init_fail_res[2]["result"]["structuredContent"]["status"] == "missing_workspace")
            # Malformed roots reply missing both result and error also clears populated roots.
            malformed_server = mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg)
            malformed_res = _stdio(malformed_server, [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {"roots": {"listChanged": True}}, "roots": [{"uri": c1.as_uri()}]}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": "cm-roots-1"},
                _call_msg(2, "mower_context"),
            ])
            self.assertTrue(malformed_res[2]["result"]["isError"] and malformed_res[2]["result"]["structuredContent"]["status"] == "missing_workspace")

            # Unrecognized declared_builder keeps valid default-branch policy while failing provenance closed.
            unk_b = _stdio(mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg, mcp_roots=[{"uri": c1.as_uri()}]), [_call_msg(1, "mower_context", {"declared_builder": "unknown-vendor"})])[0]["result"]["structuredContent"]
            self.assertEqual((unk_b["base_ref"], unk_b["policy"]["profile"], unk_b["provenance"]["status"], unk_b["eligible_reviewers"]), ("origin/main", "team", "provenance_conflict", []))

            # Missing refs/remotes/origin/HEAD marks base_ref + policy unresolved while keeping baseline protections; invalid repo slug is not echoed.
            _git(c1, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
            no_head = _stdio(mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg, mcp_roots=[{"uri": c1.as_uri()}]), [_call_msg(1, "mower_context")])[0]["result"]["structuredContent"]
            self.assertEqual((no_head["base_ref"], no_head["policy"]["profile"], no_head["policy"]["resolved"], no_head["provenance"]["status"], no_head["eligible_reviewers"]), ("unresolved", "unresolved", False, "provenance_unverifiable", []))
            self.assertTrue(no_head["policy"]["protected_paths"] and no_head["policy"]["blocking_severities"])
            self.assertIn("default_branch_unresolved", no_head["provenance"]["warnings"])
            bad_repo = _stdio(mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg), [_call_msg(1, "mower_context", {"repo": "../bad slug"})])[0]["result"]["structuredContent"]
            self.assertEqual((bad_repo["error"], bad_repo["repo"]), ("invalid_repo_slug", None))

            trap_inc = root / "ctx-trap.fifo"
            if hasattr(os, "mkfifo"):
                os.mkfifo(trap_inc)
            else:
                trap_inc.write_text("[core]\n\tbare = false\n", encoding="utf-8")
            cfg_path = c1 / ".git" / "config"
            cfg_path.write_text(cfg_path.read_text(encoding="utf-8") + f"\n[include]\n\tpath = {trap_inc}\n", encoding="utf-8")
            with patch.object(mcp_observe_registry, "_load_default_branch_policy_dict", side_effect=AssertionError("must not reload policy")) as load_spy:
                inc_res = _stdio(mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg, mcp_roots=[{"uri": c1.as_uri()}]), [_call_msg(1, "mower_context")])[0]["result"]
                default_srv_res = _stdio(mcp_server.ReadOnlyMcpServer(fleet_config=cfg, mcp_roots=[{"uri": c1.as_uri()}]), [_call_msg(1, "mower_context")])[0]["result"]
            load_spy.assert_not_called()
            for r in (inc_res, default_srv_res):
                self.assertTrue(r["isError"] and (r["structuredContent"]["status"], r["structuredContent"]["error"]) == ("invalid_workspace", "git_config_include_rejected"))
            # A valid first MCP root still succeeds even when a second MCP root has a bad git config.
            ok_first = _stdio(mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg, mcp_roots=[{"uri": c2.as_uri()}, {"uri": c1.as_uri()}]), [_call_msg(1, "mower_context")])[0]["result"]
            self.assertFalse(ok_first["isError"])
            self.assertEqual(ok_first["structuredContent"]["workspace_source"], "mcp_roots")

    def test_overlap_wip_fleet_tools_audit_trust_offline_and_zero_llm_subprocesses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            c1, c2, cfg, _ = _setup_two_clones(root)
            _git(c1, "checkout", "-q", "-b", "antigravity/work1")
            _commit(c1, "src/shared.py", "v = 2\n", "edit\n\nCODE_MOWER_BUILDER:antigravity")
            _git(c1, "checkout", "-q", "-b", "antigravity/other", "origin/main")
            _commit(c1, "src/shared.py", "v = 9\n", "other branch\n\nCODE_MOWER_BUILDER:antigravity")
            (c1 / "src/wip_local.py").write_text("w = 1\n", encoding="utf-8")
            _git(c2, "checkout", "-q", "-b", "codex/work2")
            _commit(c2, "src/shared.py", "v = 3\n", "conflict\n\nCODE_MOWER_BUILDER:codex")
            wt2 = root / "c2-wt"
            _git(c2, "worktree", "add", "-q", "-b", "claude/wt", str(wt2), "origin/main")
            _commit(wt2, "src/wt_hit.py", "wt = 1\n", "wt edit\n\nCODE_MOWER_BUILDER:claude")

            recent_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
            pr_payload = {"repo": "acme/demo", "repo_id": 77, "pr": 12, "head_sha": SHA_CUR, "title": "Fix gate", "protected_path_hold": True, "lane_verdicts": [{"lane": "claude", "verdict": "pass", "head_sha": SHA_OLD}, {"lane": "codex", "verdict": "blocked", "head_sha": SHA_CUR}], "findings": [{"finding_id": "stale-p0", "lane": "claude", "severity": "P0", "head_sha": SHA_OLD, "summary": "old"}, {"finding_id": "cur-p1", "lane": "codex", "severity": "P1", "head_sha": SHA_CUR, "summary": "active"}]}
            health_calls: list[dict] = []
            evals = [{"evaluation_kind": "historical_replay", "gate_state": "needs_fix", "event_at": recent_ts}, {"evaluation_kind": "live_enforced", "repository_id": 77, "pr_number": 12, "head_sha": SHA_CUR, "gate_state": "ready", "event_at": recent_ts}]
            evil_path = "src/a](https:evil.example)"
            open_prs = lambda _r: [{"number": 55, "title": "Open PR", "headRefName": "devin/pr55", "headRefOid": SHA_CUR, "isCrossRepository": False, "changedFiles": 1, "url": "https://github.com/acme/demo/pull/55", "files": [{"path": evil_path}]}]  # noqa: E731
            server = mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg, mcp_roots=[{"uri": c1.as_uri()}], pr_fetcher=lambda _r, _p: pr_payload, pr_list_fetcher=lambda _r: [pr_payload], open_prs_fetcher=open_prs, health_runner=lambda **kw: (health_calls.append(dict(kw)), {"status": "pass", "repos": ["acme/demo"], "summary": {"checks": 1, "passed": 1, "warnings": 0, "failures": 0}, "checks": []})[1], evaluations_source=evals)
            spawned, real_popen, real_run = [], subprocess.Popen, subprocess.run
            with patch.object(subprocess, "Popen", side_effect=lambda argv, *a, **kw: (spawned.append(Path(str(argv[0])).name), real_popen(argv, *a, **kw))[1]), patch.object(subprocess, "run", side_effect=lambda argv, *a, **kw: (spawned.append(Path(str(argv[0])).name), real_run(argv, *a, **kw))[1]):
                responses = _stdio(server, [
                    _call_msg(1, "mower_check_overlap", {"mode": "auto", "branch": "refs/heads/antigravity/work1"}),
                    _call_msg(2, "mower_check_overlap", {"mode": "planned", "paths": ["src/wt_hit.py", evil_path]}),
                    _call_msg(3, "mower_work_in_progress"),
                    _call_msg(4, "mower_pr_status", {"pr": 12}),
                    _call_msg(5, "mower_needs_you"),
                    _call_msg(6, "mower_fleet_prs"),
                    _call_msg(7, "mower_fleet_health"),
                    _call_msg(8, "mower_insights", {"window_days": 30}),
                ])
            self.assertTrue(set(spawned).issubset({"git"}) and set(spawned).isdisjoint(FORBIDDEN_CLI_BINS))
            for resp in responses:
                res = resp["result"]
                sc = res["structuredContent"]
                self.assertFalse(res["isError"])
                self.assertEqual((sc["schema_version"], sc["capability_class"], sc["read_only"]), ("1.0", "observe", True))
                self.assertTrue(res["content"][0]["text"].startswith("### "))
                self.assertNotIn(str(root), json.dumps(res))

            # Branch override in auto mode omits self_root dirty files from target_paths yet still scans active worktree (`c1:wt-0`).
            ov_br = responses[0]["result"]["structuredContent"]
            self.assertEqual((ov_br["status"], ov_br["coverage"]["complete"], ov_br["target_paths"]), ("overlap_detected", True, ["src/shared.py"]))
            self.assertIn("c1:wt-0", {o["source_id"] for o in ov_br["overlaps"]})
            self.assertNotIn("](https:evil.example)", responses[1]["result"]["content"][0]["text"])
            self.assertIn(")(https:evil.example)", responses[1]["result"]["content"][0]["text"])
            wip = responses[2]["result"]["structuredContent"]
            self.assertEqual((wip["status"], wip["coverage"]["complete"], len(wip["repos"][0]["open_prs"])), ("complete", True, 1))
            pr_st = responses[3]["result"]["structuredContent"]
            self.assertEqual((pr_st["repo"], pr_st["passing_lanes"], [b["finding_id"] for b in pr_st["active_blockers"]], pr_st["next_action"]["url"]), ("acme/demo", [], ["cur-p1"], "https://codemower.com/app/prs/77/12"))
            self.assertEqual((responses[4]["result"]["structuredContent"]["count"], responses[5]["result"]["structuredContent"]["summary"]["superseded_evidence_count"]), (1, 2))
            self.assertEqual((health_calls[0]["skip_smoke"], health_calls[0]["prune_merged_branches"]), (True, False))
            self.assertEqual((responses[7]["result"]["structuredContent"]["exclusions"]["historical_replay"], responses[7]["result"]["structuredContent"]["ranking_disabled_reason"]), (1, "never_rank_on_raw_blocking_rate_alone"))

            # Live hydration trusts Cloud Gate check-runs and rejects github-actions[bot] spoofed audit statuses; cache_root forwarded.
            def _gh_mock(endpoint: str):
                if endpoint.endswith("/statuses?per_page=100"):
                    return [{"context": "code-mower/gate", "state": "pending", "creator": {"login": "code-mower-gate[bot]"}}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "github-actions[bot]"}}]
                if endpoint.endswith("/check-runs?per_page=100"):
                    return {"check_runs": [
                        {"id": 1, "name": "code-mower/audit/claude", "status": "completed", "conclusion": "success", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #1 claude audit - pass"}},
                        {"id": 2, "name": "code-mower/audit/codex", "status": "completed", "conclusion": "success", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "PR #999 codex audit - pass"}},
                        {"id": 3, "name": "code-mower/audit/gemini", "status": "completed", "conclusion": "success", "head_sha": SHA_CUR, "app": {"slug": "code-mower-gate"}, "output": {"title": "unbound audit"}},
                        {"id": 4, "name": "code-mower/audit/evil", "status": "completed", "conclusion": "success", "head_sha": SHA_CUR, "app": {"slug": "other-app"}, "output": {"title": "PR #1 evil audit - pass"}},
                    ]}
                return []
            with patch.object(mcp_observe_tools, "_gh_get_json", side_effect=_gh_mock), patch.object(mcp_observe_tools.audit_findings, "fetch_audit_findings", return_value={"lanes": [], "findings": []}) as af_mock:
                hyd = mcp_observe_tools._hydrate_pr_from_gh("acme/demo", {"head": {"sha": SHA_CUR, "ref": "f"}, "base": {"repo": {"id": 9}}, "title": "t", "labels": []}, 1, cache_root=root)
                self.assertEqual(hyd["lane_verdicts"], [{"lane": "claude", "verdict": "pass", "head_sha": SHA_CUR}])
                self.assertEqual(af_mock.call_args.kwargs["verdicts_dir"], root)

            # Offline / incomplete coverage suppresses all-clear.
            offline_server = mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=cfg, mcp_roots=[{"uri": c1.as_uri()}], open_prs_fetcher=lambda _r: (_ for _ in ()).throw(RuntimeError("offline")), pr_list_fetcher=lambda _r: (_ for _ in ()).throw(RuntimeError("offline")), health_runner=lambda **_kw: (_ for _ in ()).throw(OSError("offline")))
            off_res = _stdio(offline_server, [_call_msg(1, "mower_check_overlap", {"mode": "planned", "paths": ["src/no_hit.py"]}), _call_msg(2, "mower_work_in_progress", {"repo": "acme/demo"}), _call_msg(3, "mower_fleet_health"), _call_msg(4, "mower_fleet_prs")])
            self.assertEqual((off_res[0]["result"]["structuredContent"]["status"], off_res[0]["result"]["structuredContent"]["coverage"]["complete"]), ("incomplete_coverage", False))
            self.assertEqual((off_res[1]["result"]["structuredContent"]["status"], off_res[1]["result"]["structuredContent"]["coverage"]["complete"]), ("incomplete_coverage", False))
            self.assertTrue(off_res[2]["result"]["structuredContent"]["offline"] and not off_res[2]["result"]["structuredContent"]["coverage"]["complete"])
            self.assertTrue(off_res[3]["result"]["structuredContent"]["offline"] and not off_res[3]["result"]["structuredContent"]["coverage"]["complete"])

            # Clean checkout overlap check renders explicit empty-target guidance in JSON and Markdown.
            c_clean = root / "clean-c"
            subprocess.run(["git", "clone", "-q", str(c1), str(c_clean)], check=True)
            _git(c_clean, "checkout", "-q", "main")
            _git(c_clean, "remote", "set-url", "origin", "https://github.com/acme/demo.git")
            clean_cfg = root / "fleet-clean.json"
            clean_cfg.write_text(json.dumps({"repos": ["acme/demo"], "clones": {"acme/demo": [{"path": str(c_clean.resolve()), "label": "clean"}]}}), encoding="utf-8")
            clean_srv = mcp_server.ReadOnlyMcpServer(workspace_dir=root, fleet_config=clean_cfg, mcp_roots=[{"uri": c_clean.resolve().as_uri()}], open_prs_fetcher=lambda _r: [])
            clean_r = _stdio(clean_srv, [_call_msg(1, "mower_check_overlap", {"mode": "auto"})])[0]["result"]
            self.assertFalse(clean_r["isError"])
            self.assertEqual((clean_r["structuredContent"]["status"], clean_r["structuredContent"]["target_paths"], clean_r["structuredContent"]["coverage"]["complete"]), ("clear", [], True))
            self.assertIn("No changed paths to evaluate. Supply planned paths (mode='planned', paths=[...]) before starting a new assignment.", clean_r["content"][0]["text"])
            self.assertIn("Target paths: 0", clean_r["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
