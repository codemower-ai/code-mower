"""End-to-end wiring tests for Cloud Gate active_pr_ops (Wave 1 PR W1-E, Ref #1160)."""
from __future__ import annotations

from contextlib import redirect_stdout
import io, json, sys, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from urllib.parse import unquote
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower.github_app import (  # noqa: E402
    DB_FREE_PR_OPS_ADDENDUM, GATE_STATUS_CONTEXT, GitHubAppClient, GitHubAppConfig, GitHubAppPrOpsClient,
    InstallationTokenProvider, PROFILE_ACTIVE_PR_OPS, PermissionProfileError, PrOpsClient, QueuedTaskDispatcher,
    RawHttpResponse, Reconciler, ReconciliationTask, RepositoryAllowlist, cli as github_app_cli,
    compute_webhook_signature, get_profile, parse_webhook_event,
)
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
        self.profile, self.prs, self.commits, self.statuses, self.comments, self.timeline, self.calls, self.fail_next = get_profile(profile_name), {}, {}, {}, {}, {}, [], None

    def set_pr(self, repo: str, num: int, *, head_sha: str, labels: tuple[str, ...] = (), head_ref: str = "feat/demo", base_ref: str = "main", state: str = "open", commits: int = 0) -> None:
        slug, repo_obj = repo.lower(), {"id": 101, "full_name": repo.lower(), "default_branch": "main", "private": False}
        self.prs[(slug, num)] = {"number": num, "state": state, "draft": False, "commits": commits, "updated_at": "2026-12-15T12:00:00Z", "user": {"login": "dev-human"}, "labels": [{"name": lbl} for lbl in labels], "head": {"sha": head_sha, "ref": head_ref, "repo": repo_obj}, "base": {"ref": base_ref, "sha": "0" * 40, "repo": repo_obj}}

    def auth_transport(self, *_args: Any) -> RawHttpResponse:
        return _resp(201, {"token": "ghs_test_token", "expires_at": "2099-01-01T00:00:00Z", "permissions": dict(self.profile.required_permissions)})

    def api_transport(self, method: str, url: str, _headers: dict[str, str], body: bytes | None, _timeout: float) -> RawHttpResponse:
        path, payload = url.split("https://api.github.com", 1)[-1].split("?", 1)[0], json.loads(body.decode("utf-8")) if body else None
        self.calls.append((method, path, payload))
        if self.fail_next and self.fail_next[0] == method and self.fail_next[1] in path:
            st = self.fail_next[2]
            self.fail_next = None
            return _resp(st, {"message": "injected failure"})
        parts = path.strip("/").split("/")
        slug, tail = f"{parts[1]}/{parts[2]}".lower(), parts[3:]
        if method == "GET":
            if tail[0] == "pulls":
                return _resp(200, [p for (s, _), p in self.prs.items() if s == slug and p["state"] == "open"] if len(tail) == 1 else (self.prs[(slug, int(tail[1]))] if len(tail) == 2 else self.commits.get((slug, int(tail[1])), [])))
            if tail[0] == "commits" and len(tail) == 3:
                sha = tail[1].lower()
                return _resp(200, {"total_count": 0, "check_runs": []} if tail[2] == "check-runs" else (list(reversed(self.statuses.get((slug, sha), []))) if tail[2] == "statuses" else [p for (s, _), p in self.prs.items() if s == slug and p["head"]["sha"] == sha]))
            if tail[0] == "issues" and len(tail) == 3:
                return _resp(200, self.comments.get((slug, int(tail[1])), []) if tail[2] == "comments" else self.timeline.get((slug, int(tail[1])), []))
        elif method == "POST" and tail[0] == "statuses" and len(tail) == 2:
            rec = {**(payload or {}), "creator": {"login": "cm-gate[bot]"}}
            self.statuses.setdefault((slug, tail[1].lower()), []).append(rec)
            return _resp(201, rec)
        elif method == "POST" and tail[0] == "issues" and len(tail) == 3:
            if tail[2] == "labels":
                pr, seen = self.prs[(slug, int(tail[1]))], {it["name"].lower() for it in self.prs[(slug, int(tail[1]))]["labels"]}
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


