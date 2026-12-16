"""End-to-end wiring tests for Cloud Gate active_pr_ops (Wave 1 PR W1-E, Ref #1160)."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import io, json, sys, tempfile, threading, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from urllib.parse import unquote
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower import builder_lineage  # noqa: E402
from code_mower.github_app import (  # noqa: E402
    DB_FREE_PR_OPS_ADDENDUM, GATE_STATUS_CONTEXT, GitHubAppClient, GitHubAppConfig, GitHubAppPrOpsClient,
    InstallationTokenProvider, PROFILE_ACTIVE_PR_OPS, PermissionProfileError, PrOpsClient, QueuedTaskDispatcher,
    RawHttpResponse, Reconciler, ReconciliationCheckpoint, ReconciliationTask, RepositoryAllowlist, TaskDispatchError,
    cli as github_app_cli, compute_webhook_signature, get_profile, parse_webhook_event, policy_parity,
)
from tests.test_github_app_policy_parity import _make_pub_comment  # noqa: E402
from code_mower.p2_gate_bridge import P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX  # noqa: E402
from code_mower.p2_graduation import P2_OWNER_CHECKIN_MARKER_PREFIX  # noqa: E402
SHA_A, SHA_B, SHA_C, SCOPE_1, WEBHOOK_SECRET, DUMMY_PEM = "a" * 40, "b" * 40, "c" * 40, "bc=0 scope=1111111111111111", "test-pr-ops-webhook-secret", "dummy-pem"
def _resp(status: int, payload: Any = None) -> RawHttpResponse:
    return RawHttpResponse(status=status, headers={"content-type": "application/json"}, body=b"" if payload is None else json.dumps(payload).encode("utf-8"))
def _sample_cfg() -> dict[str, Any]:
    return {
        "merge_authority_excludes_author": True,
        "owner_surface": {"needs_owner_label": "needs-owner", "owner_decision_label": "owner-decision", "gate_override_label": "gate:override"},
        "builder_identity": {"labels": {"builder:codex": "codex", "builder:claude": "claude", "builder:antigravity": "antigravity"}, "branch_prefixes": {"antigravity/": "antigravity"}, "trailers": {"CODE_MOWER_BUILDER:codex": "codex", "CODE_MOWER_BUILDER:claude": "claude", "CODE_MOWER_BUILDER:antigravity": "antigravity"}},
        "lanes": {
            "codex": {"type": "audit", "driver": "local_cli", "provider": "codex", "merge_authority": True, "labels": {"needs": "needs-codex-audit", "done": "codex-audit-done", "blocked": "codex-audit-blocked"}},
            "claude_audit": {"type": "audit", "driver": "local_cli", "provider": "claude", "trailer_lane": "claude", "merge_authority": True, "labels": {"needs": "needs-claude-audit", "done": "claude-audit-done", "blocked": "claude-audit-blocked"}},
        },
        "profiles": {"recommended": {"lanes": ["codex", "claude_audit"]}},
    }
def _checkin_body(sha: str = SHA_A) -> str:
    return f"## Check-in\n{P2_OWNER_CHECKIN_MARKER_PREFIX} head_sha={sha} -->\n{P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX} head_sha={sha} {SCOPE_1} -->"


class FakePrOpsServer:
    def __init__(self, profile_name: str = "active_pr_ops") -> None:
        self.profile, self.prs, self.commits, self.files, self.runs, self.statuses, self.check_runs, self.comments, self.timeline, self.calls, self.fail_next, self.on_call = get_profile(profile_name), {}, {}, {}, {}, {}, {}, {}, {}, [], None, None
    def set_pr(self, repo: str, num: int, *, head_sha: str, labels: tuple[str, ...] = (), head_ref: str = "feat/demo", base_ref: str = "main", state: str = "open", commits: int = 0) -> None:
        slug, repo_obj = repo.lower(), {"id": 101, "full_name": repo.lower(), "default_branch": "main", "private": False}
        self.prs[(slug, num)] = {"number": num, "state": state, "draft": False, "commits": commits, "updated_at": "2026-12-15T12:00:00Z", "user": {"login": "dev-human"}, "labels": [{"name": lbl} for lbl in labels], "head": {"sha": head_sha, "ref": head_ref, "repo": repo_obj}, "base": {"ref": base_ref, "sha": "0" * 40, "repo": repo_obj}}
    def auth_transport(self, *_args: Any) -> RawHttpResponse:
        return _resp(201, {"token": "ghs_test_token", "expires_at": "2099-01-01T00:00:00Z", "permissions": dict(self.profile.required_permissions)})
    def api_transport(self, method: str, url: str, _headers: dict[str, str], body: bytes | None, _timeout: float) -> RawHttpResponse:
        path, payload = url.split("https://api.github.com", 1)[-1].split("?", 1)[0], json.loads(body.decode("utf-8")) if body else None
        self.calls.append((method, path, payload))
        if self.on_call is not None:
            self.on_call(method, path, payload)
        if self.fail_next and self.fail_next[0] == method and self.fail_next[1] in path:
            st, self.fail_next = self.fail_next[2], None
            return _resp(st, {"message": "injected failure"})
        parts = path.strip("/").split("/")
        slug, tail = f"{parts[1]}/{parts[2]}".lower(), parts[3:]
        if method == "GET":
            if tail[0] == "pulls":
                if len(tail) == 1:
                    return _resp(200, [p for (s, _), p in self.prs.items() if s == slug and p["state"] == "open"])
                if len(tail) == 2:
                    return _resp(200, self.prs[(slug, int(tail[1]))])
                return _resp(200, self.files.get((slug, int(tail[1])), []) if tail[2] == "files" else self.commits.get((slug, int(tail[1])), []))
            if tail[0] == "actions" and tail[1] == "runs":
                run_obj = self.runs[int(tail[2])]
                return _resp(200, {"jobs": run_obj.get("publication_jobs", [])} if len(tail) == 4 and tail[3] == "jobs" else run_obj)
            if tail[0] == "commits" and len(tail) == 3:
                sha = tail[1].lower()
                crs = self.check_runs.get((slug, sha), [])
                return _resp(200, {"total_count": len(crs), "check_runs": crs} if tail[2] == "check-runs" else (list(reversed(self.statuses.get((slug, sha), []))) if tail[2] == "statuses" else [p for (s, _), p in self.prs.items() if s == slug and p["head"]["sha"] == sha]))
            if tail[0] == "issues" and len(tail) == 3:
                return _resp(200, self.comments.get((slug, int(tail[1])), []) if tail[2] == "comments" else self.timeline.get((slug, int(tail[1])), []))
        elif method == "POST" and tail[0] == "statuses" and len(tail) == 2:
            rec = {**(payload or {}), "creator": {"login": "cm-gate[bot]"}}
            self.statuses.setdefault((slug, tail[1].lower()), []).append(rec)
            return _resp(201, rec)
        elif method == "POST" and tail[0] == "issues" and len(tail) == 3:
            if tail[2] == "labels":
                pr = self.prs[(slug, int(tail[1]))]
                seen = {it["name"].lower() for it in pr["labels"]}
                pr["labels"].extend({"name": lbl} for lbl in (payload or {}).get("labels", []) if lbl.lower() not in seen and not seen.add(lbl.lower()))
                return _resp(200, pr["labels"])
            rec = {"id": 900, "user": {"login": "cm-gate[bot]"}, "body": (payload or {}).get("body", "")}
            self.comments.setdefault((slug, int(tail[1])), []).append(rec)
            return _resp(201, rec)
        elif method == "DELETE" and tail[0] == "issues" and len(tail) == 4 and tail[2] == "labels":
            pr, target = self.prs[(slug, int(tail[1]))], unquote(tail[3]).lower()
            before = len(pr["labels"])
            pr["labels"] = [it for it in pr["labels"] if it["name"].lower() != target]
            return _resp(404, {"message": "not found"}) if len(pr["labels"]) == before else _resp(200, pr["labels"])
        return _resp(404, {"message": f"unhandled {method} {path}"})
def _make_client(server: FakePrOpsServer, *, profile_name: str, repos: tuple[str, ...] = ("acme/widget",), repo_status_contexts: dict[str, str | None] | None = None, actions_read_enabled: bool = False, shadow_status_context: str | None = None) -> GitHubAppClient:
    cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem=DUMMY_PEM, repository_allowlist=RepositoryAllowlist(repos), profile=get_profile(profile_name), app_slug="cm-gate")
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=server.auth_transport, signer=lambda _s: b"sig"), transport=server.api_transport, repo_status_contexts=repo_status_contexts, actions_read_enabled=actions_read_enabled, shadow_status_context=shadow_status_context)
class PrOpsWiringTests(unittest.TestCase):
    def test_client_policy_enforces_active_pr_ops_and_managed_bounds(self) -> None:
        srv = FakePrOpsServer("active_pr_ops")
        srv.set_pr("acme/widget", 7, head_sha=SHA_A, labels=("codex-audit-done",), commits=1)
        srv.commits[("acme/widget", 7)] = [{"sha": SHA_A, "commit": {"message": "feat\n\nCODE_MOWER_BUILDER:antigravity"}, "patch": "@@ secret @@"}]
        cli = _make_client(srv, profile_name="active_pr_ops", repos=("acme/widget", "acme/obs"), repo_status_contexts={"acme/widget": GATE_STATUS_CONTEXT, "acme/obs": None})
        self.assertIsInstance(GitHubAppPrOpsClient(cli), PrOpsClient)
        commits = cli.list_pull_commits("acme/widget", 7)
        self.assertTrue(len(commits) == 1 and "patch" not in commits[0] and cli.list_issue_events("acme/widget", 7) == [])
        cli.add_issue_labels("acme/widget", 7, ("builder:antigravity", "needs-codex-audit"))
        self.assertEqual((cli.remove_issue_label("acme/widget", 7, "codex-audit-done"), cli.remove_issue_label("acme/widget", 7, "codex-audit-done"), cli.post_managed_issue_comment("acme/widget", 7, _checkin_body())["id"]), (True, False, 900))
        bad_reqs = (
            ("POST", "/repos/acme/widget/issues/7/labels", {"labels": ["gate:override"]}), ("POST", "/repos/acme/widget/issues/7/labels", {"labels": ["bug"]}),
            ("POST", "/repos/acme/widget/issues/7/labels", {"labels": []}), ("POST", "/repos/acme/widget/issues/7/labels", {"labels": ["needs-codex-audit"], "extra": 1}),
            ("DELETE", "/repos/acme/widget/issues/7/labels/gate%3Aoverride", None), ("DELETE", "/repos/acme/widget/issues/7/labels/..%2Fpulls%2F7", None), ("DELETE", "/repos/acme/widget/issues/7/labels/bug", None), ("DELETE", "/repos/acme/widget/issues/7/labels/codex-audit-done?x=1", None),
            ("POST", "/repos/acme/widget/issues/7/comments", {"body": "arbitrary"}), ("POST", "/repos/acme/widget/issues/7/comments", {"body": _checkin_body() + "\nCODE_MOWER_DECISION: waive"}), ("POST", "/repos/acme/obs/issues/7/labels", {"labels": ["needs-codex-audit"]}), ("DELETE", "/repos/acme/obs/issues/7/labels/codex-audit-done", None),
        )
        [self.assertRaises(PermissionProfileError, cli.request, m, p, body=b) for m, p, b in bad_reqs]
        ro_reqs = (("GET", "/repos/acme/widget/pulls/7/commits", None), ("GET", "/repos/acme/widget/pulls/7/%63ommits", None), ("GET", "/repos/acme/widget/issues/7/events", None), ("GET", "/repos/acme/widget/issues/7/%65vents", None), ("POST", "/repos/acme/widget/issues/7/labels", {"labels": ["needs-codex-audit"]}), ("DELETE", "/repos/acme/widget/issues/7/labels/codex-audit-done", None), ("POST", "/repos/acme/widget/issues/7/comments", {"body": _checkin_body()}))
        for prof in ("shadow", "active"):
            s2 = FakePrOpsServer(prof)
            [self.assertRaises(PermissionProfileError, _make_client(s2, profile_name=prof).request, m, p, body=b) for m, p, b in ro_reqs]
            self.assertEqual(s2.calls, [])
    def test_webhook_and_cli_active_pr_ops_metadata_and_profile_flags(self) -> None:
        _parse = lambda pl: parse_webhook_event({"X-GitHub-Delivery": f"d-{pl.get('action')}", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(raw := json.dumps(pl).encode("utf-8"), WEBHOOK_SECRET)}, raw, secret=WEBHOOK_SECRET)  # noqa: E731
        pr, repo = {"number": 42, "head": {"sha": SHA_B}}, {"id": 101, "full_name": "acme/widget"}
        ev_sync, ev_edit, ev_lbl = _parse({"action": "synchronize", "before": SHA_A, "pull_request": pr, "repository": repo, "sender": {"login": "octocat"}}), _parse({"action": "edited", "changes": {"base": {"ref": {"from": "main"}}}, "pull_request": pr, "repository": repo}), _parse({"action": "labeled", "label": {"name": "builder:antigravity"}, "pull_request": pr, "repository": repo})
        self.assertEqual((ev_sync.action, ev_sync.previous_head_sha, ev_sync.sender_login, ev_edit.previous_base_ref, ev_lbl.label_name), ("synchronize", SHA_A, "octocat", "main", "builder:antigravity"))
        self.assertEqual(github_app_cli.build_parser().parse_args(["reconcile", "--once", "--profile", "active_pr_ops"]).profile, "active_pr_ops")
        base_env = {github_app_cli.ENV_APP_ID: "123", github_app_cli.ENV_INSTALLATION_ID: "456", github_app_cli.ENV_PRIVATE_KEY: DUMMY_PEM, github_app_cli.ENV_APP_SLUG: "cm-gate", github_app_cli.ENV_REPO_ALLOWLIST: "acme/widget"}
        self.assertTrue(github_app_cli.build_config_from_env(env={**base_env, github_app_cli.ENV_PROFILE: "active_pr_ops"}).profile is PROFILE_ACTIVE_PR_OPS and github_app_cli.build_config_from_env(env=base_env).profile.name == "shadow")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = github_app_cli.main(["profile-check", "--profile", "active_pr_ops", "--json"])
        self.assertEqual((rc, json.loads(buf.getvalue())["addendum"]["addendum_version"]), (0, DB_FREE_PR_OPS_ADDENDUM["addendum_version"]))
    def test_reconciler_wires_pr_ops_end_to_end_and_stays_read_only_on_active_shadow(self) -> None:
        srv = FakePrOpsServer("active_pr_ops")
        srv.set_pr("acme/widget", 10, head_sha=SHA_A, labels=("bug",), head_ref="feat/new-wiring", commits=1)
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_A, "commit": {"message": "feat: wire\n\nCODE_MOWER_BUILDER:antigravity"}}]
        fixed_now = datetime(2026, 12, 15, 10, 20, tzinfo=timezone.utc).timestamp()
        rec = Reconciler(_make_client(srv, profile_name="active_pr_ops"), webhook_secret=WEBHOOK_SECRET, fetch_files_metadata=False, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
        labels = lambda num: {it["name"] for it in srv.prs[("acme/widget", num)]["labels"]}  # noqa: E731
        self.assertTrue(rec.reconcile_pr("acme/widget", 10, event_action="opened").pr_ops_plan.applied)
        self.assertEqual(labels(10), {"bug", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"})
        srv.statuses[("acme/widget", SHA_A)] = [
            {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:00:00Z"},
            {"context": "code-mower/audit/claude", "state": "failure", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:00:00Z"},
        ]
        self.assertTrue(rec.reconcile_pr("acme/widget", 10, source="poll").pr_ops_plan.applied)
        self.assertEqual(labels(10), {"bug", "builder:antigravity", "codex-audit-done", "claude-audit-blocked"})
        srv.prs[("acme/widget", 10)]["head"]["sha"] = SHA_B
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_B, "commit": {"message": "feat: sync\n\nCODE_MOWER_BUILDER:antigravity"}}]
        sync_body = json.dumps({"action": "synchronize", "before": SHA_A, "pull_request": {"number": 10, "head": {"sha": SHA_B}}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode("utf-8")
        wh_res = rec.handle_webhook({"X-GitHub-Delivery": "deliv-sync-1", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(sync_body, WEBHOOK_SECRET)}, sync_body)
        self.assertEqual((wh_res.status, labels(10)), ("dispatched", {"bug", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"}))
        srv.timeline[("acme/widget", 10)] = [{"event": "base_ref_changed", "created_at": "2026-12-15T10:00:00Z"}]
        srv.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "failure", "created_at": "2026-12-15T10:00:00Z"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:05:00Z"}]
        rec.reconcile_pr("acme/widget", 10, source="poll")
        self.assertIn("codex-audit-done", labels(10))
        srv.prs[("acme/widget", 10)]["base"]["ref"] = "release/v2"
        edit_body = json.dumps({"action": "edited", "changes": {"base": {"ref": {"from": "main"}}}, "pull_request": {"number": 10, "head": {"sha": SHA_B}}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode("utf-8")
        self.assertEqual(rec.handle_webhook({"X-GitHub-Delivery": "deliv-edit-1", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(edit_body, WEBHOOK_SECRET)}, edit_body).status, "dispatched")
        after_bc = rec.reconcile_pr("acme/widget", 10, source="poll")
        self.assertEqual((labels(10), after_bc.verdict.state, "ci_failed" in after_bc.verdict.reasons), ({"bug", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"}, "failure", True))
        srv.prs[("acme/widget", 10)]["state"] = "closed"
        rec.reconcile_pr("acme/widget", 10, event_action="closed")
        srv.prs[("acme/widget", 10)]["state"] = "open"
        rec.reconcile_pr("acme/widget", 10, event_action="reopened")
        self.assertEqual(labels(10), {"bug", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"})
        srv.statuses[("acme/widget", SHA_B)].append({"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:25:00Z"})
        rec.reconcile_pr("acme/widget", 10, source="poll")
        self.assertIn("codex-audit-done", labels(10))
        srv.prs[("acme/widget", 10)]["head"]["sha"] = SHA_C
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_C, "commit": {"message": "feat: c\n\nCODE_MOWER_BUILDER:antigravity"}}]
        rec.reconcile_pr("acme/widget", 10, event_action="labeled", label_name="bug")
        rec.poll_once(force=True)
        self.assertEqual(labels(10), {"bug", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"})
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_C, "commit": {}}]
        self.assertEqual(rec.reconcile_pr("acme/widget", 10, source="poll").status, "error")
        srv.prs[("acme/widget", 10)]["commits"] = 2
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_B, "commit": {"message": "a\n\nCODE_MOWER_BUILDER:codex"}}, {"sha": SHA_C, "commit": {"message": "b\n\nCODE_MOWER_BUILDER:claude"}}]
        res_skip_c, res_poll_c = rec.reconcile_pr("acme/widget", 10, event_action="labeled", label_name="bug"), rec.reconcile_pr("acme/widget", 10, source="poll")
        self.assertEqual((res_skip_c.verdict.state, res_poll_c.verdict.state, "pr_ops_lineage_conflict" in res_skip_c.verdict.reasons, "pr_ops_lineage_conflict" in res_poll_c.verdict.reasons), ("failure", "failure", True, True))
        srv.set_pr("acme/widget", 11, head_sha=SHA_C, labels=("builder:antigravity",), head_ref="antigravity/peer", commits=1)
        srv.commits[("acme/widget", 11)] = [{"sha": SHA_C, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
        srv.statuses[("acme/widget", SHA_C)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}}]
        peer_res = rec.reconcile_pr("acme/widget", 11, source="poll")
        self.assertEqual((peer_res.verdict.state, "pr_ops_lineage_conflict" in peer_res.verdict.reasons), ("failure", True))
        srv.prs[("acme/widget", 10)]["labels"].append({"name": "gate:override"})
        srv.prs[("acme/widget", 10)]["state"] = "closed"
        srv.fail_next = ("DELETE", "/labels/", 502)
        self.assertEqual((rec.reconcile_pr("acme/widget", 10, event_action="closed").status, rec.reconcile_pr("acme/widget", 10, event_action="closed").status, labels(10)), ("error", "pr_closed", {"bug", "gate:override", "builder:antigravity"}))
        srv.set_pr("acme/widget", 12, head_sha=SHA_A, labels=("builder:claude",), head_ref="feat/handoff", commits=2)
        srv.commits[("acme/widget", 12)] = [{"sha": SHA_B, "commit": {"message": "a\n\nCODE_MOWER_BUILDER:codex"}}, {"sha": SHA_A, "commit": {"message": "b\n\nCODE_MOWER_BUILDER:claude"}}]
        ep = builder_lineage.Episode(1, "acme/widget", 12, "feat/handoff", "codex", "claude", SHA_B, SHA_A, "completed", "handoff")
        srv.comments[("acme/widget", 12)] = [{"user": {"login": "repo-owner"}, "body": builder_lineage.render(builder_lineage.Chain.from_arrivals(builder_lineage.Target("acme/widget", 12, "feat/handoff", SHA_A), (ep,)))}]
        srv.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}}]
        rec_ho = Reconciler(_make_client(srv, profile_name="active_pr_ops"), fetch_files_metadata=False, trusted_audit_creators=("audit-bot[bot]",), owner_logins=("repo-owner",), repo_configs={"acme/widget": _sample_cfg()})
        ho_res = rec_ho.reconcile_pr("acme/widget", 12, source="poll")
        self.assertEqual((ho_res.verdict.state, "independent_review_required" in ho_res.verdict.reasons), ("pending", True))
        seen_tasks: list[ReconciliationTask] = []
        q = QueuedTaskDispatcher(lambda t: seen_tasks.append(t), max_workers=1)
        try:
            with q._cond: q._active_keys.add(("acme/widget", 10, ""))  # noqa: E701
            q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=10, head_sha=SHA_B, source="webhook", delivery_id="d1", event_action="synchronize", previous_head_sha=SHA_A))
            q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=10, head_sha=SHA_B, source="webhook", delivery_id="d2", event_action="labeled", label_name="bug"))
            with q._cond: q._active_keys.add(("acme/widget", 13, ""))  # noqa: E701
            q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=13, head_sha=SHA_B, source="webhook", delivery_id="d3", event_action="opened"))
            q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=13, head_sha=SHA_B, source="webhook", delivery_id="d4", event_action="labeled", label_name="bug"))
            with q._cond: q._active_keys.discard(("acme/widget", 10, "")); q._active_keys.discard(("acme/widget", 13, "")); q._cond.notify_all()  # noqa: E701,E702
            self.assertTrue(q.wait_idle(2.0))
        finally:
            q.close(timeout=2.0)
        by_pr = {t.pr_number: t for t in seen_tasks}
        self.assertEqual((by_pr[10].event_action, by_pr[10].previous_head_sha, by_pr[10].label_name, by_pr[13].event_action), ("synchronize", SHA_A, None, "opened"))
        for prof in ("shadow", "active"):
            s_ro = FakePrOpsServer(prof); s_ro.set_pr("acme/widget", 20, head_sha=SHA_A, labels=("codex-audit-done",), head_ref="antigravity/no-ops")  # noqa: E702
            r_ro = Reconciler(_make_client(s_ro, profile_name=prof), fetch_files_metadata=False, repo_configs={"acme/widget": _sample_cfg()})
            self.assertEqual((r_ro.reconcile_pr("acme/widget", 20, event_action="synchronize", previous_head_sha=SHA_C).pr_ops_plan, [it["name"] for it in s_ro.prs[("acme/widget", 20)]["labels"]], any("/labels" in p or p.endswith("/commits") for _m, p, _b in s_ro.calls)), (None, ["codex-audit-done"], False))

    def test_pr_ops_wiring_hardening_regressions(self) -> None:
        fixed_now = datetime(2026, 12, 15, 10, 20, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as td:
            ckpt_path = Path(td) / "ckpt.json"
            srv = FakePrOpsServer("active_pr_ops")
            # 1. Missing repo_cfg fails closed (never publishes success).
            srv.set_pr("acme/widget", 30, head_sha=SHA_A, labels=("builder:antigravity",), commits=1)
            srv.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}}]
            rec_nocfg = Reconciler(_make_client(srv, profile_name="active_pr_ops"), fetch_files_metadata=False, trusted_audit_creators=("audit-bot[bot]",))
            nocfg_res = rec_nocfg.reconcile_pr("acme/widget", 30, source="poll")
            self.assertEqual((nocfg_res.verdict.state, "pr_ops_config_missing" in nocfg_res.verdict.reasons), ("pending", True))
            # 2. Duplicate/missing commit SHAs fail closed.
            rec = Reconciler(_make_client(srv, profile_name="active_pr_ops"), fetch_files_metadata=False, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, checkpoint=ReconciliationCheckpoint.load(ckpt_path), clock=lambda: fixed_now)
            srv.prs[("acme/widget", 30)]["commits"] = 2
            srv.commits[("acme/widget", 30)] = [{"sha": SHA_A, "commit": {"message": "a\n\nCODE_MOWER_BUILDER:antigravity"}}, {"sha": SHA_A, "commit": {"message": "b\n\nCODE_MOWER_BUILDER:antigravity"}}]
            self.assertEqual(rec.reconcile_pr("acme/widget", 30, source="poll").status, "error")
            # 3 & 4. Skipped label event and shared-head peer enforce all configured audit lanes.
            srv.prs[("acme/widget", 30)]["commits"] = 1
            srv.commits[("acme/widget", 30)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            skip_res = rec.reconcile_pr("acme/widget", 30, event_action="labeled", label_name="bug")
            self.assertEqual((skip_res.verdict.state, "audit_pending" in skip_res.verdict.reasons), ("pending", True))
            srv.prs[("acme/widget", 30)]["labels"] = [{"name": "builder:codex"}]
            srv.commits[("acme/widget", 30)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:codex"}}]
            srv.set_pr("acme/widget", 31, head_sha=SHA_A, labels=("builder:antigravity",), commits=1)
            srv.commits[("acme/widget", 31)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}}]
            peer_req = rec.reconcile_pr("acme/widget", 30, source="poll")
            self.assertEqual((peer_req.verdict.state, "audit_pending" in peer_req.verdict.reasons), ("pending", True))
            srv.prs[("acme/widget", 30)]["labels"] = [{"name": "builder:antigravity"}]
            srv.commits[("acme/widget", 30)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv.prs[("acme/widget", 31)]["state"] = "closed"
            # 5. Checkpoint restart preserves base-change audit floor, filters delayed publications, ignores duplicate base-change redeliveries, preserves valid post-base-change audits before polling, and rejects stale audits on base-changed shared-head peers.
            srv.prs[("acme/widget", 30)]["base"]["ref"] = "release/v3"
            srv.timeline[("acme/widget", 30)] = [{"event": "base_ref_changed", "created_at": "2026-12-15T10:00:00Z"}]
            srv.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:05:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:05:00Z"}]
            rec.reconcile_pr("acme/widget", 30, event_action="edited", previous_base_ref="main", base_ref_changed=True)
            c_del, r_del, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=30, head_sha=SHA_A, lane="codex", verdict="PASS", run_id=810, comment_id=510, created_at=int(datetime(2026, 12, 15, 10, 5, tzinfo=timezone.utc).timestamp()))
            c_del["created_at"] = "2026-12-15T10:25:00Z"
            srv.comments[("acme/widget", 30)], srv.runs[810] = [c_del], r_del
            srv.statuses[("acme/widget", SHA_A)].append({"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:25:00Z"})
            srv.files[("acme/widget", 30)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv.prs[("acme/widget", 30)]["changed_files"] = 1
            rec_restarted = Reconciler(_make_client(srv, profile_name="active_pr_ops", actions_read_enabled=True), webhook_secret=WEBHOOK_SECRET, fetch_files_metadata=True, fetch_comments_metadata=False, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, checkpoint=ReconciliationCheckpoint.load(ckpt_path), clock=lambda: fixed_now + 600)
            del_res = rec_restarted.reconcile_pr("acme/widget", 30, source="poll")
            self.assertEqual((del_res.verdict.state, "audit_pending" in del_res.verdict.reasons, "codex" in del_res.verdict.description), ("pending", True, True))
            srv.statuses[("acme/widget", SHA_A)].append({"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:25:00Z"})
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 30, source="poll").verdict.state, "success")
            srv.comments[("acme/widget", 30)] = []
            # Round-trip/second base change with lagging timeline (10:00Z < 10:25Z) fails closed on SHA_B AND when restoring earlier head SHA_A.
            srv.prs[("acme/widget", 30)]["head"]["sha"] = SHA_B
            srv.commits[("acme/widget", 30)] = [{"sha": SHA_B, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv.prs[("acme/widget", 30)]["base"]["ref"] = "release/v4"
            srv.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:28:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:28:00Z"}]
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 30, source="poll").verdict.state, "pending")
            srv.prs[("acme/widget", 30)]["head"]["sha"] = SHA_A
            srv.commits[("acme/widget", 30)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 30, source="poll").verdict.state, "pending")
            srv.statuses[("acme/widget", SHA_A)].extend([{"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:32:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:32:00Z"}])
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 30, source="poll").verdict.state, "success")
            # Round-trip base edit back to checkpointed base with lagging timeline still invalidates stale approvals.
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 30, event_action="edited", previous_base_ref="temp-base", base_ref_changed=True).verdict.state, "pending")
            srv.statuses[("acme/widget", SHA_A)].extend([{"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:35:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:35:00Z"}])
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 30, source="poll").verdict.state, "success")
            # Base-changed shared-head peer fails closed read-only; reordered webhooks cannot mask checkpointed base changes.
            srv.set_pr("acme/widget", 32, head_sha=SHA_A, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv.prs[("acme/widget", 32)]["changed_files"] = 1
            srv.files[("acme/widget", 32)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv.commits[("acme/widget", 32)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 32, source="poll").verdict.state, "success")
            srv.prs[("acme/widget", 32)]["base"]["ref"] = "release/v5"
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 30, source="poll").verdict.state, "pending")
            self.assertEqual(rec_restarted.reconcile_pr("acme/widget", 32, event_action="edited", previous_base_ref="release/v5").verdict.state, "pending")
            srv.prs[("acme/widget", 32)]["state"] = "closed"
            # 6. Post-PR-ops metadata drift forces retry before publishing gate status.
            srv.prs[("acme/widget", 30)]["labels"] = [{"name": "builder:antigravity"}]
            drifted = [False]
            def _inject_drift(m: str, p: str, _pl: Any) -> None:
                if not drifted[0] and m == "GET" and p.endswith("/pulls/30/commits"):
                    drifted[0] = True; srv.prs[("acme/widget", 30)]["draft"] = True  # noqa: E702
            srv.on_call = _inject_drift
            drift_res = rec_restarted.reconcile_pr("acme/widget", 30, source="poll")
            srv.on_call = None
            self.assertEqual((drifted[0], drift_res.verdict.state, "pr_draft" in drift_res.verdict.reasons), (True, "pending", True))
            # 7. Concurrent coalescing preserves incoming signed edited webhook through handle_webhook (poll alone would pass).
            srv.set_pr("acme/widget", 33, head_sha=SHA_B, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv.prs[("acme/widget", 33)]["changed_files"] = 1
            srv.files[("acme/widget", 33)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv.commits[("acme/widget", 33)] = [{"sha": SHA_B, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:28:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:28:00Z"}]
            entered, release = threading.Event(), threading.Event()
            def _pause_once(m: str, p: str, _pl: Any) -> None:
                if not entered.is_set() and m == "GET" and p.endswith("/pulls/33/commits"):
                    entered.set(); release.wait(2.0)  # noqa: E702
            srv.on_call = _pause_once
            out_a: list[Any] = []
            t_a = threading.Thread(target=lambda: out_a.append(rec_restarted.reconcile_pr("acme/widget", 33, source="poll")))
            t_a.start()
            self.assertTrue(entered.wait(2.0))
            wh_edit = json.dumps({"action": "edited", "changes": {"base": {"ref": {"from": "old-base"}}}, "pull_request": {"number": 33, "head": {"sha": SHA_B}}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode("utf-8")
            out_b: list[Any] = []
            t_b = threading.Thread(target=lambda: out_b.append(rec_restarted.handle_webhook({"X-GitHub-Delivery": "deliv-conc-edit", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(wh_edit, WEBHOOK_SECRET)}, wh_edit)))
            t_b.start()
            dirty_seen = False
            for _ in range(100):
                with rec_restarted._coordinator._lock:
                    if (slot := rec_restarted._coordinator._active.get(("101", 33, SHA_B))) is not None and slot.dirty:
                        dirty_seen = True
                        break
                threading.Event().wait(0.01)
            self.assertTrue(dirty_seen)
            release.set()
            t_a.join(3.0); t_b.join(3.0)  # noqa: E702
            srv.on_call = None
            posted_b_states = [pl["state"] for m, p, pl in srv.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((out_b[0].status, out_b[0].dispatch_receipt.result[0].coalesced, out_a[0].evaluation_passes >= 2, out_a[0].verdict.state, "success" not in posted_b_states, rec_restarted.reconcile_pr("acme/widget", 33, source="poll").verdict.state), ("dispatched", True, True, "pending", True, "pending"))
            srv.prs[("acme/widget", 33)]["state"] = "closed"
            # 8. P2 owner check-in comment and hold labels are requested on protected-path P2 cap.
            srv_p2 = FakePrOpsServer("active_pr_ops")
            srv_p2.set_pr("acme/widget", 40, head_sha=SHA_A, labels=("builder:antigravity", "needs-codex-audit", "needs-claude-audit"), commits=1)
            srv_p2.prs[("acme/widget", 40)]["changed_files"] = 1
            srv_p2.commits[("acme/widget", 40)] = [{"sha": SHA_A, "commit": {"message": "wf\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_p2.files[("acme/widget", 40)] = [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0}]
            srv_p2.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}]
            c_pass, r_pass, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=40, head_sha=SHA_A, lane="codex", verdict="PASS", run_id=801, comment_id=502, created_at=1797369301)
            c_blk, r_blk, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=40, head_sha=SHA_A, lane="claude", verdict="BLOCKED", run_id=800, comment_id=501, created_at=1797369300, findings=[{"finding_id": "claude:11111111111111111111", "severity": "P2", "file": ".github/workflows/ci.yml", "line": 1, "title": "minor"}])
            srv_p2.comments[("acme/widget", 40)], srv_p2.runs[800], srv_p2.runs[801] = [c_blk, c_pass], r_blk, r_pass
            p2_cfg = {**_sample_cfg(), "audit": {"p2_round_limit": 1, "protected_paths": [".github/workflows/"]}}
            p2_pol = policy_parity.RepoPolicy(p2_round_limit=1, protected_paths=(".github/workflows/",), from_default_branch_config=True)
            rec_p2 = Reconciler(_make_client(srv_p2, profile_name="active_pr_ops", actions_read_enabled=True), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_policies={"acme/widget": p2_pol}, repo_configs={"acme/widget": p2_cfg}, clock=lambda: fixed_now)
            p2_res = rec_p2.reconcile_pr("acme/widget", 40, source="poll")
            p2_lbls = {it["name"] for it in srv_p2.prs[("acme/widget", 40)]["labels"]}
            p2_res2 = rec_p2.reconcile_pr("acme/widget", 40, source="poll")
            self.assertEqual((p2_res.verdict.state, "owner_hold_label" in p2_res.verdict.reasons, p2_res.pr_ops_plan.p2_checkin_comment is not None, {"needs-owner", "owner-decision"}.issubset(p2_lbls), p2_res2.pr_ops_plan.p2_checkin_comment is None), ("pending", True, True, True, True))
            # 9. Unconsumed transitions on non-cloud_app gate_publisher or missing repo_cfg do not force drift retries.
            srv_u = FakePrOpsServer("active_pr_ops")
            srv_u.set_pr("acme/widget", 41, head_sha=SHA_A, labels=("builder:antigravity",), commits=1)
            srv_u.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}]
            rec_miss = Reconciler(_make_client(srv_u, profile_name="active_pr_ops"), fetch_files_metadata=False, repo_configs={}, clock=lambda: fixed_now)
            miss_res = rec_miss.reconcile_pr("acme/widget", 41, event_action="edited", previous_base_ref="old-base", base_ref_changed=True)
            self.assertEqual((miss_res.status, miss_res.evaluation_passes, miss_res.verdict.state, "pr_ops_config_missing" in miss_res.verdict.reasons), ("published", 1, "pending", True))
            ga_pol = policy_parity.RepoPolicy(gate_publisher="github_actions", gate_publisher_explicit=True, from_default_branch_config=True)
            rec_ga = Reconciler(_make_client(srv_u, profile_name="active_pr_ops", repos=("acme/widget", "acme/obs"), shadow_status_context="code-mower/gate-shadow"), fetch_files_metadata=False, repo_modes={"acme/widget": "active", "acme/obs": "shadow"}, shadow_status_context="code-mower/gate-shadow", repo_policies={"acme/widget": ga_pol}, repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            ga_res = rec_ga.reconcile_pr("acme/widget", 41, event_action="edited", previous_base_ref="old-base", base_ref_changed=True)
            self.assertEqual((ga_res.status, ga_res.evaluation_passes, ga_res.verdict.context, rec_ga._pending_pr_ops_transitions.get("acme/widget#41")), ("published", 1, "code-mower/gate-shadow", None))
            # 10. Late base edits during peer lookup or GET /statuses inside publish_commit_status_idempotent never POST stale success.
            srv_r = FakePrOpsServer("active_pr_ops")
            srv_r.set_pr("acme/widget", 42, head_sha=SHA_B, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv_r.prs[("acme/widget", 42)]["changed_files"] = 1
            srv_r.files[("acme/widget", 42)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_r.commits[("acme/widget", 42)] = [{"sha": SHA_B, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_r.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_r = Reconciler(_make_client(srv_r, profile_name="active_pr_ops"), webhook_secret=WEBHOOK_SECRET, fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            injected_peer_base = [False]
            def _edit_during_peer_lookup(m: str, p: str, _pl: Any) -> None:
                if not injected_peer_base[0] and m == "GET" and p == f"/repos/acme/widget/commits/{SHA_B}/pulls":
                    injected_peer_base[0] = True
                    srv_r.prs[("acme/widget", 42)]["base"]["ref"] = "release/v6"
            srv_r.on_call = _edit_during_peer_lookup
            res_peer_edit = rec_r.reconcile_pr("acme/widget", 42, source="poll")
            srv_r.on_call = None
            posted_r1 = [pl["state"] for m, p, pl in srv_r.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((injected_peer_base[0], res_peer_edit.verdict.state, "success" not in posted_r1), (True, "pending", True))
            # Now fresh audits arrive after base floor; inject concurrent edited webhook during GET /statuses right before POST.
            srv_r.statuses[("acme/widget", SHA_B)].extend([{"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:25:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:25:00Z"}])
            srv_r.calls.clear()
            get_st_seen, injected_pre_post = [0], [False]
            def _edit_during_publish_get(m: str, p: str, _pl: Any) -> None:
                if m == "GET" and p.startswith(f"/repos/acme/widget/commits/{SHA_B}/statuses"):
                    get_st_seen[0] += 1
                    if get_st_seen[0] == 2 and not injected_pre_post[0]:
                        injected_pre_post[0] = True
                        with rec_r._checkpoint_lock:
                            rec_r._merge_pr_ops_transition_locked("acme/widget#42", event_action="edited", previous_head_sha=None, previous_base_ref="temp-base", base_ref_changed=True, label_name=None)
            srv_r.on_call = _edit_during_publish_get
            res_pre_post = rec_r.reconcile_pr("acme/widget", 42, source="poll")
            srv_r.on_call = None
            posted_r2 = [pl["state"] for m, p, pl in srv_r.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((injected_pre_post[0], res_pre_post.verdict.state, "success" not in posted_r2), (True, "pending", True))
            # 11. Mixed-case Needs-* labels, zero eligible configured lanes, empty commit history mismatch, POST retry pre_post_check, late peer hold label, and base-change retry preserving fresh audits.
            srv_x = FakePrOpsServer("active_pr_ops")
            srv_x.set_pr("acme/widget", 50, head_sha=SHA_A, labels=("builder:antigravity", "Needs-Codex-Audit"), commits=1)
            srv_x.commits[("acme/widget", 50)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_x.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_x = Reconciler(_make_client(srv_x, profile_name="active_pr_ops"), fetch_files_metadata=False, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            mc_res = rec_x.reconcile_pr("acme/widget", 50, source="poll")
            self.assertEqual((mc_res.verdict.state, "audit_pending" in mc_res.verdict.reasons), ("pending", True))
            single_lane_cfg = {**_sample_cfg(), "lanes": {"codex": _sample_cfg()["lanes"]["codex"]}}
            srv_x.set_pr("acme/widget", 51, head_sha=SHA_B, labels=("builder:codex",), commits=1)
            srv_x.commits[("acme/widget", 51)] = [{"sha": SHA_B, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:codex"}}]
            srv_x.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/gemini", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_1l = Reconciler(_make_client(srv_x, profile_name="active_pr_ops"), fetch_files_metadata=False, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": single_lane_cfg}, clock=lambda: fixed_now)
            res_1l = rec_1l.reconcile_pr("acme/widget", 51, source="poll")
            self.assertEqual((res_1l.verdict.state, "no_eligible_configured_audit_lane" in res_1l.verdict.reasons), ("pending", True))
            srv_x.set_pr("acme/widget", 52, head_sha=SHA_C, labels=("builder:antigravity",), commits=0)
            srv_x.commits[("acme/widget", 52)] = []
            res_empty = rec_x.reconcile_pr("acme/widget", 52, source="poll")
            self.assertEqual((res_empty.status, res_empty.verdict.state), ("error", "pending"))
            # Status POST retry re-checks pre_post_check on retry attempt after 429.
            retry_n = [0]
            def _rl_transport(method: str, url: str, headers: Any, body: Any, timeout: float) -> RawHttpResponse:
                if method == "POST" and f"/statuses/{SHA_A}" in url:
                    retry_n[0] += 1
                    if retry_n[0] == 1:
                        return RawHttpResponse(status=429, headers={"retry-after": "0"}, body=b'{"message":"rate limit"}')
                return srv_x.api_transport(method, url, headers, body, timeout)
            cli_rl = GitHubAppClient(InstallationTokenProvider(GitHubAppConfig(app_id="123", installation_id=456, private_key_pem=DUMMY_PEM, repository_allowlist=RepositoryAllowlist(("acme/widget",)), profile=get_profile("active_pr_ops"), app_slug="cm-gate"), transport=srv_x.auth_transport, signer=lambda _s: b"sig"), transport=_rl_transport, sleep=lambda _s: None)
            aborted_pub = cli_rl.publish_commit_status_idempotent("acme/widget", SHA_A, state="success", description="ok", context=GATE_STATUS_CONTEXT, pre_post_check=lambda: retry_n[0] == 0)
            self.assertEqual((aborted_pub.action, retry_n[0]), ("aborted", 1))
            # Late peer hold-label change during primary evaluation prevents stale shared-head success.
            srv_p = FakePrOpsServer("active_pr_ops")
            for pnum in (60, 61):
                srv_p.set_pr("acme/widget", pnum, head_sha=SHA_A, labels=("builder:antigravity",), commits=1)
                srv_p.commits[("acme/widget", pnum)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_p.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_p = Reconciler(_make_client(srv_p, profile_name="active_pr_ops"), fetch_files_metadata=False, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            peer_held = [False]
            def _inject_peer_hold(m: str, p: str, _pl: Any) -> None:
                if not peer_held[0] and m == "GET" and p == "/repos/acme/widget/pulls/61/commits":
                    peer_held[0] = True
                    srv_p.prs[("acme/widget", 61)]["labels"].append({"name": "needs-owner"})
            srv_p.on_call = _inject_peer_hold
            res_peer_hold = rec_p.reconcile_pr("acme/widget", 60, source="poll")
            srv_p.on_call = None
            posted_p = [pl["state"] for m, p, pl in srv_p.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_A}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((peer_held[0], res_peer_hold.verdict.state, "success" not in posted_p), (True, "pending", True))
            # Retrying a base-change pass after transient error preserves newly completed post-floor audits.
            srv_bc = FakePrOpsServer("active_pr_ops")
            srv_bc.set_pr("acme/widget", 70, head_sha=SHA_A, labels=("builder:antigravity", "codex-audit-done"), base_ref="release/v9", commits=1)
            srv_bc.prs[("acme/widget", 70)]["changed_files"] = 1
            srv_bc.files[("acme/widget", 70)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_bc.commits[("acme/widget", 70)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_bc.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            now_box = [fixed_now]
            rec_bc = Reconciler(_make_client(srv_bc, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), trusted_audit_app_slugs=("cm-audit",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: now_box[0])
            fail_del = [True]
            orig_api = srv_bc.api_transport
            def _flaky_api(method: str, url: str, headers: Any, body: Any, timeout: float) -> RawHttpResponse:
                if fail_del[0] and method == "DELETE" and "/labels/" in url:
                    fail_del[0] = False
                    return _resp(502, {"message": "transient"})
                return orig_api(method, url, headers, body, timeout)
            rec_bc._client._transport = _flaky_api
            err_bc = rec_bc.reconcile_pr("acme/widget", 70, event_action="edited", previous_base_ref="main", base_ref_changed=True)
            self.assertEqual(err_bc.status, "error")
            now_box[0] = fixed_now + 300
            srv_bc.statuses[("acme/widget", SHA_A)].extend([{"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:22:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:22:00Z"}])
            ok_bc = rec_bc.reconcile_pr("acme/widget", 70, source="poll")
            self.assertEqual(ok_bc.verdict.state, "success")
            # Queued audit check run without started_at is preserved across base-change filtering (never discarded to publish success).
            srv_bc.check_runs[("acme/widget", SHA_A)] = [{"id": 901, "name": "code-mower/audit/codex", "status": "queued", "conclusion": None, "started_at": None, "app": {"slug": "cm-audit"}}]
            self.assertEqual(rec_bc.reconcile_pr("acme/widget", 70, source="poll").verdict.state, "pending")
            # Coalescing two distinct label events escalates to full poll reconciliation instead of dropping the first managed label.
            with rec_bc._checkpoint_lock:
                rec_bc._merge_pr_ops_transition_locked("acme/widget#71", event_action="unlabeled", previous_head_sha=None, previous_base_ref=None, base_ref_changed=False, label_name="needs-codex-audit")
                rec_bc._merge_pr_ops_transition_locked("acme/widget#71", event_action="labeled", previous_head_sha=None, previous_base_ref=None, base_ref_changed=False, label_name="bug")
                merged_lbl_t = rec_bc._pending_pr_ops_transitions.pop("acme/widget#71")
            self.assertEqual((merged_lbl_t["event_action"], merged_lbl_t["label_name"]), ("poll", None))
            # 12. GitHub-side base edit during GET /statuses (no webhook, cold PR) aborts POST and never publishes stale success.
            srv_g = FakePrOpsServer("active_pr_ops")
            srv_g.set_pr("acme/widget", 80, head_sha=SHA_B, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv_g.prs[("acme/widget", 80)]["changed_files"] = 1
            srv_g.files[("acme/widget", 80)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_g.commits[("acme/widget", 80)] = [{"sha": SHA_B, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_g.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_g = Reconciler(_make_client(srv_g, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            g_st_calls, g_edited = [0], [False]
            def _edit_live_during_publish_get(m: str, p: str, _pl: Any) -> None:
                if m == "GET" and p.startswith(f"/repos/acme/widget/commits/{SHA_B}/statuses"):
                    g_st_calls[0] += 1
                    if g_st_calls[0] == 2 and not g_edited[0]:
                        g_edited[0] = True
                        srv_g.prs[("acme/widget", 80)]["base"]["ref"] = "release/v7"
            srv_g.on_call = _edit_live_during_publish_get
            res_g = rec_g.reconcile_pr("acme/widget", 80, source="poll")
            srv_g.on_call = None
            posted_g = [pl["state"] for m, p, pl in srv_g.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((g_edited[0], res_g.verdict.state, "audit_pending" in res_g.verdict.reasons, "success" not in posted_g), (True, "pending", True, True))
            # 13. Cold peer base drift during peer snapshot preserves base-change evidence across retries and subsequent primary polls without mutating peer checkpoint state.
            srv_pb = FakePrOpsServer("active_pr_ops")
            for pnum in (81, 82):
                srv_pb.set_pr("acme/widget", pnum, head_sha=SHA_A, labels=("builder:antigravity",), base_ref="main", commits=1)
                srv_pb.prs[("acme/widget", pnum)]["changed_files"] = 1
                srv_pb.files[("acme/widget", pnum)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
                srv_pb.commits[("acme/widget", pnum)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_pb.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_pb = Reconciler(_make_client(srv_pb, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            pb_drifted = [False]
            def _drift_peer_base(m: str, p: str, _pl: Any) -> None:
                if not pb_drifted[0] and m == "GET" and p == "/repos/acme/widget/pulls/82/commits":
                    pb_drifted[0] = True
                    srv_pb.prs[("acme/widget", 82)]["base"]["ref"] = "release/v8"
            srv_pb.on_call = _drift_peer_base
            res_pb1 = rec_pb.reconcile_pr("acme/widget", 81, source="poll")
            srv_pb.on_call = None
            res_pb2 = rec_pb.reconcile_pr("acme/widget", 81, source="poll")
            posted_pb = [pl["state"] for m, p, pl in srv_pb.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_A}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((pb_drifted[0], res_pb1.verdict.state, "audit_pending" in res_pb1.verdict.reasons, res_pb2.verdict.state, "success" not in posted_pb, "acme/widget#82" in rec_pb._pr_ops_last_bases, "acme/widget#82" in rec_pb._pr_ops_base_floors), (True, "pending", True, "pending", True, False, False))
            # 14. Webhook redelivery after transient failure + reconciler restart preserves floor deduplication and fresh post-floor audits.
            srv_rd = FakePrOpsServer("active_pr_ops")
            srv_rd.set_pr("acme/widget", 83, head_sha=SHA_A, labels=("builder:antigravity", "codex-audit-done"), base_ref="release/v9", commits=1)
            srv_rd.prs[("acme/widget", 83)]["changed_files"] = 1
            srv_rd.files[("acme/widget", 83)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_rd.commits[("acme/widget", 83)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_rd.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rd_ckpt = Path(td) / "rd-ckpt.json"
            rd_now = [fixed_now]
            rec_rd = Reconciler(_make_client(srv_rd, profile_name="active_pr_ops"), webhook_secret=WEBHOOK_SECRET, fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, checkpoint=ReconciliationCheckpoint.load(rd_ckpt), clock=lambda: rd_now[0])
            rd_fail = [True]
            rd_orig = srv_rd.api_transport
            def _rd_flaky(method: str, url: str, headers: Any, body: Any, timeout: float) -> RawHttpResponse:
                if rd_fail[0] and method == "DELETE" and "/labels/" in url:
                    rd_fail[0] = False
                    return _resp(502, {"message": "transient"})
                return rd_orig(method, url, headers, body, timeout)
            rec_rd._client._transport = _rd_flaky
            wh_rd = json.dumps({"action": "edited", "changes": {"base": {"ref": {"from": "main"}}}, "pull_request": {"number": 83, "head": {"sha": SHA_A}}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode("utf-8")
            hdr_rd = {"X-GitHub-Delivery": "deliv-base-retry", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(wh_rd, WEBHOOK_SECRET)}
            with self.assertRaises(TaskDispatchError):
                rec_rd.handle_webhook(hdr_rd, wh_rd)
            rd_now[0] = fixed_now + 300
            srv_rd.statuses[("acme/widget", SHA_A)].extend([{"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:22:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:22:00Z"}])
            srv_rd.prs[("acme/widget", 83)]["labels"] = [{"name": "builder:antigravity"}, {"name": "codex-audit-done"}, {"name": "claude-audit-done"}]
            rec_rd_restarted = Reconciler(_make_client(srv_rd, profile_name="active_pr_ops"), webhook_secret=WEBHOOK_SECRET, fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, checkpoint=ReconciliationCheckpoint.load(rd_ckpt), clock=lambda: rd_now[0])
            rd_res = rec_rd_restarted.handle_webhook(hdr_rd, wh_rd)
            rd_lbls = {it["name"] for it in srv_rd.prs[("acme/widget", 83)]["labels"]}
            self.assertEqual((rd_res.status, rd_res.dispatch_receipt.result[0].verdict.state, {"codex-audit-done", "claude-audit-done"}.issubset(rd_lbls)), ("dispatched", "success", True))
            # 15. Final pre-POST recheck records base drift on later peers even when an earlier peer also drifted.
            srv_mp = FakePrOpsServer("active_pr_ops")
            for pnum in (84, 85, 86):
                srv_mp.set_pr("acme/widget", pnum, head_sha=SHA_A, labels=("builder:antigravity",), base_ref="main", commits=1)
                srv_mp.prs[("acme/widget", pnum)]["changed_files"] = 1
                srv_mp.files[("acme/widget", pnum)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
                srv_mp.commits[("acme/widget", pnum)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_mp.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_mp = Reconciler(_make_client(srv_mp, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            mp_st, mp_inj = [0], [False]
            def _mp_drift(m: str, p: str, _pl: Any) -> None:
                if m == "GET" and p.startswith(f"/repos/acme/widget/commits/{SHA_A}/statuses"):
                    mp_st[0] += 1
                    if mp_st[0] == 4 and not mp_inj[0]:
                        mp_inj[0] = True
                        srv_mp.prs[("acme/widget", 85)]["labels"].append({"name": "needs-owner"})
                        srv_mp.prs[("acme/widget", 86)]["base"]["ref"] = "release/v10"
            srv_mp.on_call = _mp_drift
            res_mp = rec_mp.reconcile_pr("acme/widget", 84, source="poll")
            srv_mp.on_call = None
            srv_mp.prs[("acme/widget", 85)]["labels"] = [{"name": "builder:antigravity"}]
            res_mp2 = rec_mp.reconcile_pr("acme/widget", 84, source="poll")
            self.assertEqual((mp_inj[0], res_mp.verdict.state, res_mp2.verdict.state, "audit_pending" in res_mp2.verdict.reasons), (True, "pending", "pending", True))
            # 16. Delayed base-edit webhook after polling preserves fresh post-floor audits/labels; newer round-trip edit still invalidates.
            srv_dl = FakePrOpsServer("active_pr_ops")
            srv_dl.set_pr("acme/widget", 87, head_sha=SHA_A, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv_dl.prs[("acme/widget", 87)]["changed_files"] = 1
            srv_dl.files[("acme/widget", 87)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_dl.commits[("acme/widget", 87)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_dl.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}]
            dl_now = [fixed_now]
            rec_dl = Reconciler(_make_client(srv_dl, profile_name="active_pr_ops"), webhook_secret=WEBHOOK_SECRET, fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: dl_now[0])
            rec_dl.reconcile_pr("acme/widget", 87, source="poll")
            srv_dl.prs[("acme/widget", 87)]["base"]["ref"] = "release/v11"
            srv_dl.timeline[("acme/widget", 87)] = [{"event": "base_ref_changed", "created_at": "2026-12-15T10:20:00Z"}]
            dl_now[0] = fixed_now + 5
            self.assertEqual(rec_dl.reconcile_pr("acme/widget", 87, source="poll").verdict.state, "pending")
            dl_now[0] = fixed_now + 120
            srv_dl.statuses[("acme/widget", SHA_A)].extend([{"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:22:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:22:00Z"}])
            self.assertEqual(rec_dl.reconcile_pr("acme/widget", 87, source="poll").verdict.state, "success")
            dl_now[0] = fixed_now + 180
            wh_delayed = json.dumps({"action": "edited", "changes": {"base": {"ref": {"from": "main"}}}, "pull_request": {"number": 87, "head": {"sha": SHA_A}, "updated_at": "2026-12-15T10:20:00Z"}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode("utf-8")
            dl_res = rec_dl.handle_webhook({"X-GitHub-Delivery": "deliv-delayed-poll", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(wh_delayed, WEBHOOK_SECRET)}, wh_delayed)
            dl_lbls = {it["name"] for it in srv_dl.prs[("acme/widget", 87)]["labels"]}
            wh_rt = json.dumps({"action": "edited", "changes": {"base": {"ref": {"from": "main"}}}, "pull_request": {"number": 87, "head": {"sha": SHA_A}, "updated_at": "2026-12-15T10:22:30Z"}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode("utf-8")
            rt_res = rec_dl.handle_webhook({"X-GitHub-Delivery": "deliv-real-rt", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(wh_rt, WEBHOOK_SECRET)}, wh_rt)
            self.assertEqual((dl_res.dispatch_receipt.result[0].verdict.state, {"codex-audit-done", "claude-audit-done"}.issubset(dl_lbls), rt_res.dispatch_receipt.result[0].verdict.state), ("success", True, "pending"))
            # 17. Peer base round-trip (checkpointed main -> discovery release -> live main) preserves observed peer drift.
            srv_prt = FakePrOpsServer("active_pr_ops")
            for pnum in (88, 89):
                srv_prt.set_pr("acme/widget", pnum, head_sha=SHA_B, labels=("builder:antigravity",), base_ref="main", commits=1)
                srv_prt.prs[("acme/widget", pnum)]["changed_files"] = 1
                srv_prt.files[("acme/widget", pnum)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
                srv_prt.commits[("acme/widget", pnum)] = [{"sha": SHA_B, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_prt.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_prt = Reconciler(_make_client(srv_prt, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            self.assertEqual(rec_prt.reconcile_pr("acme/widget", 89, source="poll").verdict.state, "success")
            srv_prt.prs[("acme/widget", 89)]["base"]["ref"] = "release/v12"
            prt_flipped = [False]
            def _prt_roundtrip(m: str, p: str, _pl: Any) -> None:
                if not prt_flipped[0] and m == "GET" and p == f"/repos/acme/widget/commits/{SHA_B}/pulls":
                    prt_flipped[0] = True
                    # Discovery sees release/v12, then before live GET /pulls/89 it flips back to main.
                    srv_prt.on_call = lambda m2, p2, _pl2: srv_prt.prs[("acme/widget", 89)]["base"].__setitem__("ref", "main") if (m2 == "GET" and p2 == "/repos/acme/widget/pulls/89") else None
            srv_prt.on_call = _prt_roundtrip
            res_prt = rec_prt.reconcile_pr("acme/widget", 88, source="poll")
            srv_prt.on_call = None
            self.assertEqual((prt_flipped[0], res_prt.verdict.state, "audit_pending" in res_prt.verdict.reasons), (True, "pending", True))
            # 18. Primary base round-trip observed during peer discovery + same-head post-POST base drift immediately invalidates head_sha.
            srv_pd = FakePrOpsServer("active_pr_ops")
            srv_pd.set_pr("acme/widget", 90, head_sha=SHA_A, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv_pd.prs[("acme/widget", 90)]["changed_files"] = 1
            srv_pd.files[("acme/widget", 90)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_pd.commits[("acme/widget", 90)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_pd.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_pd = Reconciler(_make_client(srv_pd, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            pd_rt = [False]
            def _primary_disc_rt(m: str, p: str, _pl: Any) -> None:
                if not pd_rt[0] and m == "GET" and p == f"/repos/acme/widget/commits/{SHA_A}/pulls":
                    pd_rt[0] = True
                    srv_pd.prs[("acme/widget", 90)]["base"]["ref"] = "release/v13"
                    srv_pd.on_call = lambda m2, p2, _pl2: srv_pd.prs[("acme/widget", 90)]["base"].__setitem__("ref", "main") if (m2 == "GET" and p2 == "/repos/acme/widget/pulls/90") else None
            srv_pd.on_call = _primary_disc_rt
            res_pd = rec_pd.reconcile_pr("acme/widget", 90, source="poll")
            srv_pd.on_call = None
            posted_pd = [pl["state"] for m, p, pl in srv_pd.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_A}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((pd_rt[0], res_pd.verdict.state, "audit_pending" in res_pd.verdict.reasons, "success" not in posted_pd), (True, "pending", True, True))
            # Post-POST same-head base drift immediately publishes pending on head_sha even if the retry PR fetch closes.
            srv_pp = FakePrOpsServer("active_pr_ops")
            srv_pp.set_pr("acme/widget", 91, head_sha=SHA_B, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv_pp.prs[("acme/widget", 91)]["changed_files"] = 1
            srv_pp.files[("acme/widget", 91)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_pp.commits[("acme/widget", 91)] = [{"sha": SHA_B, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_pp.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_pp = Reconciler(_make_client(srv_pp, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            pp_stage = [0]
            def _post_publish_drift(m: str, p: str, pl: Any) -> None:
                if pp_stage[0] == 0 and m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("state") == "success":
                    pp_stage[0] = 1
                    srv_pp.prs[("acme/widget", 91)]["base"]["ref"] = "release/v14"
                elif pp_stage[0] == 1 and m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("state") == "pending":
                    pp_stage[0] = 2
                    srv_pp.prs[("acme/widget", 91)]["state"] = "closed"
            srv_pp.on_call = _post_publish_drift
            res_pp = rec_pp.reconcile_pr("acme/widget", 91, source="poll")
            srv_pp.on_call = None
            posted_pp = [pl["state"] for m, p, pl in srv_pp.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((res_pp.status, pp_stage[0], posted_pp[-1]), ("pr_closed", 2, "pending"))
            # 19. Newly opened shared-head peer right before POST aborts stale gate success; earlier same-head drift invalidates standing success even if retry closes.
            srv_np = FakePrOpsServer("active_pr_ops")
            srv_np.set_pr("acme/widget", 92, head_sha=SHA_A, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv_np.prs[("acme/widget", 92)]["changed_files"] = 1
            srv_np.files[("acme/widget", 92)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_np.commits[("acme/widget", 92)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_np.statuses[("acme/widget", SHA_A)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}]
            rec_np = Reconciler(_make_client(srv_np, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            np_st, np_opened = [0], [False]
            def _open_peer_pre_post(m: str, p: str, _pl: Any) -> None:
                if m == "GET" and p.startswith(f"/repos/acme/widget/commits/{SHA_A}/statuses"):
                    np_st[0] += 1
                    if np_st[0] == 2 and not np_opened[0]:
                        np_opened[0] = True
                        srv_np.set_pr("acme/widget", 93, head_sha=SHA_A, labels=("builder:antigravity", "needs-owner"), base_ref="main", commits=1)
                        srv_np.prs[("acme/widget", 93)]["changed_files"] = 1
                        srv_np.files[("acme/widget", 93)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
                        srv_np.commits[("acme/widget", 93)] = [{"sha": SHA_A, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_np.on_call = _open_peer_pre_post
            res_np = rec_np.reconcile_pr("acme/widget", 92, source="poll")
            srv_np.on_call = None
            posted_np = [pl["state"] for m, p, pl in srv_np.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_A}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((np_opened[0], res_np.verdict.state, "owner_hold_label" in res_np.verdict.reasons, "success" not in posted_np), (True, "pending", True, True))
            # Earlier same-head drift during _reconcile_pr_ops invalidates standing gate success immediately even if retry closes.
            srv_ed = FakePrOpsServer("active_pr_ops")
            srv_ed.set_pr("acme/widget", 94, head_sha=SHA_B, labels=("builder:antigravity",), base_ref="main", commits=1)
            srv_ed.prs[("acme/widget", 94)]["changed_files"] = 1
            srv_ed.files[("acme/widget", 94)] = [{"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0}]
            srv_ed.commits[("acme/widget", 94)] = [{"sha": SHA_B, "commit": {"message": "ok\n\nCODE_MOWER_BUILDER:antigravity"}}]
            srv_ed.statuses[("acme/widget", SHA_B)] = [{"context": "ci/unit", "state": "success"}, {"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:10:00Z"}, {"context": GATE_STATUS_CONTEXT, "state": "success", "creator": {"login": "cm-gate[bot]"}}]
            rec_ed = Reconciler(_make_client(srv_ed, profile_name="active_pr_ops"), fetch_files_metadata=True, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()}, clock=lambda: fixed_now)
            ed_stage = [0]
            def _early_drift_then_close(m: str, p: str, pl: Any) -> None:
                if ed_stage[0] == 0 and m == "GET" and p == "/repos/acme/widget/pulls/94/commits":
                    ed_stage[0] = 1
                    srv_ed.prs[("acme/widget", 94)]["base"]["ref"] = "release/v15"
                elif ed_stage[0] == 1 and m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("state") == "pending":
                    ed_stage[0] = 2
                    srv_ed.prs[("acme/widget", 94)]["state"] = "closed"
            srv_ed.on_call = _early_drift_then_close
            res_ed = rec_ed.reconcile_pr("acme/widget", 94, source="poll")
            srv_ed.on_call = None
            posted_ed = [pl["state"] for m, p, pl in srv_ed.calls if m == "POST" and p == f"/repos/acme/widget/statuses/{SHA_B}" and pl and pl.get("context") == GATE_STATUS_CONTEXT]
            self.assertEqual((res_ed.status, ed_stage[0], posted_ed[-1]), ("pr_closed", 2, "pending"))
if __name__ == "__main__": unittest.main()  # noqa: E701
