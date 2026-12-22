"""Unit tests for Cloud Gate automatic P2 graduation follow-up issue & comment logging."""
from __future__ import annotations
import hashlib, json, tempfile, threading, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from code_mower import p2_cap
from code_mower.github_app import GATE_SHADOW_STATUS_CONTEXT, GitHubAppClient, InstallationTokenProvider, PermissionProfileError, RawHttpResponse, Reconciler, audit_dispatch, policy_parity
from code_mower.github_app.state_store import GateStateStore
from tests.test_github_app import _dummy_signer, _json_response, _make_config
from tests.test_github_app_policy_parity import CI_OK, FID_B, SHAS, _PolicyFakeServer
REPO, PR_NUM, HEAD, BASE_SHA = "acme/widget", 77, SHAS[5], "e" * 40
TITLES = ("Validate auth token expiry", "Bound retry queue depth", "Normalize cache key casing", "Guard null webhook payload", "Escape branch ref query", "Close idle socket handle")
class _P2FollowupFakeServer(_PolicyFakeServer):
    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.created_issues, self.posted_comments, self.issue_author_login = [], [], "code-mower-app[bot]"
        self.next_issue_number, self.next_comment_id, self.pr_get_count, self.issues_always_has_next = 500, 9000, 0, False
        self.on_pr_get_hook = self.on_comments_get_hook = self.create_issue_status = self.post_comment_status = None
        self.commit_messages, self.dup_commit_shas, self.bad_commit_sha = ["feat: update\n\nCODE_MOWER_BUILDER:antigravity"], False, False
    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        parsed = urlparse(url)
        parts, q = parsed.path.strip("/").split("/"), parse_qs(parsed.query)
        slug, tail = f"{parts[1]}/{parts[2]}".lower(), parts[3:]
        if method == "GET" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "commits": return _json_response(200, [{"sha": "not-a-40-hex-sha" if (self.bad_commit_sha and i == 0) else HEAD if (self.dup_commit_shas or i == len(self.commit_messages) - 1) else SHAS[i], "commit": {"message": m}} for i, m in enumerate(self.commit_messages)])  # noqa: E701
        if method in {"POST", "DELETE"} and len(tail) in {3, 4} and tail[0] == "issues" and tail[2] == "labels":
            pr = self.prs[(slug, int(tail[1]))]
            if method == "POST": pr["labels"].extend({"name": n} for n in json.loads((body or b"{}").decode()).get("labels", []) if n not in {lbl["name"] for lbl in pr["labels"]})  # noqa: E701
            else: pr["labels"] = [lbl for lbl in pr["labels"] if lbl["name"].lower() != tail[3].lower()]  # noqa: E701
            return _json_response(200, pr["labels"])
        if method == "GET" and len(tail) == 2 and tail[0] == "pulls" and tail[1].isdigit():
            self.pr_get_count += 1; (self.on_pr_get_hook(self.pr_get_count, slug, int(tail[1])) if self.on_pr_get_hook is not None else None)  # noqa: E702
        if method == "GET" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "comments" and self.on_comments_get_hook is not None: self.on_comments_get_hook(slug, int(tail[1]))  # noqa: E701
        if method == "GET" and tail == ["issues"]:
            wc, wl = (q.get("creator") or [None])[0], set(q.get("labels") or [])
            return _json_response(200, [{**it, "state": it.get("state", "open")} for it in self.created_issues if (not wc or str((it.get("user") or {}).get("login") or "").lower() == wc.lower()) and (not wl or wl.issubset(set(it.get("labels") or [])))], headers={"link": '<https://api.github.com/next>; rel="next"'} if self.issues_always_has_next else None)
        if method == "GET" and len(tail) == 2 and tail[0] == "issues" and tail[1].isdigit(): return _json_response(404, {"message": "not found"}) if (f := next((it for it in self.created_issues if it["number"] == int(tail[1])), None)) is None else _json_response(200, {**f, "state": f.get("state", "open")})  # noqa: E701
        if method == "POST" and tail == ["issues"]:
            if self.create_issue_status is not None: return _json_response(self.create_issue_status, {"message": "issues write error"})  # noqa: E701
            pl, num, self.next_issue_number = json.loads((body or b"{}").decode()), self.next_issue_number, self.next_issue_number + 1
            self.created_issues.append(rec := {"id": num * 10, "number": num, "title": pl["title"], "body": pl["body"], "labels": pl.get("labels", []), "user": {"login": self.issue_author_login}}); return _json_response(201, rec)  # noqa: E702
        if method == "POST" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "comments":
            if self.post_comment_status is not None: return _json_response(self.post_comment_status, {"message": "comment write error"})  # noqa: E701
            pl, cid, self.next_comment_id = json.loads((body or b"{}").decode()), self.next_comment_id, self.next_comment_id + 1
            self.posted_comments.append(rec := {"id": cid, "user": {"login": self.issue_author_login}, "body": pl["body"], "created_at": "2026-12-14T00:25:00Z"}); self.comments.setdefault((slug, int(tail[1])), []).append(rec); return _json_response(201, rec)  # noqa: E702
        return super().api_transport(method, url, headers, body, timeout)
