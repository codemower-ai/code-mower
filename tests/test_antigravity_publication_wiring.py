from __future__ import annotations

import copy, io, json, os, shutil, subprocess, sys, tempfile, time, unittest  # noqa: E401
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from code_mower import antigravity_cli_audit_pr as ag_pr, audit_publication as pub, config as cm_config, init as cm_init, trailer_comment_labeler
from code_mower.github_app import audit_dispatch, cli as github_app_cli, reconciler
from code_mower.lane_configs import antigravity_cli as ag_lane_config

ROOT, HEAD_SHA, WF_SHA, BASE_SHA = Path(__file__).resolve().parents[1], "a" * 40, "b" * 40, "c" * 40


class _FakePubIO:
    def __init__(self) -> None:
        self.repo, self.repo_id, self.pr_number, self.head_sha, self.seal_digest = "owner/repo", 101, 42, HEAD_SHA, None
        self.comments, self.next_cid, self.pub_run_id, self.src_run_id, self.src_job_id = {}, 700, 9001, 8001, 8101
        rr = {"id": 101, "full_name": "owner/repo"}
        self._get = {"": {**rr, "default_branch": "main"}, "/pulls/42": {"number": 42, "state": "open", "base": {"ref": "main", "repo": {"id": 101}}, "head": {"sha": HEAD_SHA, "repo": {"id": 101}}}, "/actions/runs/8001": {"id": 8001, "run_attempt": 1, "path": pub.SOURCE_WORKFLOW, "event": "repository_dispatch", "head_branch": "main", "head_sha": WF_SHA, "repository": rr, "head_repository": {"id": 101}}, "/actions/runs/9001": {"id": 9001, "name": pub.WORKFLOW_NAME, "path": pub.WORKFLOW, "event": "repository_dispatch", "run_attempt": 1, "status": "completed", "conclusion": "success", "head_branch": "main", "head_sha": WF_SHA, "repository": rr, "head_repository": {"id": 101}}}

    def request(self, path: str, *, method: str = "GET", body: dict | None = None):
        if method == "GET" and path in self._get: return dict(self._get[path])  # noqa: E701
        if path == "/issues/42/comments" and method == "POST":
            cid, self.next_cid = self.next_cid, self.next_cid + 1
            self.comments[cid] = {"id": cid, "body": body["body"], "user": {"login": "github-actions[bot]"}}
            return dict(self.comments[cid])
        if path.startswith("/issues/comments/") and method == "PATCH":
            cid = int(path.rsplit("/", 1)[1]); self.comments[cid]["body"] = body["body"]; return dict(self.comments[cid])  # noqa: E702
        raise AssertionError(f"unexpected request: {method} {path}")

    def pages(self, path: str, key: str | None = None):
        if path == "/actions/runs/8001/attempts/1/jobs":
            steps = [{"name": pub.SEAL_PREFIX + self.seal_digest, "status": "completed", "conclusion": "success"}] if self.seal_digest else []
            return [{"id": 8101, "run_id": 8001, "run_attempt": 1, "name": "audit (antigravity_cli)", "runner_name": "mac-audit-1", "status": "in_progress", "steps": steps}]
        if path.startswith(f"/actions/workflows/{pub.WORKFLOW.rsplit('/', 1)[1]}/runs"): return []  # noqa: E701
        if path == "/issues/42/comments": return [dict(c) for c in self.comments.values()]  # noqa: E701
        raise AssertionError(f"unexpected pages: {path} ({key})")