def _make_client(server: FakePrOpsServer, *, profile_name: str, repos: tuple[str, ...] = ("acme/widget",), repo_status_contexts: dict[str, str | None] | None = None) -> GitHubAppClient:
    cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem=DUMMY_PEM, repository_allowlist=RepositoryAllowlist(repos), profile=get_profile(profile_name), app_slug="cm-gate")
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=server.auth_transport, signer=lambda _s: b"sig"), transport=server.api_transport, repo_status_contexts=repo_status_contexts)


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
            ("DELETE", "/repos/acme/widget/issues/7/labels/gate%3Aoverride", None), ("DELETE", "/repos/acme/widget/issues/7/labels/..%2Fpulls%2F7", None),
            ("DELETE", "/repos/acme/widget/issues/7/labels/bug", None), ("DELETE", "/repos/acme/widget/issues/7/labels/codex-audit-done?x=1", None),
            ("POST", "/repos/acme/widget/issues/7/comments", {"body": "arbitrary"}), ("POST", "/repos/acme/widget/issues/7/comments", {"body": _checkin_body() + "\nCODE_MOWER_DECISION: waive"}),
            ("POST", "/repos/acme/obs/issues/7/labels", {"labels": ["needs-codex-audit"]}), ("DELETE", "/repos/acme/obs/issues/7/labels/codex-audit-done", None),
        )
        [self.assertRaises(PermissionProfileError, cli.request, m, p, body=b) for m, p, b in bad_reqs]
        ro_reqs = (
            ("GET", "/repos/acme/widget/pulls/7/commits", None), ("GET", "/repos/acme/widget/pulls/7/%63ommits", None),
            ("GET", "/repos/acme/widget/issues/7/events", None), ("GET", "/repos/acme/widget/issues/7/%65vents", None),
            ("POST", "/repos/acme/widget/issues/7/labels", {"labels": ["needs-codex-audit"]}), ("DELETE", "/repos/acme/widget/issues/7/labels/codex-audit-done", None),
            ("POST", "/repos/acme/widget/issues/7/comments", {"body": _checkin_body()}),
        )
        for prof in ("shadow", "active"):
            s2 = FakePrOpsServer(prof)
            c2 = _make_client(s2, profile_name=prof)
            [self.assertRaises(PermissionProfileError, c2.request, m, p, body=b) for m, p, b in ro_reqs]
            self.assertEqual(s2.calls, [])

    def test_webhook_and_cli_active_pr_ops_metadata_and_profile_flags(self) -> None:
        def _parse(payload: dict[str, Any]) -> Any:
            raw = json.dumps(payload).encode("utf-8")
            return parse_webhook_event({"X-GitHub-Delivery": f"d-{payload.get('action')}", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(raw, WEBHOOK_SECRET)}, raw, secret=WEBHOOK_SECRET)

        pr, repo = {"number": 42, "head": {"sha": SHA_B}}, {"id": 101, "full_name": "acme/widget"}
        ev_sync = _parse({"action": "synchronize", "before": SHA_A, "pull_request": pr, "repository": repo, "sender": {"login": "octocat"}})
        ev_edit = _parse({"action": "edited", "changes": {"base": {"ref": {"from": "main"}}}, "pull_request": pr, "repository": repo})
        ev_lbl = _parse({"action": "labeled", "label": {"name": "builder:antigravity"}, "pull_request": pr, "repository": repo})
        self.assertEqual((ev_sync.action, ev_sync.previous_head_sha, ev_sync.sender_login, ev_edit.previous_base_ref, ev_lbl.label_name), ("synchronize", SHA_A, "octocat", "main", "builder:antigravity"))
        self.assertEqual(github_app_cli.build_parser().parse_args(["reconcile", "--once", "--profile", "active_pr_ops"]).profile, "active_pr_ops")
        base_env = {github_app_cli.ENV_APP_ID: "123", github_app_cli.ENV_INSTALLATION_ID: "456", github_app_cli.ENV_PRIVATE_KEY: DUMMY_PEM, github_app_cli.ENV_APP_SLUG: "cm-gate", github_app_cli.ENV_REPO_ALLOWLIST: "acme/widget"}
        self.assertIs(github_app_cli.build_config_from_env(env={**base_env, github_app_cli.ENV_PROFILE: "active_pr_ops"}).profile, PROFILE_ACTIVE_PR_OPS)
        self.assertEqual(github_app_cli.build_config_from_env(env=base_env).profile.name, "shadow")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = github_app_cli.main(["profile-check", "--profile", "active_pr_ops", "--json"])
        self.assertEqual((rc, json.loads(buf.getvalue())["addendum"]["addendum_version"]), (0, DB_FREE_PR_OPS_ADDENDUM["addendum_version"]))

    def test_reconciler_wires_pr_ops_end_to_end_and_stays_read_only_on_active_shadow(self) -> None:
        srv = FakePrOpsServer("active_pr_ops")
        srv.set_pr("acme/widget", 10, head_sha=SHA_A, labels=("bug",), head_ref="feat/new-wiring", commits=1)
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_A, "commit": {"message": "feat: wire\n\nCODE_MOWER_BUILDER:antigravity"}}]
        rec = Reconciler(_make_client(srv, profile_name="active_pr_ops"), webhook_secret=WEBHOOK_SECRET, fetch_files_metadata=False, trusted_audit_creators=("audit-bot[bot]",), repo_configs={"acme/widget": _sample_cfg()})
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
        srv.prs[("acme/widget", 10)]["labels"].append({"name": "gate:override"})
        sync_body = json.dumps({"action": "synchronize", "before": SHA_A, "pull_request": {"number": 10, "head": {"sha": SHA_B}}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode("utf-8")
        wh_res = rec.handle_webhook({"X-GitHub-Delivery": "deliv-sync-1", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(sync_body, WEBHOOK_SECRET)}, sync_body)
        self.assertEqual((wh_res.status, labels(10)), ("dispatched", {"bug", "gate:override", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"}))
        srv.statuses[("acme/widget", SHA_B)] = [{"context": "code-mower/audit/codex", "state": "success", "creator": {"login": "audit-bot[bot]"}, "created_at": "2026-12-15T10:05:00Z"}]
        rec.reconcile_pr("acme/widget", 10, source="poll")
        self.assertIn("codex-audit-done", labels(10))
        srv.prs[("acme/widget", 10)]["base"]["ref"] = "release/v2"
        srv.timeline[("acme/widget", 10)] = [{"event": "base_ref_changed", "created_at": "2026-12-15T11:00:00Z"}]
        edit_body = json.dumps({"action": "edited", "changes": {"base": {"ref": {"from": "main"}}}, "pull_request": {"number": 10, "head": {"sha": SHA_B}}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode("utf-8")
        self.assertEqual(rec.handle_webhook({"X-GitHub-Delivery": "deliv-edit-1", "X-GitHub-Event": "pull_request", "X-Hub-Signature-256": compute_webhook_signature(edit_body, WEBHOOK_SECRET)}, edit_body).status, "dispatched")
        after_bc = rec.reconcile_pr("acme/widget", 10, source="poll")
        self.assertEqual(labels(10), {"bug", "gate:override", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"})
        self.assertNotEqual(after_bc.verdict.state, "success")
        srv.prs[("acme/widget", 10)]["labels"].append({"name": "codex-audit-done"})
        srv.prs[("acme/widget", 10)]["head"]["sha"] = SHA_C
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_C, "commit": {"message": "feat: c\n\nCODE_MOWER_BUILDER:antigravity"}}]
        rec.reconcile_pr("acme/widget", 10, event_action="labeled", label_name="bug")
        rec.poll_once(force=True)
        self.assertEqual(labels(10), {"bug", "gate:override", "builder:antigravity", "needs-codex-audit", "needs-claude-audit"})
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_A, "commit": {"message": "stale\n\nCODE_MOWER_BUILDER:antigravity"}}]
        self.assertEqual(rec.reconcile_pr("acme/widget", 10, source="poll").status, "error")
        srv.prs[("acme/widget", 10)]["commits"] = 2
        srv.commits[("acme/widget", 10)] = [{"sha": SHA_B, "commit": {"message": "a\n\nCODE_MOWER_BUILDER:codex"}}, {"sha": SHA_C, "commit": {"message": "b\n\nCODE_MOWER_BUILDER:claude"}}]
        self.assertEqual(rec.reconcile_pr("acme/widget", 10, source="poll").verdict.state, "failure")
        srv.prs[("acme/widget", 10)]["state"] = "closed"
        srv.fail_next = ("DELETE", "/labels/", 502)
        self.assertEqual((rec.reconcile_pr("acme/widget", 10, event_action="closed").status, rec.reconcile_pr("acme/widget", 10, event_action="closed").status, labels(10)), ("error", "pr_closed", {"bug", "gate:override", "builder:antigravity"}))
        seen_tasks: list[ReconciliationTask] = []
        q = QueuedTaskDispatcher(lambda t: seen_tasks.append(t), max_workers=1)
        try:
            with q._cond: q._active_keys.add(("acme/widget", 10, ""))  # noqa: E701
            q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=10, head_sha=SHA_B, source="webhook", delivery_id="d1", event_action="synchronize", previous_head_sha=SHA_A))
            q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=10, head_sha=SHA_B, source="webhook", delivery_id="d2", event_action="labeled", label_name="bug"))
            with q._cond: q._active_keys.discard(("acme/widget", 10, "")); q._cond.notify_all()  # noqa: E701,E702
            self.assertTrue(q.wait_idle(2.0))
        finally:
            q.close(timeout=2.0)
        self.assertEqual((seen_tasks[0].event_action, seen_tasks[0].previous_head_sha, seen_tasks[0].label_name), ("synchronize", SHA_A, None))
        for prof in ("shadow", "active"):
            s_ro = FakePrOpsServer(prof)
            s_ro.set_pr("acme/widget", 20, head_sha=SHA_A, labels=("codex-audit-done",), head_ref="antigravity/no-ops")
            r_ro = Reconciler(_make_client(s_ro, profile_name=prof), fetch_files_metadata=False, repo_configs={"acme/widget": _sample_cfg()})
            self.assertIsNone(r_ro.reconcile_pr("acme/widget", 20, event_action="synchronize", previous_head_sha=SHA_C).pr_ops_plan)
            self.assertEqual(([it["name"] for it in s_ro.prs[("acme/widget", 20)]["labels"]], any("/labels" in p or p.endswith("/commits") for _m, p, _b in s_ro.calls)), (["codex-audit-done"], False))
if __name__ == "__main__":
    unittest.main()