def _setup_p2_eligible_server(*, profile_name: str = "active_pr_ops", policy_text: str = "version: 2\npreset: team\nblocking:\n  p2_round_limit: 6\n") -> _P2FollowupFakeServer:
    server = _P2FollowupFakeServer(profile_name=profile_name, allow_actions_read=False)
    server.config_by_ref[(REPO, "main")], ci_pr, timeline = (200, policy_text), {**CI_OK, "pull_requests": [{"number": PR_NUM, "base": {"ref": "main"}}]}, []
    for idx in range(6):
        sha, ts = SHAS[idx], f"2026-12-14T00:{idx * 2 + 1:02d}:00Z"; timeline.append({"event": "committed", "sha": sha})  # noqa: E702
        fnds = [{"finding_id": f"codex:{(idx + 1):020x}", "severity": "P2", "file": f"src/mod_{idx}.py", "line": 10 + idx, "title": TITLES[idx]}] + ([{"finding_id": FID_B, "severity": "P2", "file": "src/init.py", "line": 3, "title": "Init check"}] if idx == 0 else [])
        codex_pl, claude_pl = audit_dispatch.AuditVerdictPayload(repo=REPO, pr_number=PR_NUM, head_sha=sha, lane="codex", verdict="blocked", digest="a" * 64, summary="P2 findings", findings_count=len(fnds), findings=tuple(fnds)).to_check_run_payload(), audit_dispatch.AuditVerdictPayload(repo=REPO, pr_number=PR_NUM, head_sha=sha, lane="claude", verdict="pass", digest="b" * 64, summary="Clean", findings_count=0).to_check_run_payload()
        server.set_checks(REPO, sha, [ci_pr, {**codex_pl, "id": 200 + idx * 2, "app": {"slug": "code-mower-app"}, "started_at": ts, "completed_at": ts}, {**claude_pl, "id": 201 + idx * 2, "app": {"slug": "code-mower-app"}, "started_at": ts, "completed_at": ts}])
        if idx > 0: server.compares[(REPO, SHAS[idx - 1], sha)] = {"status": "ahead", "files": [{"filename": "src/init.py" if idx == 1 else f"src/mod_{idx - 1}.py", "status": "modified"}]}  # noqa: E701
    server.set_pr(REPO, PR_NUM, head_sha=HEAD, labels=("builder:antigravity", "needs-codex-audit", "codex-audit-blocked"), repo_private=False)
    server.prs[(REPO, PR_NUM)]["base"]["sha"], server.prs[(REPO, PR_NUM)]["head"]["repo"], server.prs[(REPO, PR_NUM)]["commits"] = BASE_SHA, {"id": 101, "full_name": REPO}, 1
    server.files[(REPO, PR_NUM)], server.timelines[(REPO, PR_NUM)] = [{"filename": "src/mod_5.py", "status": "modified", "additions": 4, "deletions": 2}], timeline
    return server