class AntigravityPublicationWiringTests(unittest.TestCase):
    def test_end_to_end_stage_seal_publish_label_and_cloud_gate_extraction(self) -> None:
        for verdict_val, exp_state, exp_gate in (("pass", "done", "pass"), ("blocked", "blocked", "blocked")):
            with self.subTest(verdict=verdict_val), tempfile.TemporaryDirectory() as tmp:
                tp, io_stub = Path(tmp), _FakePubIO()
                repo_dir, stage_path = tp / "repo", tp / "stage.json"
                repo_dir.mkdir()
                findings = [{"severity": "P2", "title": "Auth check missing", "file": "auth/login.py", "line": 12, "detail": "Guard auth."}] if verdict_val == "blocked" else []
                payload = {"mode": ag_pr.DEFAULT_ANTIGRAVITY_MODE, "repo": "owner/repo", "pr_number": 42, "head_sha": HEAD_SHA, "head_sha_end": HEAD_SHA, "returncode": 0, "duration_seconds": 4.2, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": verdict_val, "summary": "Reviewed diff.", "findings": findings, "parse_failed": False}}
                senv = {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_WORKFLOW_REF": f"owner/repo/{pub.SOURCE_WORKFLOW}@refs/heads/main", "GITHUB_RUN_ID": "8001", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_NAME": "mac-audit-1", "CODE_MOWER_LOCAL_AUDIT_LANE": "antigravity_cli", "PR_HEAD_SHA": HEAD_SHA, "CODE_MOWER_AUDIT_STAGE_PATH": str(stage_path), "CODE_MOWER_VERDICT_ARTIFACT_DIR": str(tp / "verdicts")}
                orig_stage = pub.stage
                with mock.patch.dict(os.environ, senv, clear=False), mock.patch.object(ag_pr.gemini_cli_audit_pr, "fetch_pull_request", return_value={"base": {"ref": "trunk", "sha": BASE_SHA}}), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=BASE_SHA), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=BASE_SHA) as mock_base, mock.patch("code_mower.provider_runners.pr_worktree.run_git", return_value=subprocess.CompletedProcess(["git"], 0, stdout="commit\n", stderr="")), mock.patch("code_mower.provider_runners.pr_worktree.run_git_text", return_value="auth/login.py\0tmp/moved.py\0") as mock_git, mock.patch("code_mower.config.load_trusted_audit_policy", return_value=(frozenset({"P0", "P1"}), "solo")), mock.patch("code_mower.config.read_trusted_repo_config", return_value=(None, None)), mock.patch.object(ag_pr, "run_antigravity_cli_audit", return_value=payload) as mock_run, mock.patch.object(ag_pr._pr, "validate_repo_path_for_wrapper"), mock.patch.object(pub, "stage", side_effect=lambda p, *, token, lane, _o=orig_stage, _e=senv, _i=io_stub, **_: _o(p, token=token, lane=lane, env=_e, io=_i, include_structured_findings=True)), mock.patch.object(ag_pr._pr, "resolve_github_token_from_stdin_or_env", return_value="tok-123"), redirect_stdout(io.StringIO()):
                    self.assertEqual(ag_pr.main(["--read-token-from-stdin", "--repo", "owner/repo", "--pr", "42", "--repo-paths", f"owner/repo:{repo_dir}"]), 0)
                mock_git.assert_called_with(repo_dir, ["diff", "--no-renames", "--name-only", "-z", f"{BASE_SHA}...HEAD"])
                self.assertEqual((mock_base.call_args.kwargs["expected_base_sha"], mock_run.call_args.kwargs["base_ref"]), (BASE_SHA, BASE_SHA))
                staged_raw = stage_path.read_text(encoding="ascii")
                staged_digest, now_ts = pub.digest(staged_raw), max(int(time.time()), int(json.loads(staged_raw).get("created_at", 0)))
                staged_val = pub.validate(staged_raw, staged_digest, now=now_ts)
                self.assertEqual(staged_val["lane"], "antigravity_cli")
                self.assertEqual(pub.trailer(staged_val), f"<!-- ANTIGRAVITY_CLI_AUDIT_STATE: antigravity-cli-audit-{exp_state} -->")

                io_stub.seal_digest = staged_digest
                posted = pub.publish({"action": pub.EVENT, "repository": {"id": 101}, "client_payload": {"artifact": staged_raw, "digest": staged_digest, "pr_number": 42}}, {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": f"owner/repo/{pub.WORKFLOW}@refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "9001", "GITHUB_SHA": WF_SHA}, io_stub, now=now_ts, include_structured_findings=True, sleep=lambda _s: None)
                body = str(posted["body"])
                self.assertIn(f"<!-- ANTIGRAVITY_CLI_AUDIT_STATE: antigravity-cli-audit-{exp_state} -->", body)
                self.assertEqual(trailer_comment_labeler.classify_audit_comment(body, ag_lane_config.CONFIG), exp_state)

                self.assertEqual(pub.prepare_review({"action": "code-mower-local-review", "repository": {"id": 101}, "client_payload": {"pr_number": 42, "head_sha": HEAD_SHA, "lane": "antigravity_cli"}}, {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": f"owner/repo/{pub.SOURCE_WORKFLOW}@refs/heads/main", "GITHUB_RUN_ATTEMPT": "1"}, io_stub)["lane"], "antigravity_cli")
                with self.assertRaises(pub.Refused):
                    pub.prepare_review({"action": pub.CLOUD_REVIEW_EVENT, "repository": {"id": 101}, "client_payload": {"pr_number": 42, "head_sha": HEAD_SHA, "lane": "antigravity_cli"}}, {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": f"owner/repo/{pub.CLOUD_AUDIT_WORKFLOW}@refs/heads/main", "GITHUB_RUN_ATTEMPT": "1"}, io_stub)

                pub_run = io_stub.request("/actions/runs/9001")
                pub_run["publication_jobs"] = [{"run_id": 9001, "run_attempt": 1, "status": "completed", "conclusion": "success", "name": pub.receipt_name(staged_val, posted["id"]), "steps": []}]
                snap = reconciler.PullRequestSnapshot(repo="owner/repo", repo_id=101, default_branch="main", pr_number=42, head_sha=HEAD_SHA, author="octocat", state="open", draft=False, labels=(), head_ref="feat/t", base_ref="main", updated_at="2026-01-01T00:00:00Z", comments=(posted,), publication_runs={9001: pub_run})
                self.assertEqual(reconciler.extract_exact_head_audit_verdicts(snap), {"antigravity": exp_gate})

    def test_cli_shadow_mode_stays_read_only_and_guards_fail_closed(self) -> None:
        payload = {"mode": ag_pr.DEFAULT_ANTIGRAVITY_MODE, "repo": "owner/repo", "pr_number": 7, "head_sha": HEAD_SHA, "head_sha_end": HEAD_SHA, "returncode": 0, "duration_seconds": 1.0, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "pass", "summary": "ok", "findings": [], "parse_failed": False}}
        with mock.patch.dict(os.environ, {"CODE_MOWER_AUDIT_STAGE_PATH": "", "ANTIGRAVITY_AUDIT_MAX_DIFF_BYTES": "250000", "ANTIGRAVITY_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES": "500000"}, clear=False), mock.patch.object(ag_pr, "run_antigravity_cli_audit", return_value=payload) as mock_run, mock.patch.object(ag_pr, "_post_audit_comment") as mock_post, mock.patch.object(ag_pr.gemini_cli_audit_pr, "resolve_github_token", return_value="tok"), redirect_stdout(io.StringIO()):
            self.assertEqual(ag_pr.main(["--repo", "owner/repo", "--pr", "7", "--json"]), 0)
        self.assertEqual(mock_run.call_args.kwargs["max_diff_bytes"], 500000)
        mock_post.assert_not_called()
        with mock.patch.dict(os.environ, {"CODE_MOWER_AUDIT_STAGE_PATH": ""}, clear=False), mock.patch.object(ag_pr.gemini_cli_audit_pr, "resolve_github_token", return_value="tok"), mock.patch.object(ag_pr, "run_antigravity_cli_audit") as mock_never, mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(ag_pr.main(["--repo", "owner/repo", "--pr", "7", "--publication", "workflow", "--historical-calibration"]), 1)
            self.assertEqual(ag_pr.main(["--repo", "owner/repo", "--pr", "7", "--publication", "workflow"]), 1)
            self.assertEqual(ag_pr.main(["--publish-verdict-artifact", "/tmp/a.json", "--dry-run"]), 1)
        mock_never.assert_not_called()
        p2_payload = {**payload, "verdict": {"verdict": "blocked", "summary": "p2", "findings": [{"severity": "P2", "title": "minor", "file": "a.py", "line": 1}], "parse_failed": False}}
        self.assertEqual(ag_pr.format_antigravity_audit_comment(p2_payload, blocker_severities=frozenset({"P0", "P1"}))[0], "PASS")
        self.assertEqual(ag_pr.format_antigravity_audit_comment(p2_payload, blocker_severities=frozenset({"P0", "P1", "P2"}))[0], "BLOCKED")
        for bad_diag in ({"diff_truncated": True}, {}):
            verdict, trailer, body = ag_pr.format_antigravity_audit_comment({**payload, "diagnostics": bad_diag})
            self.assertEqual((verdict, trailer), ("UNKNOWN", ag_pr.STALE_TRAILER))
            self.assertIn("incomplete", body.lower())

    def test_init_enabling_antigravity_cli_emits_wrapper_workflows_and_passes_actionlint(self) -> None:
        base_cfg = cm_config.load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        default_entries = {e["path"]: e for e in cm_init.render_init_plan(base_cfg, package_mode=True, package_command="code-mower").data["generated_files"]}
        self.assertNotIn("antigravity_cli", default_entries[cm_init.LOCAL_AUDIT_WORKFLOW_PATH]["local_audit_lanes_json"])
        self.assertNotIn("needs-antigravity-cli-audit", default_entries[".github/workflows/local-audit-request.yml"]["local_audit_lane_labels_json"])

        ag_lane = {"type": "audit", "driver": "local_cli", "provider": "antigravity", "labels": {"needs": "needs-antigravity-cli-audit", "done": "antigravity-cli-audit-done", "blocked": "antigravity-cli-audit-blocked"}, "token_env": ["GITHUB_TOKEN"]}
        info_cfg = copy.deepcopy(base_cfg)
        info_cfg["lanes"]["antigravity_cli"] = {**ag_lane, "informational": True}
        info_cfg["profiles"]["recommended"]["lanes"] = ["codex", "claude_audit", "antigravity_cli"]
        info_entries = {e["path"]: e for e in cm_init.render_init_plan(info_cfg, package_mode=True, package_command="code-mower").data["generated_files"]}
        self.assertNotIn("antigravity_cli", info_entries[cm_init.LOCAL_AUDIT_WORKFLOW_PATH]["local_audit_lanes_json"])
        self.assertNotIn("local-audit-publication.yml", info_entries[".github/workflows/antigravity-cli-audit-labeler.yml"]["github_actions_workflows"])

        cfg = copy.deepcopy(base_cfg)
        cfg["lanes"]["antigravity_cli"] = {**ag_lane, "merge_authority": True, "review_hygiene": {"workflow": ".github/workflows/antigravity-cli-clear-stale.yml", "token_env": "GITHUB_TOKEN"}}
        cfg["profiles"]["recommended"]["lanes"] = ["codex", "claude_audit", "antigravity_cli"]
        plan = cm_init.render_init_plan(cfg, package_mode=True, package_command="code-mower")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "generated"
            res = cm_init.apply_init_plan(plan, out, source_root=ROOT)
            self.assertNotIn(str(out / "tools/lane_configs/antigravity_cli.py"), res["placeholder_files"])
            self.assertIn("ANTIGRAVITY_CLI_AUDIT_STATE", (out / "tools/lane_configs/antigravity_cli.py").read_text("utf-8"))
            wrapper = out / "tools/run_antigravity_audit_pr.sh"
            self.assertTrue(wrapper.is_file() and os.access(wrapper, os.X_OK))
            wtxt = wrapper.read_text("utf-8")
            self.assertNotIn("ANTIGRAVITY_CLI_USE_AMBIENT_HOME", wtxt)
            self.assertIn("antigravity-cli --read-token-from-stdin", wtxt)
            local_wf = (out / ".github/workflows/local-cli-audit.yml").read_text("utf-8")
            for needle in ("tools/run_antigravity_audit_pr.sh", "antigravity_cli:repository_dispatch", "ANTIGRAVITY_AUDIT_MAX_DIFF_BYTES", "ANTIGRAVITY_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES", "matrix.lane.lane == 'antigravity_cli'"):
                self.assertIn(needle, local_wf)
            self.assertNotIn("ANTIGRAVITY_CLI_USE_AMBIENT_HOME", local_wf)
            req_parsed = yaml.safe_load((out / ".github/workflows/local-audit-request.yml").read_text("utf-8"))
            self.assertEqual(json.loads(req_parsed["jobs"]["request"]["steps"][-1]["env"]["LOCAL_AUDIT_LANE_LABELS_JSON"])["needs-antigravity-cli-audit"], "antigravity_cli")
            self.assertIn(".github/workflows/local-audit-publication.yml", (out / ".github/workflows/antigravity-cli-audit-labeler.yml").read_text("utf-8"))
            self.assertIn("code-mower-local-review", (out / ".github/workflows/antigravity-cli-clear-stale.yml").read_text("utf-8"))
            if actionlint_bin := shutil.which("actionlint"):
                cfg_args = ["-config-file", str(ROOT / ".github/actionlint.yml")] if (ROOT / ".github/actionlint.yml").is_file() else []
                proc = subprocess.run([actionlint_bin, *cfg_args, *sorted(str(p) for p in (out / ".github/workflows").glob("*.yml"))], capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_cloud_gate_defaults_and_housekeeping_recognize_antigravity_cli(self) -> None:
        self.assertIn("antigravity", github_app_cli.DEFAULT_AUDIT_VERDICT_TRUSTED_LANES)
        self.assertIn("antigravity", audit_dispatch._lanes(github_app_cli.DEFAULT_AUDIT_VERDICT_TRUSTED_LANES))
        for name, wf in (("antigravity-cli-audit-labeler", ".github/workflows/antigravity-cli-audit-labeler.yml"), ("antigravity-cli-clear-stale", ".github/workflows/antigravity-cli-clear-stale.yml")):
            self.assertTrue(reconciler._is_internal_code_mower_check(name, app_slug="github-actions", verified_workflow_path=wf), name)

    def test_antigravity_lane_config_and_gate_opt_in_trigger_policy(self) -> None:
        self.assertIn("github-actions[bot]", ag_lane_config.CONFIG.default_authors)
        self.assertTrue(ag_lane_config.CONFIG.decision_coverage)
        self.assertEqual((ROOT / "tools/lane_configs/antigravity_cli.py").read_bytes(), (ROOT / "src/code_mower/lane_configs/antigravity_cli.py").read_bytes())

        base_cfg = cm_config.load_config(ROOT / "src/code_mower/templates/code-mower.example.yml")
        codex_entry = cm_init._gate_lane_entry("codex", base_cfg["lanes"]["codex"])
        self.assertFalse(any(k in codex_entry for k in ("needs", "enabled_by_default", "trigger_policy")))
        ag_base = {"type": "audit", "driver": "local_cli", "provider": "antigravity", "merge_authority": True, "labels": {"needs": "needs-antigravity-cli-audit", "done": "antigravity-cli-audit-done", "blocked": "antigravity-cli-audit-blocked"}, "token_env": ["GITHUB_TOKEN"]}
        ag_entry = cm_init._gate_lane_entry("antigravity_cli", {**ag_base, "enabled_by_default": False, "trigger_policy": "label"})
        self.assertIn("github-actions[bot]", ag_entry["bot_authors"])
        self.assertTrue(ag_entry["decision_coverage"])
        self.assertEqual((ag_entry["needs"], ag_entry["enabled_by_default"], ag_entry["trigger_policy"]), ("needs-antigravity-cli-audit", False, "label"))
        manual_entry = cm_init._gate_lane_entry("antigravity_cli", {**ag_base, "trigger_policy": "manual"})
        self.assertEqual((manual_entry["enabled_by_default"], manual_entry["trigger_policy"]), (False, "manual"))

        gate_tmpl = (ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2").read_text("utf-8")
        py_script = gate_tmpl.split('python3 - "${labels_file}" "${comments_file}" "${events_file}" "${pr_file}" "${audit_runs_file}" <<\'PY\'\n', 1)[1].split("\n          PY\n", 1)[0]
        py_script = "\n".join(line[10:] if line.startswith("          ") else line for line in py_script.splitlines()) + "\n"
        lanes = [
            {"id": "codex", "author_lane": "codex", "display_name": "Codex", "done": "codex-audit-done", "blocked": "codex-audit-blocked", "bot_authors": "codex-audit-bot", "authors_env": "CODEX_BOT_AUTHORS"},
            {"id": "claude_audit", "author_lane": "claude", "display_name": "Claude", "done": "claude-audit-done", "blocked": "claude-audit-blocked", "bot_authors": "claude-audit-bot", "authors_env": "CLAUDE_AUDIT_BOT_AUTHORS"},
            {**ag_entry, "bot_authors": "antigravity-cli-audit-bot"},
        ]
        pass_cmts = [
            {"id": 1, "user": {"login": "codex-audit-bot"}, "created_at": "2026-01-01T00:00:00Z", "body": f"Head SHA: `{HEAD_SHA}`\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"},
            {"id": 2, "user": {"login": "claude-audit-bot"}, "created_at": "2026-01-01T00:00:00Z", "body": f"Head SHA: `{HEAD_SHA}`\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->"},
        ]
        ag_cmt = {"id": 3, "user": {"login": "antigravity-cli-audit-bot"}, "created_at": "2026-01-01T00:00:01Z", "body": f"Head SHA: `{HEAD_SHA}`\n<!-- ANTIGRAVITY_CLI_AUDIT_STATE: antigravity-cli-audit-done -->"}

        def run_gate(pr_labels, comments, *, lane_list=lanes, audit_runs=()):
            with tempfile.TemporaryDirectory() as td:
                tp = Path(td)
                paths = [tp / n for n in ("labels.json", "comments.json", "events.json", "pr.json", "runs.json")]
                payloads = ([[{"name": x} for x in pr_labels]], [comments], [[]], {"number": 42, "user": {"login": "dev"}, "head": {"sha": HEAD_SHA, "ref": "feat/x"}, "base": {"sha": BASE_SHA, "ref": "main", "repo": {"full_name": "owner/repo"}}, "labels": [{"name": x} for x in pr_labels], "commits": 1}, list(audit_runs))
                for p, data in zip(paths, payloads, strict=True):
                    p.write_text(json.dumps(data), encoding="utf-8")
                env = {**os.environ, "GITHUB_ACTIONS": "", "GITHUB_EVENT_PATH": "", "PYTHONPATH": str(ROOT / "src"), "GITHUB_REPOSITORY": "owner/repo", "HEAD_SHA": HEAD_SHA, "PR_NUMBER": "42", "CODE_MOWER_GATE_LANES_JSON": json.dumps(lane_list), "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps({"enabled": True, "labels": {"builder:antigravity": "antigravity"}, "authors": {}, "branch_prefixes": {}, "trailers": {}}), "CODE_MOWER_OWNER_LOGIN": "owner", "CODE_MOWER_GATE_OVERRIDE_LABEL": "gate:override", "CODE_MOWER_OWNER_LABEL": "needs-owner"}
                proc = subprocess.run([sys.executable, "-c", py_script, *(str(p) for p in paths)], env=env, capture_output=True, text=True, check=True)
                return dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)

        out_not_opted = run_gate(["codex-audit-done", "claude-audit-done"], pass_cmts)
        self.assertEqual(out_not_opted["gate_state"], "success")
        out_needs = run_gate(["codex-audit-done", "claude-audit-done", "needs-antigravity-cli-audit"], pass_cmts)
        self.assertEqual(out_needs["gate_state"], "pending")
        self.assertIn("Antigravity Cli", out_needs["gate_description"])
        out_done = run_gate(["codex-audit-done", "claude-audit-done", "antigravity-cli-audit-done"], [*pass_cmts, ag_cmt])
        self.assertEqual(out_done["gate_state"], "success")
        out_verdict_no_label = run_gate(["codex-audit-done", "claude-audit-done"], [*pass_cmts, ag_cmt])
        self.assertEqual(out_verdict_no_label["gate_state"], "pending")
        out_author_excluded = run_gate(["codex-audit-done", "claude-audit-done", "builder:antigravity", "needs-antigravity-cli-audit"], pass_cmts)
        self.assertEqual(out_author_excluded["gate_state"], "success")
        manual_lanes = [lanes[0], lanes[1], {k: v for k, v in lanes[2].items() if k != "enabled_by_default"} | {"trigger_policy": "manual"}]
        self.assertEqual(run_gate(["codex-audit-done", "claude-audit-done"], pass_cmts, lane_list=manual_lanes)["gate_state"], "success")
        opt_in_only = run_gate([], [], lane_list=[lanes[2]])
        self.assertEqual((opt_in_only["gate_state"], opt_in_only["gate_description"]), ("pending", "'waiting for opt-in audit lane'"))
        in_flight_ag = [{"run": {"id": 99, "status": "in_progress", "created_at": "2026-01-01T00:00:02Z", "path": ".github/workflows/local-cli-audit.yml", "head_sha": HEAD_SHA, "pull_requests": [{"number": 42}]}, "jobs": [{"id": 100, "name": "audit (antigravity_cli)", "status": "in_progress"}], "jobs_fetch_failed": False}]
        out_inflight = run_gate(["codex-audit-done", "claude-audit-done"], pass_cmts, audit_runs=in_flight_ag)
        self.assertEqual(out_inflight["gate_state"], "pending")
        self.assertIn("audit in flight: Antigravity Cli", out_inflight["gate_description"])
        out_inflight_excluded = run_gate(["codex-audit-done", "claude-audit-done", "builder:antigravity"], pass_cmts, audit_runs=in_flight_ag)
        self.assertEqual(out_inflight_excluded["gate_state"], "success")

        # Verify unmodified v2.1.0 gate + labeler workflows with opt-in antigravity_cli match prior upgrade baselines.
        from code_mower import upgrade
        pkg_root = ROOT / "src/code_mower"
        baselines = upgrade._load_workflow_baselines(ROOT, pkg_root)
        opt_cfg = copy.deepcopy(base_cfg)
        opt_cfg["lanes"]["antigravity_cli"] = {**ag_base, "enabled_by_default": False, "trigger_policy": "label"}
        opt_cfg["profiles"]["recommended"]["lanes"] = ["codex", "claude_audit", "antigravity_cli"]
        opt_plan = cm_init.render_init_plan(opt_cfg, package_mode=True, package_command="code-mower")
        entries_by_path = {e["path"]: e for e in opt_plan.data["generated_files"]}
        gate_entry = entries_by_path[".github/workflows/code-mower-gate.yml"]
        v210_gate_raw = dict(upgrade._reconstruct_prior_workflow_templates("code-mower-gate.yml.j2", gate_tmpl, baselines))["v2.1.0"]
        v210_gate_rendered = upgrade._render_workflow_template_text(cm_init, v210_gate_raw, gate_entry, prior_version="v2.1.0", baselines=baselines)
        v210_ag_lane = next(ln for ln in json.loads(yaml.safe_load(v210_gate_rendered)["env"]["CODE_MOWER_GATE_LANES_JSON"]) if ln["id"] == "antigravity_cli")
        self.assertEqual((v210_ag_lane["decision_coverage"], v210_ag_lane["bot_authors"]), (False, "antigravity-cli-audit-bot,antigravity-cli-audit-bot[bot]"))
        self.assertFalse(any(k in v210_ag_lane for k in ("needs", "enabled_by_default", "trigger_policy")))
        match_gate = upgrade._match_prior_workflow_baseline(v210_gate_rendered, rel_path=gate_entry["path"], entry=gate_entry, init_mod=cm_init, source_root=ROOT, pkg_root=pkg_root, baselines=baselines, replace_workflows=False, builders_explicit=False, default_env_vals={}, default_crons={}, migrated_pin_vals={}, pin=None)
        self.assertIsNotNone(match_gate)
        lbl_entry = entries_by_path[".github/workflows/antigravity-cli-audit-labeler.yml"]
        lbl_tmpl = (pkg_root / "templates/workflows/trailer-comment-labeler.yml.j2").read_text("utf-8")
        v210_lbl = cm_init._render_workflow_template(lbl_tmpl, {**lbl_entry, "bot_authors": "antigravity-cli-audit-bot,antigravity-cli-audit-bot[bot]"})
        match_lbl = upgrade._match_prior_workflow_baseline(v210_lbl, rel_path=lbl_entry["path"], entry=lbl_entry, init_mod=cm_init, source_root=ROOT, pkg_root=pkg_root, baselines=baselines, replace_workflows=False, builders_explicit=False, default_env_vals={}, default_crons={}, migrated_pin_vals={}, pin=None)
        self.assertIsNotNone(match_lbl)

        # Reusable gate migration accepts legacy v2.1.0 CODE_MOWER_GATE_LANES_JSON payloads without false drift errors.
        with tempfile.TemporaryDirectory() as mig_tmp:
            mig_root = Path(mig_tmp)
            (mig_root / ".github/workflows").mkdir(parents=True)
            (mig_root / ".github/workflows/code-mower-gate.yml").write_text(v210_gate_rendered, encoding="utf-8")
            reusable_plan = cm_init.render_init_plan(opt_cfg, repo_root=mig_root, package_mode=True, package_command="code-mower", reusable_gate_ref="v2.1.0")
            reusable_gate = next(e for e in reusable_plan.data["generated_files"] if e["path"] == ".github/workflows/code-mower-gate.yml")
            self.assertEqual(reusable_gate["source"], "thin-reusable-gate-caller")

    def test_publication_rejects_mismatched_base_ref_and_missing_pr_base_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            senv = {"CODE_MOWER_AUDIT_STAGE_PATH": str(Path(tmp) / "stage.json")}
            for label, pr_base, extra_args, err_pat in (
                ("descendant_custom_base_ref", {"ref": "main", "sha": BASE_SHA}, ["--base-ref", "origin/untrusted-descendant"], "does not match PR base branch"),
                ("missing_pr_base_ref", {"ref": "", "sha": BASE_SHA}, [], "valid base.ref and base.sha"),
                ("padded_pr_base_ref", {"ref": " main ", "sha": BASE_SHA}, [], "valid base.ref and base.sha"),
                ("prefixed_pr_base_ref", {"ref": "refs/heads/main", "sha": BASE_SHA}, [], "valid base.ref and base.sha"),
            ):
                with self.subTest(case=label):
                    stderr_buf = io.StringIO()
                    with mock.patch.dict(os.environ, senv, clear=False), mock.patch.object(ag_pr.gemini_cli_audit_pr, "fetch_pull_request", return_value={"base": pr_base}), mock.patch.object(ag_pr, "run_antigravity_cli_audit") as mock_run, mock.patch.object(ag_pr._pr, "validate_repo_path_for_wrapper"), mock.patch.object(ag_pr._pr, "resolve_github_token_from_stdin_or_env", return_value="tok-123"), mock.patch("sys.stderr", stderr_buf):
                        rc = ag_pr.main(["--read-token-from-stdin", "--repo", "owner/repo", "--pr", "42", "--repo-paths", f"owner/repo:{repo_dir}", *extra_args])
                    self.assertEqual(rc, 1)
                    self.assertIn(err_pat, stderr_buf.getvalue())
                    mock_run.assert_not_called()
            # Unverified fetched descendant, stale fallback behind live branch, or unavailable live branch SHA fails closed.
            desc_sha = "d" * 40
            for case_label, fetched_sha, live_sha, err_pat in (
                ("unverified_descendant", desc_sha, BASE_SHA, "does not match PR base SHA"),
                ("stale_fallback_behind_live", BASE_SHA, desc_sha, "does not match PR base SHA"),
                ("unavailable_live_branch_sha", BASE_SHA, None, "GitHub base branch head SHA unavailable"),
            ):
                with self.subTest(case=case_label):
                    stderr_desc = io.StringIO()
                    with mock.patch.dict(os.environ, senv, clear=False), mock.patch.object(ag_pr.gemini_cli_audit_pr, "fetch_pull_request", return_value={"base": {"ref": "main", "sha": BASE_SHA}}), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=fetched_sha), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=live_sha), mock.patch.object(ag_pr, "run_antigravity_cli_audit") as mock_run_desc, mock.patch.object(ag_pr._pr, "validate_repo_path_for_wrapper"), mock.patch.object(ag_pr._pr, "resolve_github_token_from_stdin_or_env", return_value="tok-123"), mock.patch("sys.stderr", stderr_desc):
                        self.assertEqual(ag_pr.main(["--read-token-from-stdin", "--repo", "owner/repo", "--pr", "42", "--repo-paths", f"owner/repo:{repo_dir}"]), 1)
                    self.assertIn(err_pat, stderr_desc.getvalue())
                    mock_run_desc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
