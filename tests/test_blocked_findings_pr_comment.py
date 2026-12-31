"""Unit tests for the rolling PR comment mirror of sanitized blocked audit findings."""
from __future__ import annotations

import functools, json, logging, sys, threading, unittest  # noqa: E401
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower import policy_spec
from code_mower.github_app import GitHubAppClient, GitHubAppConfig, InstallationTokenProvider, PermissionProfileError, RawHttpResponse, Reconciler, RepositoryAllowlist, compute_webhook_signature, get_profile, policy_parity, pr_comments, worker_api
from code_mower.github_app.audit_dispatch import AuditDispatchKey, AuditVerdictPayload
from code_mower.github_app.state_store import GateStateStore

REPO, SHA_A, SHA_B, SHA_C, DIGEST = "acme/widget", "a" * 40, "b" * 40, "c" * 40, "d" * 64
BOT_LOGIN, WORKER_TOKEN = "code-mower-gate[bot]", "worker-comment-mirror-tok"
FINDING_1 = {"finding_id": "F1", "severity": "P1", "file": "src/app.py", "line": 12, "title": "Null dereference on empty body", "fix_hint": "Guard against None before decoding"}
FINDING_2 = {"finding_id": "F2", "severity": "P2", "file": "src/api.py", "line": 44, "title": "Missing timeout on outbound request"}


class _FakeGitHub:
    def __init__(self, *, head_sha: str | None = SHA_A, base_repo: dict[str, Any] | None = None) -> None:
        self.head_sha, self.base_repo, self.check_runs, self.comments, self.calls, self.next_id = head_sha, base_repo, [], [], [], 100
        self.fail_comments: dict[str, tuple[int, dict[str, str], bytes]] = {}

    def transport(self, method: str, url: str, _hdrs: Any, body: bytes | None, _timeout: float) -> RawHttpResponse:
        path = urlparse(url).path; self.calls.append((method, path))  # noqa: E702
        if method == "POST" and path.endswith("/check-runs"):
            self.check_runs.append(json.loads((body or b"{}").decode())); return RawHttpResponse(201, {}, b'{"id": 1}')  # noqa: E702
        if method == "GET" and "/check-runs" in path:
            matched = [{"app": {"slug": "code-mower-gate"}, **r} for r in self.check_runs if f"/commits/{r['head_sha']}/check-runs" in path]
            return RawHttpResponse(200, {}, json.dumps({"total_count": len(matched), "check_runs": matched}).encode())
        if method == "GET" and "/pulls/" in path:
            pr_body: dict[str, Any] = {"head": {"sha": self.head_sha}} if self.head_sha else {}
            if self.base_repo is not None:
                pr_body["base"] = {"repo": self.base_repo}
            return RawHttpResponse(200, {}, json.dumps(pr_body).encode())
        if "/issues/comments/" in path:
            cid = int(path.rsplit("/", 1)[-1])
            if method in self.fail_comments: return RawHttpResponse(*self.fail_comments[method])  # noqa: E701
            for item in self.comments:
                if item["id"] == cid:
                    if method == "PATCH": item["body"] = json.loads((body or b"{}").decode())["body"]  # noqa: E701
                    return RawHttpResponse(200, {}, json.dumps(item).encode())
            return RawHttpResponse(404, {}, b'{"message":"not found"}')
        if "/issues/" in path and path.endswith("/comments"):
            if method in self.fail_comments: return RawHttpResponse(*self.fail_comments[method])  # noqa: E701
            if method == "GET": return RawHttpResponse(200, {}, json.dumps(self.comments).encode())  # noqa: E701
            if method == "POST":
                self.next_id += 1; item = {"id": self.next_id, "user": {"login": BOT_LOGIN, "type": "Bot"}, "body": json.loads((body or b"{}").decode())["body"]}  # noqa: E702
                self.comments.append(item); return RawHttpResponse(201, {}, json.dumps(item).encode())  # noqa: E702
        return RawHttpResponse(200, {}, b"{}")


def _make_reconciler(gh: _FakeGitHub, *, profile: str = "active_pr_ops", policy_yml: str | None = "version: 2\npreset: solo\n", repo_status_contexts: dict[str, str | None] | None = None) -> Reconciler:
    cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile(profile), app_slug="code-mower-gate", allow_checks_write=(profile == "active_pr_ops"))
    auth_body = json.dumps({"token": "ghs_test", "expires_at": "2099-01-01T00:00:00Z", "permissions": {"metadata": "read", "pull_requests": "write", "issues": "write", "statuses": "write", "checks": "write"}}).encode()
    provider = InstallationTokenProvider(cfg, transport=lambda *_a: RawHttpResponse(201, {}, auth_body), signer=lambda _d: b"sig")
    client = GitHubAppClient(provider, transport=gh.transport, allow_checks_write=(profile == "active_pr_ops"), repo_status_contexts=repo_status_contexts, shadow_status_context="code-mower/gate-shadow" if repo_status_contexts else None, max_rate_limit_retries=0)
    rec = Reconciler(client, webhook_secret="wh-sec", trusted_audit_app_slugs=("code-mower-gate",))
    if policy_yml is not None:
        rec.set_repo_policy(REPO, policy_parity.parse_repo_policy_text(policy_yml))
    rec._dispatcher = SimpleNamespace(dispatch=lambda _task: None)  # type: ignore[assignment]
    return rec