def _make_reconciler(server: _P2FollowupFakeServer, *, profile_name: str = "active_pr_ops", repo_modes: dict[str, str] | None = None, shadow_ctx: str | None = None, dry_run: bool = False, app_slug: str | None = "code-mower-app", owners: tuple[str, ...] = (), dispatcher: Any = None, state_store: GateStateStore | None = None) -> tuple[GitHubAppClient, Reconciler]:
    cli = GitHubAppClient(InstallationTokenProvider(_make_config(profile_name=profile_name, repos=(REPO,), allow_actions_read=False, app_slug=app_slug), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock), transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=True, shadow_status_context=shadow_ctx)
    return cli, Reconciler(cli, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",), repo_modes=repo_modes, shadow_status_context=shadow_ctx, dry_run=dry_run, owner_logins=owners, dispatcher=dispatcher, state_store=state_store)
class CloudGateAutoP2FollowupTests(unittest.TestCase):
    def test_happy_path_auto_creates_issue_posts_graduation_and_succeeds_same_pass(self) -> None:
        server = _setup_p2_eligible_server()
        server.check_runs[(REPO, HEAD)].insert(1, {**audit_dispatch.AuditVerdictPayload(repo=REPO, pr_number=PR_NUM, head_sha=HEAD, lane="codex", verdict="blocked", digest="9" * 64, summary="Old", findings_count=1, findings=({"finding_id": f"codex:{6:020x}", "severity": "P2", "file": "src/old.py", "line": 1, "title": "Stale superseded title"},)).to_check_run_payload(), "id": 199, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:09:00Z", "completed_at": "2026-12-14T00:09:00Z"})
        res, rec = (r := _make_reconciler(server)[1]).reconcile_pr(REPO, PR_NUM), r
        issue, comment_body, res2 = server.created_issues[0], server.posted_comments[0]["body"], rec.reconcile_pr(REPO, PR_NUM)
        self.assertEqual((res.status, res.verdict.state, res.verdict.reasons, res2.status, len(server.created_issues), len(server.posted_comments), issue["labels"], "#500" in res.verdict.description), ("published", "success", ("p2_round_limit_graduated",), "skipped_unchanged", 1, 1, ["code-mower:p2-followup"], True))
        self.assertTrue(all(t in issue["body"] for t in (f"codex:{6:020x}", "src/mod_5.py:15", "Close idle socket handle", "CODE_MOWER_P2_FOLLOWUP:")) and "Stale superseded title" not in issue["body"] and all(t in comment_body for t in ("CODE_MOWER_P2_CAP_GRADUATED:", '"followup_issue":"#500"', '"base_ref":"main"', f'"base_sha":"{BASE_SHA}"')) and not any("CODE_MOWER_FIX_ROUND:" in c["body"] for c in server.posted_comments))
        srv_c, out_c, bar = _setup_p2_eligible_server(), [], threading.Barrier(2)
        recs = [_make_reconciler(srv_c)[1], _make_reconciler(srv_c)[1]]; [r.reconcile_pr(REPO, PR_NUM, dry_run=True) for r in recs]  # noqa: E702
        threads = [threading.Thread(target=lambda r=r, p=p, s=s, v=v: (bar.wait(), out_c.append(r._maybe_log_p2_cap_followup(s, p, verdict=v, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)[1].reasons))) for r in recs for p in (r._client.get_pull_request(REPO, PR_NUM),) for s in (r._build_snapshot(REPO, p),) for v in (r._evaluator(s),)]
        [t.start() for t in threads]; [t.join() for t in threads]  # noqa: E702
        with tempfile.TemporaryDirectory() as td, GateStateStore(Path(td) / "gate.db", clock=srv_c.clock) as st1, GateStateStore(Path(td) / "gate.db", clock=srv_c.clock) as st2:
            srv_db, f_dig, busy_skip = _setup_p2_eligible_server(), hashlib.sha256("\0".join((f"codex:{6:020x}", "main", BASE_SHA, "")).encode()).hexdigest(), []
            tok1, iss1 = st1.claim_p2_followup(REPO, PR_NUM, HEAD, f_dig, now=srv_db.clock())
            rec_b = _make_reconciler(srv_db, state_store=st2)[1]; orig_b = rec_b._reconcile_active_pr_ops; rec_b._reconcile_active_pr_ops = lambda *a, **k: (busy_skip.append(k.get("skip_fix_round_dispatch")), orig_b(*a, **k))[1]  # noqa: E702
            v_ok, r_busy = st1.verify_p2_followup_claim(REPO, PR_NUM, HEAD, f_dig, tok1 or "", now=srv_db.clock()), rec_b.reconcile_pr(REPO, PR_NUM)
            st1.complete_p2_followup(REPO, PR_NUM, HEAD, f_dig, tok1 or "", 500); st1.release_p2_followup(REPO, PR_NUM, HEAD, f_dig, tok1 or "", clear_issue_number=999); v_still = st1.verify_p2_followup_claim(REPO, PR_NUM, HEAD, f_dig, tok1 or "", now=srv_db.clock())  # noqa: E702
            st1.release_p2_followup(REPO, PR_NUM, HEAD, f_dig, tok1 or "", clear_issue_number=500); v_rel, r_done = st1.verify_p2_followup_claim(REPO, PR_NUM, HEAD, f_dig, tok1 or "", now=srv_db.clock()), _make_reconciler(srv_db, state_store=st2)[1].reconcile_pr(REPO, PR_NUM)  # noqa: E702
            tok_lag, iss_lag = st1.claim_p2_followup(REPO, PR_NUM, HEAD, f_dig, now=srv_db.clock() + 9999.0); srv_db.prs[(REPO, PR_NUM)]["base"]["sha"] = "d" * 40; r_rebase = _make_reconciler(srv_db, state_store=st2)[1].reconcile_pr(REPO, PR_NUM)  # noqa: E702
            self.assertEqual((out_c, len(srv_c.created_issues), bool(tok1), iss1, v_ok, v_still, v_rel, busy_skip, r_busy.verdict.reasons, r_done.verdict.reasons, len(srv_db.created_issues), tok_lag, iss_lag, r_rebase.verdict.reasons, len(srv_db.posted_comments)), ([("p2_round_limit_graduated",)] * 2, 1, True, None, True, True, False, [True], ("p2_cap_followup_logging_required",), ("p2_round_limit_graduated",), 1, None, None, ("p2_round_limit_graduated",), 2))
    def test_idempotency_existing_live_graduation_comment_skips_issue_creation(self) -> None:
        server, calls, grad_body = _setup_p2_eligible_server(), {"count": 0}, p2_cap.format_p2_cap_graduation_marker(head_sha=HEAD, followup_issue="#777", counted_rounds=6, limit=6, remaining_finding_ids=(f"codex:{6:020x}",), pr_number=PR_NUM, base_ref="main")
        server.on_comments_get_hook = lambda sl, pr: (calls.__setitem__("count", calls["count"] + 1), server.comments.setdefault((sl, pr), []).append({"id": 8888, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:24:00Z", "body": grad_body}) if calls["count"] == 2 else None)
        self.assertEqual(((r := _make_reconciler(server)[1].reconcile_pr(REPO, PR_NUM)).verdict.state, r.verdict.reasons, "#777" in r.verdict.description, len(server.created_issues), len(server.posted_comments)), ("success", ("p2_round_limit_graduated",), True, 0, 0))
    def test_stale_head_base_or_closed_live_pr_propagates_drift_and_aborts(self) -> None:
        for kind, want in (("head_sha", ("published", "failure", ("audit_blocked",), SHAS[6])), ("base_ref", ("published", "failure", ("audit_blocked",), HEAD)), ("base_sha", ("head_moving", "pending", ("pr_metadata_drifted",), HEAD)), ("closed", ("pr_closed", None, None, HEAD))):
            server = _setup_p2_eligible_server()
            server.on_pr_get_hook = lambda c, sl, pr, k=kind, s=server: (s.prs[(sl, pr)]["head"].__setitem__("sha", SHAS[6]) if c == 4 and k == "head_sha" else s.prs[(sl, pr)]["base"].__setitem__("ref", "release/2.0") if c == 4 and k == "base_ref" else s.prs[(sl, pr)]["base"].__setitem__("sha", f"{c:040x}") if c >= 4 and k == "base_sha" else s.prs[(sl, pr)].__setitem__("state", "closed") if c == 4 and k == "closed" else None)
            self.assertEqual((kind, ((r := _make_reconciler(server)[1].reconcile_pr(REPO, PR_NUM)).status, r.verdict.state if r.verdict else None, r.verdict.reasons if r.verdict else None, r.head_sha), len(server.created_issues), len(server.posted_comments)), (kind, want, 0, 0))
        srv_ov = _setup_p2_eligible_server(); srv_ov.prs[(REPO, PR_NUM)]["labels"].append({"name": "gate:override"}); srv_ov.timelines[(REPO, PR_NUM)].append({"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "octo-owner"}})  # noqa: E702
        (rec_ov := _make_reconciler(srv_ov, owners=("octo-owner",))[1]).reconcile_pr(REPO, PR_NUM, dry_run=True); sn_ov = rec_ov._build_snapshot(REPO, pr_ov := rec_ov._client.get_pull_request(REPO, PR_NUM))  # noqa: E702
        srv_ov.pr_get_count, srv_ov.on_pr_get_hook = 0, lambda c, sl, pr, s=srv_ov: s.timelines[(sl, pr)].pop() if c == 2 else None
        self.assertEqual((getattr(rec_ov._maybe_log_p2_cap_followup(sn_ov, pr_ov, verdict=rec_ov._evaluator(sn_ov).__class__(REPO, PR_NUM, HEAD, "pending", "wait", reasons=("p2_cap_followup_logging_required",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0), "reason", None), len(srv_ov.created_issues)), ("pr_metadata_drifted", 0))
    def test_profile_mode_dry_run_fork_protected_and_owner_guards(self) -> None:
        for label, kw in (("shadow", {"profile_name": "shadow"}), ("active_only", {"profile_name": "active"}), ("repo_shadow", {"profile_name": "active_pr_ops", "repo_modes": {REPO: "shadow"}, "shadow_ctx": GATE_SHADOW_STATUS_CONTEXT}), ("dry_run_init", {"profile_name": "active_pr_ops", "dry_run": True})):
            res = _make_reconciler(srv := _setup_p2_eligible_server(profile_name=kw["profile_name"]), **kw)[1].reconcile_pr(REPO, PR_NUM)
            self.assertEqual((label, res.verdict.state, res.verdict.reasons, len(srv.created_issues), len(srv.posted_comments)), (label, "pending", ("p2_cap_followup_logging_required",), 0, 0))
        srv_dr, srv_fk, srv_pr, srv_ow, srv_pin = _setup_p2_eligible_server(), _setup_p2_eligible_server(), _setup_p2_eligible_server(), _setup_p2_eligible_server(policy_text="version: 1\naudit:\n  p2_round_limit: 6\n  p2_limit_require_owner: true\ngate:\n  publisher: cloud_app\n"), _setup_p2_eligible_server(policy_text="version: 1\naudit:\n  p2_round_limit: 6\n  p2_followup_issue: 42\ngate:\n  publisher: cloud_app\n")
        srv_fk.prs[(REPO, PR_NUM)]["head"]["repo"], srv_pr.files[(REPO, PR_NUM)] = {"id": 999, "full_name": "forker/widget"}, [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 2, "deletions": 0}]
        r_dr, (r_fk, r_pr, r_ow, r_pin) = _make_reconciler(srv_dr)[1].reconcile_pr(REPO, PR_NUM, dry_run=True), [_make_reconciler(s)[1].reconcile_pr(REPO, PR_NUM) for s in (srv_fk, srv_pr, srv_ow, srv_pin)]
        dispatched: list[Any] = []
        (rec_dry_disp := _make_reconciler(srv_dr, dry_run=True, dispatcher=type("D", (), {"dispatch": lambda _s, t: dispatched.append(t)})())[1]).poll_once()
        self.assertEqual((r_dr.status, r_dr.verdict.reasons, r_fk.verdict.reasons, r_pr.verdict.reasons, r_ow.verdict.reasons, r_pin.verdict.reasons, sum(len(s.created_issues) + len(s.posted_comments) for s in (srv_dr, srv_fk, srv_pr, srv_ow, srv_pin)), dispatched, rec_dry_disp.audit_dispatcher), ("shadow_observed", ("p2_cap_followup_logging_required",), ("p2_cap_followup_logging_required",), ("p2_round_limit_protected_path_owner_checkin",), ("p2_cap_owner_decision_required",), ("p2_cap_followup_logging_required",), 0, [], None))
        cli_sh = GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="active_pr_ops", repos=(REPO,), app_slug="code-mower-app"), transport=srv_dr.auth_transport, signer=_dummy_signer, clock=srv_dr.clock), transport=srv_dr.api_transport, shadow_status_context=GATE_SHADOW_STATUS_CONTEXT, repo_status_contexts={REPO: GATE_SHADOW_STATUS_CONTEXT})
        self.assertRaises(PermissionProfileError, cli_sh.create_issue, REPO, title="Code Mower P2 follow-up: PR #77", body=f'### PR #77\n\n<!-- CODE_MOWER_P2_FOLLOWUP: {{"head_sha":"{HEAD}","pr_number":77,"remaining_finding_ids":["codex:{6:020x}"]}} -->\n')
    def test_api_errors_reuse_existing_issue_and_live_evidence_recheck_blocks_stale_success(self) -> None:
        for err_kind, status in (("create_issue", 403), ("create_issue", 422), ("post_comment", 403), ("post_comment", 422)):
            server, seen_skip = _setup_p2_eligible_server(), []; setattr(server, "create_issue_status" if err_kind == "create_issue" else "post_comment_status", status)  # noqa: E702
            cli, rec = _make_reconciler(server); orig_ops = rec._reconcile_active_pr_ops; rec._reconcile_active_pr_ops = lambda *a, _s=seen_skip, _o=orig_ops, **k: (_s.append(k.get("skip_fix_round_dispatch")), _o(*a, **k))[1]  # noqa: E702
            with self.assertLogs("code_mower.github_app.reconciler", level="WARNING"): res = rec.reconcile_pr(REPO, PR_NUM)  # noqa: E701
            self.assertEqual((err_kind, status, res.status, res.verdict.state, res.verdict.reasons, cli.token_provider.is_halted, len(server.posted_comments), len(server.created_issues), seen_skip), (err_kind, status, "published", "pending", ("p2_cap_followup_logging_required",), False, 0, 0 if err_kind == "create_issue" else 1, [False]))
            if err_kind == "post_comment" and status == 422:
                server.post_comment_status, server.created_issues[0]["labels"] = None, []
                self.assertEqual(((rr := rec.reconcile_pr(REPO, PR_NUM)).verdict.state, rr.verdict.reasons, len(server.created_issues), len(server.posted_comments)), ("success", ("p2_round_limit_graduated",), 1, 1))
        srv_nb, srv_mm = _setup_p2_eligible_server(), _setup_p2_eligible_server(); srv_mm.issue_author_login, rec_mm = "actual-other-app[bot]", _make_reconciler(srv_mm)[1]  # noqa: E702
        with self.assertLogs("code_mower.github_app.reconciler", level="WARNING"): res_nb, res_mm1 = _make_reconciler(srv_nb, app_slug=None)[1].reconcile_pr(REPO, PR_NUM), rec_mm.reconcile_pr(REPO, PR_NUM)  # noqa: E701
        self.assertEqual((res_nb.verdict.reasons, len(srv_nb.created_issues), res_mm1.verdict.reasons, rec_mm.reconcile_pr(REPO, PR_NUM).verdict.reasons, len(srv_mm.created_issues), len(srv_mm.posted_comments)), (("p2_cap_followup_logging_required",), 0, ("p2_cap_followup_logging_required",), ("p2_cap_followup_logging_required",), 1, 0))
        proj = policy_parity.export_repo_policy_projection("version: 1\naudit:\n  p2_round_limit: 6\n  p2_followup_issue: 42\ngate:\n  publisher: cloud_app\n")
        self.assertEqual((proj["p2_followup_issue"], policy_parity.parse_repo_policy_projection(proj).p2_followup_issue, policy_parity.parse_repo_policy_projection({"p2_round_limit": 6, "gate_publisher": "cloud_app"}).p2_followup_issue), (42, 42, None))
        srv_mix, srv_many, srv_cl, srv_inc, srv_dup, srv_h3, srv_bad = (_setup_p2_eligible_server() for _ in range(7))
        srv_mix.commit_messages, srv_mix.prs[(REPO, PR_NUM)]["commits"], srv_many.issues_always_has_next, srv_inc.prs[(REPO, PR_NUM)]["commits"] = ["feat: a\n\nCODE_MOWER_BUILDER:antigravity", "fix: b\n\nCODE_MOWER_BUILDER:claude"], 2, True, 5
        srv_dup.commit_messages, srv_dup.prs[(REPO, PR_NUM)]["commits"], srv_dup.dup_commit_shas = ["feat: a\n\nCODE_MOWER_BUILDER:antigravity"] * 2, 2, True
        srv_bad.commit_messages, srv_bad.prs[(REPO, PR_NUM)]["commits"], srv_bad.bad_commit_sha = ["feat: a\n\nCODE_MOWER_BUILDER:antigravity"] * 2, 2, True
        srv_h3.commit_messages, srv_h3.prs[(REPO, PR_NUM)]["commits"] = ["feat: a\n\nCODE_MOWER_BUILDER:antigravity", "fix: b\n\nCODE_MOWER_BUILDER:claude"], 2; srv_h3.prs[(REPO, PR_NUM)]["labels"].append({"name": "needs-claude-audit"})  # noqa: E702
        srv_h3.check_runs[(REPO, SHAS[0])][1:3] = [{**audit_dispatch.AuditVerdictPayload(repo=REPO, pr_number=PR_NUM, head_sha=SHAS[0], lane="codex", verdict="blocked", digest="a" * 64, summary="P2", findings_count=1, findings=({"finding_id": f"codex:{2:020x}", "severity": "P2", "file": "src/mod_1.py", "line": 11, "title": TITLES[1]},)).to_check_run_payload(), "id": 200, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:01:00Z", "completed_at": "2026-12-14T00:01:00Z"}, {**audit_dispatch.AuditVerdictPayload(repo=REPO, pr_number=PR_NUM, head_sha=SHAS[0], lane="claude", verdict="blocked", digest="d" * 64, summary="P2", findings_count=1, findings=({"finding_id": f"claude:{1:020x}", "severity": "P2", "file": "src/init.py", "line": 3, "title": "Init check"},)).to_check_run_payload(), "id": 250, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:01:00Z", "completed_at": "2026-12-14T00:01:00Z"}]
        srv_h3.check_runs[(REPO, HEAD)].append({**audit_dispatch.AuditVerdictPayload(repo=REPO, pr_number=PR_NUM, head_sha=HEAD, lane="devin", verdict="pass", digest="e" * 64, summary="Clean", findings_count=0).to_check_run_payload(), "id": 299, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:11:00Z", "completed_at": "2026-12-14T00:11:00Z"})
        r_mix, r_inc, r_dup, r_h3, r_bad = (_make_reconciler(s)[1].reconcile_pr(REPO, PR_NUM) for s in (srv_mix, srv_inc, srv_dup, srv_h3, srv_bad))
        grad_m = [{"id": 9100, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:24:00Z", "body": p2_cap.format_p2_cap_graduation_marker(head_sha=HEAD, followup_issue="#777", counted_rounds=6, limit=6, remaining_finding_ids=(f"codex:{6:020x}",), pr_number=PR_NUM, base_ref="main", base_sha=BASE_SHA)}]
        srv_nobi, srv_nobi_mix = (_setup_p2_eligible_server(policy_text="version: 1\naudit:\n  p2_round_limit: 6\ngate:\n  publisher: cloud_app\n") for _ in range(2)); srv_nobi_mix.commit_messages, srv_nobi_mix.prs[(REPO, PR_NUM)]["commits"] = ["feat: a\n\nCODE_MOWER_BUILDER:antigravity", "fix: b\n\nCODE_MOWER_BUILDER:claude"], 2  # noqa: E702
        for s in (srv_mix, srv_inc, srv_dup, srv_h3, srv_bad, srv_nobi, srv_nobi_mix): s.comments[(REPO, PR_NUM)] = list(grad_m)  # noqa: E701
        r_mix_g, r_inc_g, r_dup_g, r_h3_g, r_bad_g, r_nb_ok, r_nb_mix = (_make_reconciler(s)[1].reconcile_pr(REPO, PR_NUM) for s in (srv_mix, srv_inc, srv_dup, srv_h3, srv_bad, srv_nobi, srv_nobi_mix))
        srv_mix.set_pr(REPO, 78, head_sha=HEAD, labels=("builder:antigravity",), repo_private=False); srv_mix.files[(REPO, 78)], _ = [{"filename": "src/ok.py", "status": "modified", "additions": 1, "deletions": 0}], srv_mix.check_runs[(REPO, HEAD)][0]["pull_requests"].append({"number": 78, "base": {"ref": "main"}})  # noqa: E702
        srv_mix.check_runs[(REPO, HEAD)].extend({**audit_dispatch.AuditVerdictPayload(repo=REPO, pr_number=78, head_sha=HEAD, lane=ln, verdict="pass", digest="c" * 64, summary="Clean", findings_count=0).to_check_run_payload(), "id": 900 + i, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:25:00Z", "completed_at": "2026-12-14T00:25:00Z"} for i, ln in enumerate(("codex", "claude")))
        r_peer_grad = _make_reconciler(srv_mix)[1].reconcile_pr(REPO, 78)
        with self.assertLogs("code_mower.github_app.reconciler", level="WARNING"): r_many = _make_reconciler(srv_many)[1].reconcile_pr(REPO, PR_NUM)  # noqa: E701
        srv_cl.on_pr_get_hook = lambda cnt, _s, _p, s=srv_cl: s.created_issues[-1].__setitem__("state", "closed") if s.created_issues else None; r_cl = _make_reconciler(srv_cl)[1].reconcile_pr(REPO, PR_NUM)  # noqa: E702
        self.assertEqual((r_mix.verdict.reasons, r_mix_g.verdict.reasons, r_inc.verdict.reasons, r_inc_g.verdict.reasons, r_dup.verdict.reasons, r_dup_g.verdict.reasons, r_h3.verdict.reasons, r_h3_g.verdict.reasons, r_bad.verdict.reasons, r_bad_g.verdict.reasons, r_nb_ok.verdict.reasons, r_nb_mix.verdict.reasons, r_peer_grad.verdict.state, sum(len(s.created_issues) for s in (srv_mix, srv_inc, srv_dup, srv_h3, srv_bad, srv_many)), r_many.verdict.reasons, r_cl.verdict.reasons, len(srv_cl.posted_comments)), (("p2_cap_followup_logging_required",), ("audit_blocked",), ("p2_cap_followup_logging_required",), ("audit_blocked",), ("p2_cap_followup_logging_required",), ("audit_blocked",), ("p2_cap_followup_logging_required",), ("audit_blocked",), ("p2_cap_followup_logging_required",), ("audit_blocked",), ("p2_round_limit_graduated",), ("audit_blocked",), "failure", 0, ("p2_cap_followup_logging_required",), ("pr_metadata_drifted",), 0))
        for fail_at, want_issues in ((4, 0), (6, 0), (8, 1)):
            srv_ev = _setup_p2_eligible_server()
            srv_ev.on_pr_get_hook = lambda cnt, sl, _p, at=fail_at, s=srv_ev: s.check_runs[(sl, HEAD)].__setitem__(0, {**s.check_runs[(sl, HEAD)][0], "conclusion": "failure"}) if cnt == at else None
            self.assertEqual((fail_at, (r := _make_reconciler(srv_ev)[1].reconcile_pr(REPO, PR_NUM)).verdict.state, r.verdict.reasons, len(srv_ev.created_issues), len(srv_ev.posted_comments)), (fail_at, "failure", ("ci_failed",), want_issues, 0))
        srv_lag, lag_skip = _setup_p2_eligible_server(), []; srv_lag.on_comments_get_hook = lambda sl, pr, s=srv_lag: s.comments[(sl, pr)].clear() if s.posted_comments else None  # noqa: E702
        rec_lag = _make_reconciler(srv_lag)[1]; orig_lag = rec_lag._reconcile_active_pr_ops; rec_lag._reconcile_active_pr_ops = lambda *a, **k: (lag_skip.append(k.get("skip_fix_round_dispatch")), orig_lag(*a, **k))[1]  # noqa: E702
        self.assertEqual((rec_lag.reconcile_pr(REPO, PR_NUM).verdict.reasons, rec_lag.reconcile_pr(REPO, PR_NUM).verdict.reasons, len(srv_lag.posted_comments), lag_skip), (("p2_cap_followup_logging_required",), ("p2_cap_followup_logging_required",), 1, [True, True]))
