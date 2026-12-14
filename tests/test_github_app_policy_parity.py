"""Unit tests for Hosted Cloud Gate policy parity (#1159, #1300)."""
from __future__ import annotations

import base64, hashlib, json, os, tempfile, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs
from code_mower import audit_publication, p2_cap
from code_mower.github_app import GATE_SHADOW_STATUS_CONTEXT, GATE_STATUS_CONTEXT, GitHubAPIError, GitHubAppClient, InstallationTokenProvider, PermissionProfileError, PullRequestSnapshot, RawHttpResponse, Reconciler, default_metadata_gate_evaluator, policy_parity
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _json_response, _make_config
SHAS, FID_A, FID_B, CI_OK = tuple(f"{i:040x}" for i in range(1, 9)), "codex:11111111111111111111", "codex:22222222222222222222", {"name": "ci/unit", "status": "completed", "conclusion": "success"}
def _make_pub_comment(*, repo_id: int, repo: str, pr_number: int, head_sha: str, lane: str, verdict: str, run_id: int, comment_id: int, created_at: int, findings: list[dict[str, Any]] | None = None, delta_envelope: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    val: dict[str, Any] = {"schema": audit_publication.SCHEMA, "repository_id": repo_id, "pr_number": pr_number, "head_sha_start": head_sha, "head_sha_end": head_sha, "lane": lane, "verdict": verdict, "created_at": created_at, "source_run_id": run_id + 1000, "source_run_attempt": 1, "source_job_id": run_id + 2000, **({"findings": findings, "findings_total": len(findings), "findings_truncated": False} if findings is not None else {}), **({"delta_envelope": f"{base64.urlsafe_b64encode(re_b := json.dumps(delta_envelope, separators=(',', ':'), sort_keys=True).encode()).decode('ascii')}.{hashlib.sha256(re_b).hexdigest()}"} if delta_envelope is not None else {})}
    run_stub = {"id": run_id, "path": audit_publication.WORKFLOW, "name": audit_publication.WORKFLOW_NAME, "event": "repository_dispatch", "run_attempt": 1, "head_branch": "main", "head_sha": "f" * 40, "status": "completed", "conclusion": "success", "repository": {"id": repo_id, "full_name": repo, "default_branch": "main", "private": False}, "head_repository": {"id": repo_id, "full_name": repo}}
    body, jobs = audit_publication.render(val, run_stub, comment_id), [{"id": run_id * 10, "run_id": run_id, "status": "completed", "conclusion": "success", "name": f"Local audit pr={pr_number} comment={comment_id} digest={audit_publication.digest(audit_publication.canonical(val))}"}]
    return {"id": comment_id, "user": {"login": "github-actions[bot]"}, "body": body, "created_at": policy_parity.utc_iso_from_epoch(created_at)}, {**run_stub, "publication_jobs": jobs}, jobs
def _wf_run(rid: int, path: str, pr_number: int, sha: str, suite_id: int) -> dict[str, Any]:
    return {"id": rid, "path": path, "event": "pull_request", "head_branch": f"feat/{pr_number}", "head_sha": sha, "check_suite_id": suite_id, "repository": {"id": 101, "full_name": "acme/widget"}, "head_repository": {"id": 101, "full_name": "acme/widget"}, "pull_requests": [{"number": pr_number, "base": {"ref": "main", "repo": {"id": 101}}, "head": {"ref": f"feat/{pr_number}", "sha": sha}}]}
def _hk_chk(name: str, rid: int, sid: int, conc: str = "failure") -> dict[str, Any]:
    return {"name": name, "status": "completed", "conclusion": conc, "app": {"slug": "github-actions"}, "check_suite": {"id": sid}, "details_url": f"https://github.com/acme/widget/actions/runs/{rid}/job/1"}
def _dec(cid: int, login: str, payload: dict[str, Any] | str, created_at: str = "2026-12-14T00:05:00Z") -> dict[str, Any]:
    return {"id": cid, "user": {"login": login}, "created_at": created_at, "body": f"<!-- CODE_MOWER_DECISION: {payload if isinstance(payload, str) else json.dumps(payload)} -->"}
class _PolicyFakeServer(FakeGitHubServer):
    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.config_by_ref, self.compares, self.paths = {}, {}, []
    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        base, _, query = url.split("https://api.github.com", 1)[1].partition("?")
        parts, _ = base.strip("/").split("/"), self.paths.append(base)
        slug, tail = f"{parts[1]}/{parts[2]}".lower(), parts[3:]
        if method == "GET" and tail == ["contents", "code-mower.yml"]:
            st, text = self.config_by_ref.get((slug, parse_qs(query).get("ref", [""])[0]), (404, ""))
            return _json_response(st, {"message": "unavailable"}) if st != 200 else _json_response(200, {"type": "file", "path": "code-mower.yml", "encoding": "base64", "size": len(text.encode()), "content": base64.b64encode(text.encode()).decode()})
        if method == "GET" and len(tail) == 2 and tail[0] == "compare" and "..." in tail[1]:
            return _json_response(200, pl) if (pl := self.compares.get((slug, *(s.lower() for s in tail[1].split("...", 1))))) is not None else _json_response(404, {"message": "not found"})
        return super().api_transport(method, url, headers, body, timeout)
class PolicyParityTests(unittest.TestCase):
    def _client_and_rec(self, server: _PolicyFakeServer, *, allow_cfg: bool | None = True, repo_modes: dict[str, str] | None = None, shadow_ctx: str | None = None, default_branches: dict[str, str] | None = None, trusted_creators: tuple[str, ...] = ()) -> tuple[GitHubAppClient, Reconciler]:
        prov = InstallationTokenProvider(_make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=True, app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=allow_cfg, repo_default_branches=default_branches, shadow_status_context=shadow_ctx)
        return cli, Reconciler(cli, clock=server.clock, decision_authorities=(), repo_modes=repo_modes, shadow_status_context=shadow_ctx, trusted_audit_creators=trusted_creators)
    def test_single_file_config_read_boundaries_and_fail_closed_defaults(self) -> None:
        server, cfg_yml = _PolicyFakeServer(profile_name="active", allow_actions_read=True), "version: 1\nowner_surface:\n  owner_login: repo-owner\naudit:\n  p2_round_limit: 4\n  protected_paths:\n    - .github/workflows/\n    - security/\ndecisions:\n  authorities:\n    - triage-bot\ngate:\n  publisher: cloud_app\n"
        server.config_by_ref[("acme/widget", "main")] = (200, cfg_yml)
        for cfg_flag, branches in ((False, {"acme/widget": "main"}), (True, None)):
            self.assertRaises(PermissionProfileError, self._client_and_rec(server, allow_cfg=cfg_flag, default_branches=branches)[0].get_default_branch_config_text, "acme/widget", "main")
        with mock.patch.dict(os.environ, {"CODE_MOWER_GITHUB_APP_ALLOW_CONFIG_READ": "true", "CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON": json.dumps({"acme/widget": cfg_yml})}):
            cli_env, rec_env = self._client_and_rec(server, allow_cfg=None, default_branches={"acme/widget": "main"})
            self.assertTrue(cli_env.allow_single_file_config_read and rec_env._repo_policies["acme/widget"].p2_round_limit == 4)
        with tempfile.TemporaryDirectory() as td:
            (emp := Path(td) / "empty.json").write_text("  ", encoding="utf-8")
            [self.assertRaises(ValueError, policy_parity.load_repo_policies_from_env, e) for e in ({"CODE_MOWER_GITHUB_APP_REPO_POLICIES_FILE": str(emp)}, {"CODE_MOWER_GITHUB_APP_REPO_POLICIES_FILE": str(Path(td) / "missing.json")}, {"CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON": json.dumps({"Acme/Widget": cfg_yml, "acme/widget": cfg_yml})})]
        cli, _ = self._client_and_rec(server, allow_cfg=True, default_branches={"acme/widget": "main"})
        [self.assertRaises(PermissionProfileError, cli.request, "GET", p) for p in ("/repos/acme/widget/contents/code-mower.yml?ref=main", f"/repos/acme/widget/compare/{SHAS[0]}...{SHAS[1]}")]
        server.set_pr("acme/widget", 9, head_sha=SHAS[0], labels=("builder:codex",), repo_private=False)
        _, pol = cli.get_pull_request("acme/widget", 9), policy_parity.parse_repo_policy_text(cli.get_default_branch_config_text("acme/widget", "main"))
        self.assertEqual((pol.p2_round_limit, pol.protected_paths, pol.decision_authorities, pol.owner_logins, pol.gate_publisher, pol.policy_error), (4, (".github/workflows/", "security/"), ("repo-owner", "triage-bot"), ("repo-owner",), "cloud_app", None))
        [self.assertRaises(PermissionProfileError, cli.request, "GET", p) for p in ("/repos/acme/widget/contents/README.md?ref=main", "/repos/acme/widget/contents/code-mower.yml", "/repos/acme/widget/contents/code-mower.yml?ref=feat/other", "/repos/acme/widget/contents/code-mower.yml?ref=refs/pull/12/head", f"/repos/acme/widget/contents/code-mower.yml?ref={SHAS[0]}", "/repos/acme/widget/contents/code-mower.yml?ref=main&extra=1")]
        server.files[("acme/widget", 9)], _, _ = [{"filename": "security/a.py", "status": "modified", "additions": 2, "deletions": 0}], server.set_checks("acme/widget", SHAS[0], [CI_OK]), server.add_attested_audit("acme/widget", SHAS[0], lane="claude")
        for st, txt, want_err in ((403, "", "repo_policy_read_forbidden"), (404, "", "repo_policy_not_found"), (200, "not: [valid", "repo_policy_invalid")):
            server.config_by_ref[("acme/widget", "main")] = (st, txt)
            r_err = self._client_and_rec(server, allow_cfg=True)[1].reconcile_pr("acme/widget", 9)
            self.assertEqual((r_err.status, r_err.verdict.state, r_err.verdict.reasons, cli.token_provider.is_halted), ("published", "pending", (want_err,), False))
        server.config_by_ref[("acme/widget", "main")] = (404, "")
        self.assertRaises(GitHubAPIError, cli.get_default_branch_config_text, "acme/widget", "main")
        server.config_by_ref[("acme/widget", "main")], server.reviews[("acme/widget", 9)], _, (_, rec_pub) = (200, "version: 1\nowner_surface:\n  owner_login: repo-owner\naudit:\n  protected_paths:\n    - security/\ngate:\n  publisher: actions\n"), [{"id": 1, "user": {"login": "repo-owner"}, "state": "APPROVED", "commit_id": SHAS[0], "submitted_at": "2026-12-14T00:05:00Z"}], server.comments[("acme/widget", 9)].append(_dec(950, "random-user", {"id": "D-X", "scope": "finding", "finding_id": FID_A, "by": "owner"})), self._client_and_rec(server, allow_cfg=True)
        res_act, server.prs[("acme/widget", 9)]["base"]["sha"], server.config_by_ref[("acme/widget", "main")] = rec_pub.reconcile_pr("acme/widget", 9), SHAS[7], (200, cfg_yml)
        res_tip, _ = rec_pub.reconcile_pr("acme/widget", 9), server.comments[("acme/widget", 9)].pop()
        server.prs[("acme/widget", 9)]["base"]["repo"]["private"], cli_p, rec_p = True, *self._client_and_rec(server, allow_cfg=True)
        v_priv, cmp_priv = rec_p.reconcile_pr("acme/widget", 9).verdict, cli_p.compare_commits_metadata("acme/widget", SHAS[0], SHAS[1])
        [self.assertRaises(PermissionProfileError, cli_p.request, "GET", p) for p in ("/repos/acme/widget/contents/code-mower.yml?ref=main", f"/repos/acme/widget/compare/{SHAS[0]}...{SHAS[1]}")]
        server.prs[("acme/widget", 9)]["base"]["repo"].pop("private", None)
        cli.get_pull_request("acme/widget", 9)
        self.assertRaises(PermissionProfileError, cli.request, "GET", "/repos/acme/widget/contents/code-mower.yml?ref=main")
        server.prs[("acme/widget", 9)]["base"]["repo"]["private"] = False
        self.assertEqual((v_priv.state, v_priv.reasons, cmp_priv, any("/timeline" in p for p in server.paths), res_act.status, res_act.verdict.state, res_tip.status, res_tip.verdict.state, res_tip.verdict.context, all(policy_parity.parse_repo_policy_text(b).policy_error == "repo_policy_invalid" for b in ("version: 1\naudit:\n  p2_round_limit: 0\n", "version: 1\ngate:\n  publisher: bogus\n", "not: [valid")), policy_parity.merge_decision_authorities(("Repo-Owner",), ("app-admin",), env={"CODE_MOWER_DECISION_AUTHORITIES": "env-owner,repo-owner"}, include_env=True)), ("pending", ("repo_policy_private_config_required",), None, False, "shadow_observed", "success", "published", "success", GATE_STATUS_CONTEXT, True, ("repo-owner", "app-admin", "env-owner")))
    def test_code_mower_decision_waivers_for_findings_and_protected_paths(self) -> None:
        head = SHAS[0]
        pub_c, run_full, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=head, lane="codex", verdict="BLOCKED", run_id=501, comment_id=901, created_at=1_700_000_100, findings=[{"finding_id": FID_A, "severity": "P2", "file": "src/a.py", "line": 12, "title": "Handle retry timeout"}, {"finding_id": "codex:33333333333333333333", "severity": "P3", "file": "src/a.py", "line": 20, "title": "Nit"}])
        _snap = lambda comments, files=("src/a.py",), cr=False, p3=False, bc="", author="builder-bot", ovr=False: PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=10, head_sha=head, state="open", draft=False, author=author, labels=("builder:antigravity", "codex-audit-blocked"), head_ref="antigravity/fix", base_ref="main", updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=files, check_runs=(CI_OK,), comments=comments, publication_runs={501: run_full}, actions_read_enabled=True, decision_authorities=("other-auth",) if ovr else ("triage-bot",), decision_authorities_override=ovr, owner_logins=("repo-owner",), owner_changes_requested=cr, repo_policy=policy_parity.RepoPolicy(p3_is_blocker=p3, decision_authorities=("triage-bot",)) if (p3 or ovr) else None, latest_base_change_at=bc)  # noqa: E731
        kv_ok, kv_new, prot, p_ok = _dec(903, "triage-bot", f'id=D-1 scope=finding finding_id="{FID_A}" by=owner ref="#99"'), _dec(912, "triage-bot", f'id=D-1 scope=finding finding_id="{FID_A}" by=owner ref="#99"', "2026-12-14T00:07:00Z"), (".github/workflows/ci.yml",), _dec(907, "repo-owner", {"id": "D-P1", "scope": "protected_path", "by": "owner", "head_sha": head}, "2026-12-14T00:05:00Z")
        self.assertEqual((default_metadata_gate_evaluator(_snap((pub_c, _dec(902, "random-user", f'id=D-1 scope=finding finding_id="{FID_A}" by=owner')))).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok))).state, default_metadata_gate_evaluator(_snap((pub_c, kv_ok), ovr=True)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok), bc="2026-12-14T00:06:00Z")).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok), p3=True)).reasons, default_metadata_gate_evaluator(_snap((pub_c, _dec(904, "triage-bot", {"id": "D-2", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head})))).state, default_metadata_gate_evaluator(_snap((pub_c, _dec(911, "triage-bot", {"id": "D-B", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head, "base_ref": "other"})))).reasons, default_metadata_gate_evaluator(_snap((pub_c, _dec(905, "repo-owner", {"id": "D-T", "scope": "topic", "resolves": "retry timeout", "by": "owner", "head_sha": head})))).reasons, default_metadata_gate_evaluator(_snap((pub_c, _dec(906, "repo-owner", {"id": "D-3", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": SHAS[1]})))).reasons), (("audit_blocked",), "success", ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), "success", ("audit_blocked",), ("audit_blocked",), ("audit_blocked",)))
        self.assertEqual((default_metadata_gate_evaluator(_snap((pub_c, kv_ok), prot)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok), (".github/workflows",))).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), prot)).state, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), prot, author="repo-owner")).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_new, p_ok), prot, bc="2026-12-14T00:06:00Z")).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, _dec(908, "triage-bot", {"id": "D-P2", "scope": "protected_path", "by": "owner", "head_sha": head})), prot)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, _dec(909, "repo-owner", {"id": "D-P3", "scope": "protected_path", "by": "owner", "head_sha": SHAS[1]})), prot)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, _dec(910, "repo-owner", {"id": "D-P4", "scope": "protected_path", "by": "orchestrator", "head_sha": head})), prot)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), prot, True)).reasons), (("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), "success", ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",)))
        self.assertEqual(default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), ({"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 2, "deletions": 0}, {"filename": "tests/test_x.py", "status": "removed", "additions": 0, "deletions": 15}))).reasons, ("test_integrity_guard_triggered",))
    def test_p2_round_limit_auto_graduation_and_protected_path_checkin_e2e(self) -> None:
        server, comments, head = _PolicyFakeServer(profile_name="active", allow_actions_read=True), [], SHAS[5]
        server.config_by_ref[("acme/widget", "main")] = (200, "version: 1\naudit:\n  p2_round_limit: 6\ngate:\n  publisher: cloud_app\n")
        for idx in range(6):
            sha, rf = SHAS[idx], [{"finding_id": f"codex:{(idx + 1):020x}", "severity": "P2", "file": f"src/mod_{idx}.py", "line": 10 + idx, "title": f"Refine check {idx}"}] + ([{"finding_id": FID_B, "severity": "P2", "file": "src/init.py", "line": 3, "title": "Init check"}] if idx == 0 else [])
            for lane, verd, fnds, off in (("codex", "BLOCKED", rf, 0), ("claude", "PASS", [], 1)):
                c, r, j = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=sha, lane=lane, verdict=verd, run_id=600 + idx * 2 + off, comment_id=1000 + idx * 2 + off, created_at=1_700_000_000 + idx * 120 + off * 10, findings=fnds)
                comments.append(c)
                server.workflow_runs[("acme/widget", r["id"])], server.workflow_run_jobs[("acme/widget", r["id"])] = r, j
            if idx == 2:
                server.workflow_runs[("acme/widget", 888)], server.workflow_runs[("acme/widget", 889)] = _wf_run(888, ".github/workflows/code-mower-agent-pr-labeler.yml", 42, sha, 8880), _wf_run(889, ".github/workflows/ci.yml", 42, sha, 8890)
            server.statuses[("acme/widget", sha)], _ = [{"context": GATE_SHADOW_STATUS_CONTEXT, "state": "failure"}], server.set_checks("acme/widget", sha, [_hk_chk("label", 888, 8880), _hk_chk("label", 889, 8890, "success")] if idx == 2 else [CI_OK])
            if idx > 0:
                server.compares[("acme/widget", SHAS[idx - 1], sha)] = {"status": "ahead", "files": [{"filename": "src/init.py" if idx == 1 else f"src/mod_{idx - 1}.py", "status": "modified"}]}
        c_opt, r_opt, j_opt = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=head, lane="coderabbit", verdict="PASS", run_id=790, comment_id=1890, created_at=1_700_000_890, findings=[])
        server.workflow_runs[("acme/widget", 790)], server.workflow_run_jobs[("acme/widget", 790)], comments = r_opt, j_opt, [*comments, c_opt]
        server.set_pr("acme/widget", 42, head_sha=head, labels=("builder:antigravity", "needs-codex-audit", "codex-audit-blocked"), repo_private=False)
        server.files[("acme/widget", 42)], grad_body, (_, rec_active) = [{"filename": "src/mod_5.py", "status": "modified", "additions": 4, "deletions": 2}], p2_cap.format_p2_cap_graduation_marker(head_sha=head, followup_issue="#777", counted_rounds=6, limit=6, remaining_finding_ids=(f"codex:{6:020x}",), pr_number=42), self._client_and_rec(server, allow_cfg=True, trusted_creators=("trusted-auditor[bot]",))
        grad_c, server.comments[("acme/widget", 42)] = {"id": 1900, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:05:00Z", "body": grad_body}, [*comments, {"id": 1899, "user": {"login": "github-actions[bot]"}, "created_at": "2026-12-14T00:05:00Z", "body": grad_body}]
        v_pend = rec_active.reconcile_pr("acme/widget", 42).verdict
        server.comments[("acme/widget", 42)], server.timelines[("acme/widget", 42)] = [*comments, grad_c], [{"event": "base_ref_changed", "created_at": "2026-12-14T00:06:00Z"}]
        v_ret, server.timelines[("acme/widget", 42)] = rec_active.reconcile_pr("acme/widget", 42).verdict, []
        res_ok, res_sh = rec_active.reconcile_pr("acme/widget", 42).verdict, self._client_and_rec(server, allow_cfg=True, repo_modes={"acme/widget": "shadow"}, shadow_ctx=GATE_SHADOW_STATUS_CONTEXT)[1].reconcile_pr("acme/widget", 42).verdict
        self.assertEqual((v_pend.reasons, v_ret.reasons, res_ok.state, res_ok.reasons, res_ok.context, res_sh.state, res_sh.context), (("p2_cap_followup_logging_required",), ("p2_cap_followup_logging_required",), "success", ("p2_round_limit_graduated",), GATE_STATUS_CONTEXT, "success", GATE_SHADOW_STATUS_CONTEXT))
        server.statuses[("acme/widget", head)].append({"context": "code-mower/audit/codex", "state": "failure", "creator": {"login": "trusted-auditor[bot]"}})
        v_nb, _ = rec_active.reconcile_pr("acme/widget", 42).verdict, server.statuses[("acme/widget", head)].pop()
        server.files[("acme/widget", 42)] = [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 4, "deletions": 2}]
        v_pr = rec_active.reconcile_pr("acme/widget", 42).verdict
        c_p3, r_p3, j_p3 = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=head, lane="codex", verdict="BLOCKED", run_id=798, comment_id=1998, created_at=1_700_000_998, findings=[{"finding_id": f"codex:{6:020x}", "severity": "P2", "file": "src/mod_5.py", "line": 15, "title": "P2"}, {"finding_id": "codex:aaaaaaaaaaaaaaaaaaaa", "severity": "P3", "file": "src/mod_5.py", "line": 16, "title": "P3 blocker"}], delta_envelope={"schema_version": "code_mower.deltaEnvelope.v1", "lane": "codex", "head_sha": head, "base_sha": "e" * 40, "verdict": "BLOCKED", "policy_digest": "a" * 64, "blocker_severities": ["P0", "P1", "P2", "P3"], "finding_ids": [f"codex:{6:020x}", "codex:aaaaaaaaaaaaaaaaaaaa"], "findings_complete": True, "created_at": "2026-12-14T00:00:00Z"})
        server.files[("acme/widget", 42)], server.workflow_runs[("acme/widget", 798)], server.workflow_run_jobs[("acme/widget", 798)], server.comments[("acme/widget", 42)] = [{"filename": "src/mod_5.py", "status": "modified", "additions": 4, "deletions": 2}], r_p3, j_p3, [*comments[:-3], c_p3, *comments[-2:], grad_c]
        v_p3 = rec_active.reconcile_pr("acme/widget", 42).verdict
        c_cb, r_cb, j_cb = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=head, lane="claude", verdict="BLOCKED", run_id=799, comment_id=1999, created_at=1_700_000_999, findings=[{"finding_id": "claude:33333333333333333333", "severity": "P2", "file": "src/mod_5.py", "line": 12, "title": "Peer P2"}])
        server.files[("acme/widget", 42)], server.workflow_runs[("acme/widget", 799)], server.workflow_run_jobs[("acme/widget", 799)], server.comments[("acme/widget", 42)] = [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 4, "deletions": 2}], r_cb, j_cb, [*comments[:-2], c_cb, grad_c]
        self.assertEqual((v_nb.reasons, v_pr.state, v_pr.reasons, v_p3.reasons, rec_active.reconcile_pr("acme/widget", 42).verdict.reasons), (("audit_blocked",), "pending", ("p2_round_limit_protected_path_owner_checkin",), ("audit_blocked",), ("audit_blocked",)))
    def test_agent_pr_labeler_check_classification_issue_1300(self) -> None:
        server, head = _PolicyFakeServer(profile_name="active", allow_actions_read=True), SHAS[0]
        server.set_pr("acme/widget", 749, head_sha=head, labels=("builder:codex",))
        server.files[("acme/widget", 749)], _, server.workflow_runs[("acme/widget", 801)], server.workflow_runs[("acme/widget", 802)], (_, rec) = [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}], server.add_attested_audit("acme/widget", head, lane="claude"), _wf_run(801, ".github/workflows/code-mower-agent-pr-labeler.yml", 749, head, 8010), _wf_run(802, ".github/workflows/ci.yml", 749, head, 8020), self._client_and_rec(server, allow_cfg=False)
        for chk_name in ("label", "agent-pr-labeler", "code-mower-agent-pr-labeler / label"):
            server.set_checks("acme/widget", head, [CI_OK, _hk_chk(chk_name, 801, 8010)])
            self.assertEqual(rec.reconcile_pr("acme/widget", 749).verdict.state, "success")
        for fpath, checks, want in (("src/app.py", [_hk_chk("label", 801, 8010, "success")], ("ci_missing",)), (".github/workflows/code-mower-agent-pr-labeler.yml", [CI_OK, _hk_chk("label", 801, 8010)], ("ci_failed",)), ("src/app.py", [CI_OK, _hk_chk("label", 802, 8020)], ("ci_failed",))):
            server.files[("acme/widget", 749)], _ = [{"filename": fpath, "status": "modified", "additions": 2, "deletions": 0}], server.set_checks("acme/widget", head, checks)
            self.assertEqual(rec.reconcile_pr("acme/widget", 749).verdict.reasons, want)