def _verdict(verdict: str, *, head_sha: str = SHA_A, lane: str = "codex", findings: tuple[dict[str, Any], ...] | None = None, pr_number: int = 30) -> AuditVerdictPayload:
    return AuditVerdictPayload(repo=REPO, pr_number=pr_number, head_sha=head_sha, lane=lane, verdict=verdict, digest=DIGEST, summary="Blocked with findings" if verdict == "blocked" else "All checks clean", findings_count=len(findings) if findings is not None else 0, findings=findings)


class BlockedFindingsPrCommentTests(unittest.TestCase):
    def test_rolling_create_idempotent_update_multi_lane_and_resolve(self) -> None:
        gh = _FakeGitHub(head_sha=SHA_A)
        rec = _make_reconciler(gh)
        cb = worker_api.make_verdict_callback(rec)
        self.assertEqual((cb(_verdict("blocked", head_sha=SHA_A, lane="codex", findings=(FINDING_1,))), len(gh.check_runs), len(gh.comments)), ({"pr_comment_synced": True}, 1, 1))
        first_id, body1 = gh.comments[0]["id"], gh.comments[0]["body"]
        for expected in (f"### Code Mower `codex` audit — BLOCKED (`{SHA_A[:7]}`)", gh.check_runs[0]["output"]["text"], f"Exact head SHA: {SHA_A}", "<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->"):
            self.assertIn(expected, body1)
        patches_before = sum(1 for m, _ in gh.calls if m == "PATCH")
        self.assertEqual(cb(_verdict("blocked", head_sha=SHA_A, lane="codex", findings=(FINDING_1,))), {"pr_comment_synced": True})
        self.assertEqual(sum(1 for m, _ in gh.calls if m == "PATCH"), patches_before)
        gh.head_sha = SHA_B
        self.assertEqual((cb(_verdict("blocked", head_sha=SHA_B, lane="codex", findings=(FINDING_2,))), len(gh.comments), gh.comments[0]["id"]), ({"pr_comment_synced": True}, 1, first_id))
        self.assertIn(f"### Code Mower `codex` audit — BLOCKED (`{SHA_B[:7]}`)", gh.comments[0]["body"])
        self.assertIn("| F2 | P2 | `src/api.py` | 44 | Missing timeout on outbound request |", gh.comments[0]["body"])
        self.assertNotIn("Fix Hint", gh.comments[0]["body"])
        self.assertEqual((cb(_verdict("blocked", head_sha=SHA_B, lane="claude", findings=(FINDING_1,))), len(gh.comments)), ({"pr_comment_synced": True}, 2))
        # Round 3: PASS resolves; replayed older BLOCKED does not revert; newer force-retry BLOCKED reopens.
        gh.head_sha = SHA_C
        self.assertEqual((cb(_verdict("blocked", head_sha=SHA_C, lane="codex", findings=(FINDING_1,))), cb(_verdict("pass", head_sha=SHA_C, lane="codex")), len(gh.comments)), ({"pr_comment_synced": True}, {"pr_comment_synced": True}, 2))
        self.assertEqual((cb(_verdict("blocked", head_sha=SHA_C, lane="codex", findings=(FINDING_1,))), gh.comments[0]["body"]), ({"pr_comment_synced": False}, f"### Code Mower `codex` audit — RESOLVED (`{SHA_C[:7]}`)\n\nAll blocking findings resolved on {SHA_C}.\n\n<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->"))
        self.assertEqual((cb(_verdict("blocked", head_sha=SHA_C, lane="codex", findings=(FINDING_2,))), "F2" in gh.comments[0]["body"], "<!-- CODE_MOWER_BLOCKED_FINDINGS:claude -->" in gh.comments[1]["body"]), ({"pr_comment_synced": True}, True, True))

    def test_opt_in_gate_unavailable_regulated_projection_and_clean_pass(self) -> None:
        gh = _FakeGitHub(head_sha=SHA_A)
        # Missing repo policy fails closed (no PR comment writes/reads).
        rec_none = _make_reconciler(gh, policy_yml=None)
        self.assertEqual((worker_api.make_verdict_callback(rec_none)(_verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,))), gh.comments), ({"pr_comment_synced": False}, []))
        self.assertFalse(any("/issues/" in p for _, p in gh.calls))
        # Regulated preset sets include_structured_findings=False via policy_parity + policy_spec.
        reg_yml = "version: 2\npreset: regulated\n"
        self.assertEqual((policy_parity.parse_repo_policy_text(reg_yml).include_structured_findings, policy_parity.parse_repo_policy_projection(policy_spec.export_cloud_gate_projection(policy_spec.load_policy_spec_text("version: 2\npreset: team\n"))).include_structured_findings), (False, True))
        rec_reg = _make_reconciler(gh, policy_yml=reg_yml)
        self.assertEqual((worker_api.make_verdict_callback(rec_reg)(_verdict("blocked", head_sha=SHA_B, findings=(FINDING_1,))), gh.comments), ({"pr_comment_synced": False}, []))
        # Explicit True/non-bool overrides cannot bypass regulated/missing policy; mid-flight revocation and stale seq fail closed.
        rec_exp = _make_reconciler(gh, policy_yml="version: 2\npreset: solo\n")
        rec_exp._pinned_policy_repos.discard(REPO); rec_exp._policy_cached_at[REPO] = 0.0  # noqa: E702
        self.assertEqual((worker_api.make_verdict_callback(rec_exp)(_verdict("blocked", head_sha=SHA_B, findings=(FINDING_1,))), gh.comments), ({"pr_comment_synced": False}, []))
        rec_br = _make_reconciler(gh, policy_yml="version: 2\npreset: solo\n")
        rec_br._pinned_policy_repos.discard(REPO); rec_br._policy_cached_at[REPO] = rec_br._clock(); rec_br._policy_branches[REPO] = rec_br._branch_tag("old-main"); rec_br.client._record_repo_meta(REPO, {"default_branch": "main", "private": False})  # noqa: E702
        self.assertEqual((worker_api.make_verdict_callback(rec_br)(_verdict("blocked", head_sha=SHA_B, findings=(FINDING_1,))), gh.comments), ({"pr_comment_synced": False}, []))
        rec_br._policy_branches[REPO] = rec_br._branch_tag("main"); rec_br.client._record_repo_meta(REPO, {"default_branch": "main", "private": True})  # noqa: E702
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec_br, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,))), gh.comments), (False, []))
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec_reg, _verdict("blocked", findings=(FINDING_1,)), include_structured_findings=True), worker_api.sync_blocked_findings_pr_comment(rec_reg, _verdict("blocked", findings=(FINDING_1,)), include_structured_findings="false")), (False, False))  # type: ignore[arg-type]
        rec_rev = _make_reconciler(gh, policy_yml="version: 2\npreset: solo\n")
        orig_ls = rec_rev.client.list_issue_comments
        rec_rev.client.list_issue_comments = lambda *a, **kw: (rec_rev.set_repo_policy(REPO, policy_parity.parse_repo_policy_text(reg_yml)), orig_ls(*a, **kw))[1]  # type: ignore[method-assign]
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec_rev, _verdict("blocked", findings=(FINDING_1,))), gh.comments), (False, []))
        rec_ord = _make_reconciler(gh, policy_yml="version: 2\npreset: solo\n")
        old_seq, new_seq = worker_api._next_comment_sync_seq(REPO, 30, SHA_A, "codex"), worker_api._next_comment_sync_seq(REPO, 30, SHA_A, "codex")
        worker_api._next_comment_sync_seq(REPO, 30, SHA_B, "codex")  # different head SHA must not supersede SHA_A
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec_ord, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_2,)), sync_seq=new_seq), worker_api.sync_blocked_findings_pr_comment(rec_ord, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,)), sync_seq=old_seq), "F2" in gh.comments[-1]["body"]), (True, False, True))
        # Saturated sync pool must not advance _COMMENT_SYNC_LATEST and supersede active syncs.
        prev_latest = worker_api._COMMENT_SYNC_LATEST[(REPO, 30, SHA_A, "codex")]
        orig_slots = worker_api._COMMENT_SYNC_SLOTS
        worker_api._COMMENT_SYNC_SLOTS = threading.Semaphore(0)
        try: self.assertEqual((worker_api._schedule_pr_comment_sync(lambda *_a: True, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,)), {}), worker_api._COMMENT_SYNC_LATEST[(REPO, 30, SHA_A, "codex")]), (False, prev_latest))  # noqa: E701
        finally: worker_api._COMMENT_SYNC_SLOTS = orig_slots  # noqa: E701
        gh.comments.clear()
        # Metadata-only blocked (findings=None) and clean Round-1 PASS create zero comments.
        rec_solo = _make_reconciler(gh, policy_yml="version: 2\npreset: solo\n")
        cb = worker_api.make_verdict_callback(rec_solo)
        self.assertEqual((cb(_verdict("blocked", head_sha=SHA_A, findings=None)), gh.comments), ({"pr_comment_synced": False}, []))
        gh.calls.clear()
        self.assertEqual((cb(_verdict("pass", head_sha=SHA_B, lane="codex")), gh.comments), ({"pr_comment_synced": False}, []))
        self.assertFalse(any((m in {"POST", "PATCH"} and "/issues/" in p) or "/pulls/" in p for m, p in gh.calls))

    def test_spoof_protection_and_fail_closed_head_sha_guard(self) -> None:
        gh = _FakeGitHub(head_sha=SHA_A)
        gh.comments.extend([
            {"id": 10, "user": {"login": "attacker", "type": "User"}, "body": "spoof\n<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->"},
            {"id": 11, "user": {"login": "other-bot[bot]", "type": "Bot"}, "body": "spoof\n<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->"},
            {"id": 12, "user": {"login": BOT_LOGIN, "type": "Bot"}, "body": "bad\n<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->\n<!-- extra -->"},
        ])
        rec = _make_reconciler(gh)
        cb = worker_api.make_verdict_callback(rec)
        self.assertEqual(cb(_verdict("pass", head_sha=SHA_A, lane="codex")), {"pr_comment_synced": False})
        self.assertFalse(any(m == "PATCH" for m, _ in gh.calls))
        self.assertEqual(cb(_verdict("blocked", head_sha=SHA_A, lane="codex", findings=(FINDING_1,))), {"pr_comment_synced": True})
        self.assertEqual((len(gh.comments), gh.comments[0]["body"].startswith("spoof"), gh.comments[1]["body"].startswith("spoof")), (4, True, True))
        # Stale SHA (live PR head is SHA_B) and unknown PR head (even with cached poll freshness) both fail closed.
        gh.head_sha = SHA_B
        self.assertEqual(cb(_verdict("blocked", head_sha=SHA_A, lane="codex", findings=(FINDING_2,))), {"pr_comment_synced": False})
        self.assertIn(f"Exact head SHA: {SHA_A}", gh.comments[-1]["body"])
        gh.head_sha = None
        rec._pr_poll_freshness[f"{REPO}#30"] = (SHA_A, "2026-01-01T00:00:00Z", "error", 1.0)
        self.assertEqual(cb(_verdict("pass", head_sha=SHA_A, lane="codex")), {"pr_comment_synced": False})
        self.assertIn("BLOCKED", gh.comments[-1]["body"])

    def test_fail_open_post_complete_job_ordering_and_missing_callbacks(self) -> None:
        gh = _FakeGitHub(head_sha=SHA_A)
        gh.fail_comments["POST"] = (403, {}, b'{"message":"Conversation is locked secret-token-xyz"}')
        rec = _make_reconciler(gh)
        with GateStateStore(":memory:") as store:
            store.enqueue_job(AuditDispatchKey(REPO, 30, SHA_A, "codex"))
            job = store.claim_job("w1", ["codex"])
            assert job is not None
            order, release_list, sync_done = [], threading.Event(), threading.Event()
            orig_complete, orig_list = store.complete_job, rec.client.list_issue_comments
            store.complete_job = lambda *a, **kw: (order.append("complete_job"), orig_complete(*a, **kw))[1]  # type: ignore[method-assign]
            def _gated_list(*a: Any, **kw: Any) -> Any:
                release_list.wait(timeout=3.0)
                order.append("list_comments")
                try: return orig_list(*a, **kw)  # noqa: E701
                finally: sync_done.set()  # noqa: E701
            rec.client.list_issue_comments = _gated_list  # type: ignore[method-assign]
            raw = json.dumps({"lease_token": job["lease_token"], "worker_id": "w1", "repo": REPO, "pr_number": 30, "head_sha": SHA_A, "lane": "codex", "verdict": "blocked", "digest": DIGEST, "summary": "Blocked with findings", "findings": [FINDING_1]}).encode()
            with self.assertLogs("code_mower.github_app.worker_api", level=logging.WARNING) as logs:
                st, resp = worker_api.handle_audit_verdict([compute_webhook_signature(raw, WORKER_TOKEN)], raw, reconciler=rec, audit_verdict_secret="", worker_token=WORKER_TOKEN, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=worker_api.wire_state_store(rec, store, None, trusted_lanes=("codex",)))
                self.assertEqual((st, resp["ok"], resp["status"], resp["pr_comment_synced"], resp["pr_comment_sync_scheduled"], order), (202, True, "completed", False, True, ["complete_job"]))
                release_list.set()
                self.assertTrue(sync_done.wait(timeout=3.0))
                # Wait briefly for POST 403 warning to finish on background thread.
                for _ in range(50):
                    if logs.output: break  # noqa: E701
                    threading.Event().wait(0.02)
            self.assertEqual((len(gh.check_runs), rec.client.token_provider.is_halted, order), (1, False, ["complete_job", "list_comments"]))
            self.assertNotIn("secret-token-xyz", "\n".join(logs.output))
        gh.fail_comments = {"GET": (429, {"Retry-After": "120"}, b'{"message":"rate limit"}')}
        self.assertFalse(worker_api.sync_blocked_findings_pr_comment(rec, _verdict("blocked", findings=(FINDING_1,))))
        # Transient 401 on comment list fails open without retrying or halting the installation.
        seen_401, orig_tr = [0], gh.transport
        def _tr_once_401(m: str, u: str, h: Any, b: bytes | None, t: float) -> RawHttpResponse:
            if m == "GET" and "/comments" in u:
                seen_401[0] += 1; return RawHttpResponse(401, {}, b'{"message":"Bad credentials"}')  # noqa: E702
            return orig_tr(m, u, h, b, t)
        gh.fail_comments, rec_401 = {}, _make_reconciler(gh)
        rec_401.client._transport = _tr_once_401
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec_401, _verdict("blocked", findings=(FINDING_1,))), seen_401[0], rec_401.client.token_provider.is_halted), (False, 1, False))
        rec_401.client._transport = orig_tr
        stub_rec = SimpleNamespace(client=SimpleNamespace(status_creator_login=BOT_LOGIN), get_repo_policy=lambda _r: SimpleNamespace(include_structured_findings=True))
        self.assertFalse(worker_api.sync_blocked_findings_pr_comment(stub_rec, _verdict("blocked", findings=(FINDING_1,))))  # type: ignore[arg-type]
        wrapped_called, inner_cb = [False], worker_api.make_verdict_callback(rec_401)
        @functools.wraps(inner_cb)
        def _wrapped_cb(v: AuditVerdictPayload) -> dict[str, Any]:
            wrapped_called[0] = True; return inner_cb(v)  # noqa: E702
        with GateStateStore(":memory:") as store_w:
            store_w.enqueue_job(AuditDispatchKey(REPO, 31, SHA_A, "codex"))
            jw = store_w.claim_job("w1", ["codex"]); assert jw is not None  # noqa: E702
            rw = json.dumps({"lease_token": jw["lease_token"], "worker_id": "w1", "repo": REPO, "pr_number": 31, "head_sha": SHA_A, "lane": "codex", "verdict": "blocked", "digest": DIGEST, "summary": "Blocked with findings", "findings": [FINDING_1]}).encode()
            stw, resw = worker_api.handle_audit_verdict([compute_webhook_signature(rw, WORKER_TOKEN)], rw, reconciler=rec_401, audit_verdict_secret="", worker_token=WORKER_TOKEN, state_store=store_w, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=_wrapped_cb)
            self.assertEqual((stw, resw["ok"], resw["pr_comment_sync_scheduled"], wrapped_called[0]), (202, True, True, True))

    def test_marker_truncation_escaping_and_client_patch_ownership_boundary(self) -> None:
        for bad_lane in ("", "Codex", "../x", "a/b", "-bad"): self.assertRaises(ValueError, worker_api.blocked_findings_comment_marker, bad_lane)  # noqa: E701
        v = _verdict("blocked", findings=(FINDING_1,))
        escaped = worker_api.render_blocked_findings_pr_comment(v, findings_text="### Findings\n\n| F1 | P1 | `src/@types/a.py` | 1 | Strip <!-- x --> @admin and @org/sec-team for a@b.co |\n| F2 | P2 | `b.py` | 2 | Unbalanced ` @ghost | @cross ` mention |")
        assert escaped is not None
        self.assertEqual((escaped.count("<!--"), escaped.count("-->"), "&lt;!--" in escaped, "&#64;admin" in escaped, "&#64;org/sec-team" in escaped, "&#64;ghost" in escaped, "&#64;cross" in escaped, "@ghost" not in escaped, "@cross" not in escaped, "`src/@types/a.py`" in escaped, "a@b.co" in escaped), (1, 1, True, True, True, True, True, True, True, True, True))
        self.assertIsNone(worker_api.render_blocked_findings_pr_comment(v, findings_text="CODE_MOWER_DECISION: waive"))
        bounded = worker_api.render_blocked_findings_pr_comment(v, findings_text="\n".join(f"| F{i} | P2 | `src/mod_{i}.py` | {i} | " + ("x" * 180) + " |" for i in range(120)))
        assert bounded is not None
        self.assertEqual((len(bounded) <= worker_api.MAX_BLOCKED_FINDINGS_COMMENT_CHARS, bounded.endswith("<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->")), (True, True))
        gh = _FakeGitHub(head_sha=SHA_A)
        gh.comments.extend([{"id": 10, "user": {"login": "human", "type": "User"}, "body": "Hi\n<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->"}, {"id": 11, "user": {"login": BOT_LOGIN, "type": "Bot"}, "body": "Hi\n<!-- CODE_MOWER_BLOCKED_FINDINGS:claude -->"}])
        active_client, shadow_repo_client, marker = _make_reconciler(gh).client, _make_reconciler(gh, repo_status_contexts={REPO: "code-mower/gate-shadow"}).client, "<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->"
        for method, path, body in (("PATCH", f"/repos/{REPO}/issues/30", {"body": marker}), ("PATCH", f"/repos/{REPO}/issues/comments/0", {"body": marker}), ("PATCH", f"/repos/{REPO}/issues/comments/10?x=1", {"body": marker}), ("PATCH", f"/repos/{REPO}/issues/comments/10", {"body": marker, "extra": 1}), ("PATCH", f"/repos/{REPO}/issues/comments/10", {"body": "<!-- CODE_MOWER_OWNER_NOTIFY:needs-owner:issue-7 -->"}), ("PATCH", f"/repos/{REPO}/issues/comments/10", {"body": "<!-- CODE_MOWER_BLOCKED_FINDINGS:Codex -->"}), ("PATCH", f"/repos/{REPO}/issues/comments/999", {"body": marker})):
            self.assertRaises(PermissionProfileError, active_client.request, method, path, body=body)
        posted_bot = active_client.post_managed_issue_comment(REPO, 30, f"Hi\n{marker}")
        self.assertRaises(PermissionProfileError, active_client.request, "PATCH", f"/repos/{REPO}/issues/comments/{posted_bot['id']}", body={"body": f"Updated\n{marker}"})
        active_client.update_managed_issue_comment(REPO, posted_bot["id"], f"Updated\n{marker}")
        self.assertRaises(PermissionProfileError, active_client.update_managed_issue_comment, REPO, posted_bot["id"], f"Blocked\n{marker}", before_patch=lambda: False)
        self.assertRaises(PermissionProfileError, active_client.request, "PATCH", f"/repos/{REPO}/issues/comments/{posted_bot['id']}", body={"body": f"Reused\n{marker}"})
        for fn, args in ((active_client.update_managed_issue_comment, (REPO, 10, f"Hi\n{marker}")), (active_client.update_managed_issue_comment, (REPO, 11, f"Hi\n{marker}")), (shadow_repo_client.post_managed_issue_comment, (REPO, 30, f"Hi\n{marker}")), (shadow_repo_client.update_managed_issue_comment, (REPO, 11, "Hi\n<!-- CODE_MOWER_BLOCKED_FINDINGS:claude -->"))):
            self.assertRaises(PermissionProfileError, fn, *args)
        no_chk_client = GitHubAppClient(active_client.token_provider, transport=gh.transport, allow_checks_write=False)
        self.assertRaises(PermissionProfileError, no_chk_client.post_managed_issue_comment, REPO, 30, f"Hi\n{marker}")
        self.assertRaises(PermissionProfileError, no_chk_client.update_managed_issue_comment, REPO, posted_bot["id"], f"Hi\n{marker}")

    def test_auto_read_policy_refresh_and_concurrent_verdict_publication_ordering(self) -> None:
        gh = _FakeGitHub(head_sha=SHA_A, base_repo={"default_branch": "main", "private": False})
        policy_body = {"text": "version: 2\npreset: solo\n", "calls": 0, "fail": False}
        rec = _make_reconciler(gh, policy_yml=None)
        rec.client._allow_single_file_config_read = True
        rec.client._allow_policy_auto_read = True
        # Cold-cache (no prior _known_repo_meta): hydrates repo meta from PR before auto-read refresh.
        def _fake_fetch(_slug: str, _branch: str, *, repo_private: bool | None = None, **_kw: Any) -> tuple[str, str] | None:
            policy_body["calls"] += 1
            if policy_body["fail"]:
                raise RuntimeError("boom")
            return (policy_body["text"], "policy_v2")
        rec.client.get_default_branch_policy_text = _fake_fetch  # type: ignore[method-assign]
        cb = worker_api.make_verdict_callback(rec)
        # Missing unpinned policy refreshes via auto-read and syncs comment.
        self.assertEqual((cb(_verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,))), policy_body["calls"], len(gh.comments)), ({"pr_comment_synced": True}, 1, 1))
        # Expired unpinned policy refreshes and honors updated policy (regulated -> skips comment).
        rec._policy_cached_at[REPO] = 0.0
        policy_body["text"] = "version: 2\npreset: regulated\n"
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_2,))), policy_body["calls"]), (False, 2))
        # Branch-stale unpinned policy refreshes to solo and syncs comment.
        rec._policy_branches[REPO] = rec._branch_tag("old-main")
        policy_body["text"] = "version: 2\npreset: solo\n"
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_2,))), policy_body["calls"], "F2" in gh.comments[0]["body"]), (True, 3, True))
        # Failed refresh fails closed.
        rec._policy_cached_at[REPO] = 0.0
        policy_body["fail"] = True
        self.assertFalse(worker_api.sync_blocked_findings_pr_comment(rec, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,))))
        # Stale cached public repo meta must re-check live privacy before auto-read refresh.
        policy_body["fail"] = False
        rec._policy_cached_at[REPO] = 0.0
        gh.base_repo = {"default_branch": "main", "private": True}
        calls_before_priv = policy_body["calls"]
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,))), policy_body["calls"]), (False, calls_before_priv))
        gh.base_repo = {"default_branch": "main", "private": False}
        # Flipping consent to regulated during authority check (after initial policy read) fails closed.
        rec_flip = _make_reconciler(gh, policy_yml="version: 2\npreset: solo\n")
        orig_eff_ctx = rec_flip._effective_publish_context
        rec_flip._effective_publish_context = lambda *a: (rec_flip.set_repo_policy(REPO, policy_parity.parse_repo_policy_text("version: 2\npreset: regulated\n")), orig_eff_ctx(*a))[1]  # type: ignore[method-assign]
        self.assertFalse(worker_api._include_structured_findings_enabled(rec_flip, REPO, None))
        # Deferred flush does not synchronously call _resolve_repo_policy on the request thread.
        calls_before_defer = policy_body["calls"]
        self.assertTrue(worker_api._include_structured_findings_enabled(rec, REPO, None, defer_refresh=True))
        self.assertEqual(policy_body["calls"], calls_before_defer)
        # Transient HTTP 401 during comment policy refresh must not retry or halt gate mutations.
        seen_pol_401, orig_pol_tr = [0], gh.transport
        def _tr_pol_401(m: str, u: str, h: Any, b: bytes | None, t: float) -> RawHttpResponse:
            if m == "GET" and "/contents/" in u:
                seen_pol_401[0] += 1; return RawHttpResponse(401, {}, b'{"message":"Bad credentials"}')  # noqa: E702
            return orig_pol_tr(m, u, h, b, t)
        rec_401p = _make_reconciler(gh, policy_yml=None)
        rec_401p.client._allow_single_file_config_read = rec_401p.client._allow_policy_auto_read = True
        rec_401p.client._record_repo_meta(REPO, {"default_branch": "main", "private": False})
        rec_401p.client._transport = _tr_pol_401
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec_401p, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,))), seen_pol_401[0], rec_401p.client.token_provider.is_halted), (False, 1, False))
        # PR head advancing during in-flight policy refresh must fail closed before posting/patching.
        gh_race = _FakeGitHub(head_sha=SHA_A, base_repo={"default_branch": "main", "private": False})
        rec_race = _make_reconciler(gh_race, policy_yml=None)
        rec_race.client._allow_single_file_config_read = rec_race.client._allow_policy_auto_read = True
        rec_race.client._record_repo_meta(REPO, {"default_branch": "main", "private": False})
        orig_race_ls = rec_race.client.list_issue_comments
        rec_race.client.list_issue_comments = lambda *a, **kw: (rec_race._policy_cached_at.__setitem__(REPO, 0.0), orig_race_ls(*a, **kw))[1]  # type: ignore[method-assign]
        race_calls = [0]
        def _race_fetch(*_a: Any, **_kw: Any) -> tuple[str, str]:
            race_calls[0] += 1
            if race_calls[0] >= 2:
                gh_race.head_sha = SHA_B
            return ("version: 2\npreset: solo\n", "policy_v2")
        rec_race.client.get_default_branch_policy_text = _race_fetch  # type: ignore[method-assign]
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec_race, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,))), gh_race.comments), (False, []))
        # Concurrent newer sync arriving during initial policy refresh supersedes the older sync.
        rec_race.client.list_issue_comments = orig_race_ls; gh_race.head_sha = SHA_A; rec_race._policy_cached_at[REPO] = 0.0  # type: ignore[method-assign]  # noqa: E702
        rec_race.client.get_default_branch_policy_text = lambda *_a, **_kw: (worker_api._next_comment_sync_seq(REPO, 30, SHA_A, "codex"), ("version: 2\npreset: solo\n", "policy_v2"))[1]  # type: ignore[method-assign]
        self.assertEqual((worker_api.sync_blocked_findings_pr_comment(rec_race, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,))), gh_race.comments), (False, []))

        # Concurrent verdict publication serializes check-run creation + pub_seq recording so older blocked cannot clobber newer pass.
        gh2 = _FakeGitHub(head_sha=SHA_A)
        rec2 = _make_reconciler(gh2, policy_yml="version: 2\npreset: solo\n")
        cb2 = worker_api.make_verdict_callback(rec2)
        orig_create = rec2.client.create_audit_check_run
        blocked_in_create, allow_blocked_finish = threading.Event(), threading.Event()
        publish_order: list[str] = []
        def _gated_create(repo: str, **kw: Any) -> Any:
            conc = kw.get("conclusion")
            if conc == "failure":
                blocked_in_create.set()
                allow_blocked_finish.wait(timeout=3.0)
            res = orig_create(repo, **kw)
            publish_order.append(str(conc))
            return res
        rec2.client.create_audit_check_run = _gated_create  # type: ignore[method-assign]
        deferred_blocked: list[Any] = []
        deferred_pass: list[Any] = []
        def _run_deferred(v: AuditVerdictPayload, bucket: list[Any]) -> None:
            worker_api._DEFER_PR_COMMENT_SYNC.pending = bucket
            try: cb2(v)  # noqa: E701
            finally: worker_api._DEFER_PR_COMMENT_SYNC.pending = None  # noqa: E701
        t1 = threading.Thread(target=_run_deferred, args=(_verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,)), deferred_blocked))
        t2 = threading.Thread(target=_run_deferred, args=(_verdict("pass", head_sha=SHA_A), deferred_pass))
        t1.start()
        self.assertTrue(blocked_in_create.wait(timeout=3.0))
        t2.start()
        threading.Event().wait(0.05)
        self.assertEqual(publish_order, [])  # t2 serialized behind t1's publication lock
        allow_blocked_finish.set()
        t1.join(timeout=3.0); t2.join(timeout=3.0)  # noqa: E702
        self.assertEqual(publish_order, ["failure", "success"])
        self.assertEqual((len(deferred_blocked), len(deferred_pass)), (1, 1))
        self.assertLess(deferred_blocked[0][4], deferred_pass[0][4])
        # Even if blocked's comment sync runs first, pass's higher pub_seq is ALREADY recorded, so blocked is superseded!
        self.assertFalse(worker_api.sync_blocked_findings_pr_comment(rec2, deferred_blocked[0][1], check_run_payload=deferred_blocked[0][2], sync_seq=deferred_blocked[0][4]))
        self.assertEqual(gh2.comments, [])
        # Duplicate deferred verdict that cannot be scheduled must not supersede an earlier pending sync.
        dup_bucket: list[Any] = []
        _run_deferred(_verdict("pass", head_sha=SHA_A), dup_bucket)
        orig_slots = worker_api._COMMENT_SYNC_SLOTS
        worker_api._COMMENT_SYNC_SLOTS = threading.Semaphore(0)
        try: self.assertEqual((worker_api._flush_deferred_pr_comments(dup_bucket), worker_api._is_superseded_comment_sync(REPO, 30, SHA_A, "codex", deferred_pass[0][4])), (False, False))  # noqa: E701
        finally: worker_api._COMMENT_SYNC_SLOTS = orig_slots  # noqa: E701
        # Policy flip while waiting on _verdict_publish_lock blocks publication on recheck.
        err_box: list[BaseException] = []
        runs_before = len(gh2.check_runs)
        with worker_api._verdict_publish_lock(REPO, 30, SHA_B, "codex"):
            def _wait_and_publish() -> None:
                try: cb2(_verdict("pass", head_sha=SHA_B))  # noqa: E701
                except BaseException as exc: err_box.append(exc)  # noqa: E701
            t3 = threading.Thread(target=_wait_and_publish)
            t3.start()
            threading.Event().wait(0.05)
            rec2.set_repo_policy(REPO, policy_parity.parse_repo_policy_text("version: 2\npreset: solo\ngate_publisher: github_actions\n"))
        t3.join(timeout=3.0)
        self.assertEqual((len(err_box), isinstance(err_box[0], worker_api._ShadowModeBlockedError), len(gh2.check_runs)), (1, True, runs_before))

    def test_pr_comments_module_exports_and_worker_api_identity_parity(self) -> None:
        exported = (
            "BLOCKED_FINDINGS_MARKER_PREFIX", "MAX_BLOCKED_FINDINGS_COMMENT_CHARS", "_BLOCKED_FINDINGS_LANE_RE", "_COMMENT_SYNC_LATEST", "_COMMENT_SYNC_LOCKS", "_COMMENT_SYNC_LOCKS_GUARD", "_COMMENT_SYNC_SLOTS", "_DEFER_PR_COMMENT_SYNC",
            "_FORBIDDEN_COMMENT_DIRECTIVE_RE", "_HTML_COMMENT_RE", "_LOGGER", "_MENTION_OR_CODE_RE", "_SHA40_RE", "_TRUNCATION_NOTE", "_alloc_comment_sync_seq", "_can_publish_verdict", "_find_bot_blocked_findings_comment",
            "_flush_deferred_pr_comments", "_include_structured_findings_enabled", "_is_current_pr_head", "_is_superseded_comment_sync", "_keyed_lock", "_lane_comment_lock", "_neutralize_mentions", "_next_comment_sync_seq",
            "_record_comment_sync_seq", "_resolve_app_bot_login", "_schedule_pr_comment_sync", "blocked_findings_comment_marker", "render_blocked_findings_pr_comment", "sync_blocked_findings_pr_comment",
        )
        for name in exported:
            self.assertIs(getattr(worker_api, name), getattr(pr_comments, name), name)
        self.assertEqual(pr_comments.blocked_findings_comment_marker("codex"), "<!-- CODE_MOWER_BLOCKED_FINDINGS:codex -->")
        self.assertIsNotNone(pr_comments.render_blocked_findings_pr_comment(_verdict("pass", head_sha=SHA_A)))
        orig_slots = pr_comments._COMMENT_SYNC_SLOTS
        pr_comments._COMMENT_SYNC_SLOTS = threading.Semaphore(0)
        try: self.assertFalse(pr_comments._schedule_pr_comment_sync(lambda *_a: True, _verdict("blocked", head_sha=SHA_A, findings=(FINDING_1,)), {}))  # noqa: E701
        finally: pr_comments._COMMENT_SYNC_SLOTS = orig_slots  # noqa: E701

    def test_pr_comment_sorts_blockers_ahead_of_p3_even_under_truncation(self) -> None:
        p3_a = {"finding_id": "codex:aaaaaaaaaaaaaaaaaaaa", "severity": "P3", "file": "src/a.py", "line": 1, "title": "Advisory first"}
        p3_b = {"finding_id": "codex:bbbbbbbbbbbbbbbbbbbb", "severity": "P3", "file": "src/b.py", "line": 2, "title": "Advisory second"}
        v_unsorted = _verdict("blocked", findings=(p3_a, p3_b, FINDING_2, FINDING_1))
        body = pr_comments.render_blocked_findings_pr_comment(v_unsorted)
        assert body is not None
        self.assertLess(body.index("| F1 | P1 |"), body.index("| F2 | P2 |"))
        self.assertLess(body.index("| F2 | P2 |"), body.index("| codex:aaaaaaaaaaaaaaaaaaaa | P3 |"))

        # Explicit unsorted Markdown table exceeding MAX_BLOCKED_FINDINGS_COMMENT_CHARS still keeps P2 rows at top!
        p3_rows = [f"| codex:{i:020x} | P3 | `src/p3_{i}.py` | {i} | " + ("x" * 180) + " |" for i in range(1, 120)]
        p2_rows = [
            "| codex:11111111111111111111 | P2 | `src/core.py` | 42 | Blocking bug alpha |",
            "| codex:22222222222222222222 | P2 | `src/core.py` | 84 | Blocking bug beta |",
        ]
        raw_table = "### Findings\n\n| ID | Severity | File | Line | Title |\n| --- | --- | --- | --- | --- |\n" + "\n".join(p3_rows + p2_rows)
        truncated = pr_comments.render_blocked_findings_pr_comment(v_unsorted, findings_text=raw_table)
        assert truncated is not None
        self.assertLessEqual(len(truncated), pr_comments.MAX_BLOCKED_FINDINGS_COMMENT_CHARS)
        self.assertIn("| codex:11111111111111111111 | P2 |", truncated)
        self.assertIn("| codex:22222222222222222222 | P2 |", truncated)
        self.assertLess(truncated.index("Blocking bug alpha"), truncated.index("Blocking bug beta"))
        self.assertLess(truncated.index("Blocking bug beta"), truncated.index("src/p3_1.py"))
        self.assertIn("Findings table truncated", truncated)


if __name__ == "__main__":
    unittest.main()
