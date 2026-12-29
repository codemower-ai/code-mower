"""Unit tests for Hosted Cloud Gate policy parity (#1159, #1300)."""
from __future__ import annotations
import base64, hashlib, http.client, io, json, os, socket, tempfile, threading, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs
from code_mower import audit_publication, config as cm_config, p2_cap
from code_mower.github_app import GATE_SHADOW_STATUS_CONTEXT, GATE_STATUS_CONTEXT, GitHubAPIError, GitHubAppClient, InstallationTokenProvider, PermissionProfileError, PullRequestSnapshot, QueuedTaskDispatcher, RawHttpResponse, Reconciler, ReconciliationTask, cli as github_app_cli, compute_webhook_signature, default_metadata_gate_evaluator, has_exact_head_owner_gate_override, policy_parity
from tests.test_github_app import WEBHOOK_HMAC_FIXTURE, FakeGitHubServer, _dummy_signer, _json_response, _make_config
SHAS, FID_A, FID_B, CI_OK = tuple(f"{i:040x}" for i in range(1, 9)), "codex:11111111111111111111", "codex:22222222222222222222", {"name": "ci/unit", "status": "completed", "conclusion": "success"}
def _make_pub_comment(*, repo_id: int, repo: str, pr_number: int, head_sha: str, lane: str, verdict: str, run_id: int, comment_id: int, created_at: int, findings: list[dict[str, Any]] | None = None, delta_envelope: dict[str, Any] | None = None, base_ref: str | None = None) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    val: dict[str, Any] = {"schema": audit_publication.SCHEMA, "repository_id": repo_id, "pr_number": pr_number, "head_sha_start": head_sha, "head_sha_end": head_sha, "lane": lane, "verdict": verdict, "created_at": created_at, "source_run_id": run_id + 1000, "source_run_attempt": 1, "source_job_id": run_id + 2000, **({"base_ref": base_ref} if base_ref is not None else {}), **({"findings": findings, "findings_total": len(findings), "findings_truncated": False} if findings is not None else {}), **({"delta_envelope": f"{base64.urlsafe_b64encode(re_b := json.dumps(delta_envelope, separators=(',', ':'), sort_keys=True).encode()).decode('ascii')}.{hashlib.sha256(re_b).hexdigest()}"} if delta_envelope is not None else {})}
    run_stub = {"id": run_id, "path": audit_publication.WORKFLOW, "name": audit_publication.WORKFLOW_NAME, "event": "repository_dispatch", "run_attempt": 1, "head_branch": "main", "head_sha": "f" * 40, "status": "completed", "conclusion": "success", "repository": {"id": repo_id, "full_name": repo, "default_branch": "main", "private": False}, "head_repository": {"id": repo_id, "full_name": repo}}
    body, jobs = audit_publication.render(val, run_stub, comment_id), [{"id": run_id * 10, "run_id": run_id, "status": "completed", "conclusion": "success", "name": f"Local audit pr={pr_number} comment={comment_id} digest={audit_publication.digest(audit_publication.canonical(val))}"}]
    return {"id": comment_id, "user": {"login": "github-actions[bot]"}, "body": body, "created_at": policy_parity.utc_iso_from_epoch(created_at)}, {**run_stub, "publication_jobs": jobs}, jobs
_wf_run = lambda rid, path, pr_number, sha, suite_id: {"id": rid, "path": path, "event": "pull_request", "head_branch": f"feat/{pr_number}", "head_sha": sha, "check_suite_id": suite_id, "repository": {"id": 101, "full_name": "acme/widget"}, "head_repository": {"id": 101, "full_name": "acme/widget"}, "pull_requests": [{"number": pr_number, "base": {"ref": "main", "repo": {"id": 101}}, "head": {"ref": f"feat/{pr_number}", "sha": sha}}]}  # noqa: E731
_hk_chk = lambda name, rid, sid, conc="failure": {"name": name, "status": "completed", "conclusion": conc, "app": {"slug": "github-actions"}, "check_suite": {"id": sid}, "details_url": f"https://github.com/acme/widget/actions/runs/{rid}/job/1"}  # noqa: E731
_dec = lambda cid, login, payload, created_at="2026-12-14T00:05:00Z": {"id": cid, "user": {"login": login}, "created_at": created_at, "body": f"<!-- CODE_MOWER_DECISION: {payload if isinstance(payload, str) else json.dumps(payload)} -->"}  # noqa: E731
class _PolicyFakeServer(FakeGitHubServer):
    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw), setattr(self, "config_by_ref", {}), setattr(self, "compares", {}), setattr(self, "paths", [])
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
    def _client_and_rec(self, server: _PolicyFakeServer, *, allow_cfg: bool | None = True, repo_modes: dict[str, str] | None = None, shadow_ctx: str | None = None, default_branches: dict[str, str] | None = None, trusted_creators: tuple[str, ...] = (), p2_diff_provider: Any = None, repo_policies: dict[str, policy_parity.RepoPolicy] | None = None) -> tuple[GitHubAppClient, Reconciler]:
        prov = InstallationTokenProvider(_make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=True, app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=allow_cfg, repo_default_branches=default_branches, shadow_status_context=shadow_ctx)
        return cli, Reconciler(cli, clock=server.clock, decision_authorities=(), repo_modes=repo_modes, shadow_status_context=shadow_ctx, trusted_audit_creators=trusted_creators, p2_diff_provider=p2_diff_provider, repo_policies=repo_policies)
    def test_single_file_config_read_boundaries_and_fail_closed_defaults(self) -> None:
        server, cfg_yml = _PolicyFakeServer(profile_name="active", allow_actions_read=True), "version: 1\nowner_surface:\n  owner_login: repo-owner\naudit:\n  p2_round_limit: 4\n  protected_paths:\n    - .github/workflows/\n    - security/\ndecisions:\n  authorities:\n    - triage-bot\ngate:\n  publisher: cloud_app\n"
        server.config_by_ref[("acme/widget", "main")] = (200, cfg_yml)
        for cfg_flag, branches in ((False, {"acme/widget": "main"}), (True, None)):
            self.assertRaises(PermissionProfileError, self._client_and_rec(server, allow_cfg=cfg_flag, default_branches=branches)[0].get_default_branch_config_text, "acme/widget", "main")
        with mock.patch.dict(os.environ, {"CODE_MOWER_GITHUB_APP_ALLOW_CONFIG_READ": "true"}):
            cli_env, rec_env = self._client_and_rec(server, allow_cfg=None, default_branches={"acme/widget": "main"})
            self.assertTrue(cli_env.allow_single_file_config_read and rec_env._repo_policies == {})
        for removed_env in (
            {"CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON": json.dumps({"acme/widget": cfg_yml})},
            {"CODE_MOWER_GITHUB_APP_REPO_POLICIES_FILE": "/tmp/removed.json"},
        ):
            with mock.patch.dict(os.environ, removed_env):
                self.assertRaisesRegex(ValueError, "CODE_MOWER_GITHUB_APP_REPO_POLICIES_", self._client_and_rec, server, allow_cfg=True)
        cli, _ = self._client_and_rec(server, allow_cfg=True, default_branches={"acme/widget": "main"})
        [self.assertRaises(PermissionProfileError, cli.request, "GET", p) for p in ("/repos/acme/widget/contents/code-mower.yml?ref=main", f"/repos/acme/widget/compare/{SHAS[0]}...{SHAS[1]}")]
        server.set_pr("acme/widget", 9, head_sha=SHAS[0], labels=("builder:codex",), repo_private=False), cli.get_pull_request("acme/widget", 9)
        pol = policy_parity.parse_repo_policy_text(cli.get_default_branch_config_text("acme/widget", "main"))
        self.assertEqual((pol.p2_round_limit, pol.protected_paths, pol.decision_authorities, pol.owner_logins, pol.gate_publisher, pol.policy_error), (4, (".github/workflows/", "security/"), ("repo-owner", "triage-bot"), ("repo-owner",), "cloud_app", None))
        [self.assertRaises(PermissionProfileError, cli.request, "GET", p) for p in ("/repos/acme/widget/contents/README.md?ref=main", "/repos/acme/widget/contents/code-mower.yml", "/repos/acme/widget/contents/code-mower.yml?ref=feat/other", "/repos/acme/widget/contents/code-mower.yml?ref=refs/pull/12/head", f"/repos/acme/widget/contents/code-mower.yml?ref={SHAS[0]}", "/repos/acme/widget/contents/code-mower.yml?ref=main&extra=1")]
        server.files[("acme/widget", 9)], _, _ = [{"filename": "security/a.py", "status": "modified", "additions": 2, "deletions": 0}], server.set_checks("acme/widget", SHAS[0], [CI_OK]), server.add_attested_audit("acme/widget", SHAS[0], lane="claude")
        [self.assertEqual((server.config_by_ref.__setitem__(("acme/widget", "main"), (st, txt)) or (r_err := self._client_and_rec(server, allow_cfg=True)[1].reconcile_pr("acme/widget", 9)).status, r_err.verdict.state, r_err.verdict.reasons, cli.token_provider.is_halted), ("published", "pending", (want_err,), False)) for st, txt, want_err in ((403, "", "repo_policy_read_forbidden"), (404, "", "repo_policy_not_found"), (200, "not: [valid", "repo_policy_invalid"))]
        server.config_by_ref.__setitem__(("acme/widget", "main"), (404, "")), self.assertRaises(GitHubAPIError, cli.get_default_branch_config_text, "acme/widget", "main")
        server.config_by_ref[("acme/widget", "main")], server.reviews[("acme/widget", 9)], _, (_, rec_pub) = (200, "version: 1\nowner_surface:\n  owner_login: repo-owner\naudit:\n  protected_paths:\n    - security/\ngate:\n  publisher: actions\n"), [{"id": 1, "user": {"login": "repo-owner"}, "state": "APPROVED", "commit_id": SHAS[0], "submitted_at": "2026-12-14T00:05:00Z"}], server.comments[("acme/widget", 9)].append(_dec(950, "random-user", {"id": "D-X", "scope": "finding", "finding_id": FID_A, "by": "owner"})), self._client_and_rec(server, allow_cfg=True)
        res_act, server.prs[("acme/widget", 9)]["base"]["sha"], server.config_by_ref[("acme/widget", "main")] = rec_pub.reconcile_pr("acme/widget", 9), SHAS[7], (200, cfg_yml)
        res_tip, _ = rec_pub.reconcile_pr("acme/widget", 9), server.comments[("acme/widget", 9)].pop()
        server.prs[("acme/widget", 9)]["base"]["repo"]["private"], cli_p, rec_p = True, *self._client_and_rec(server, allow_cfg=True)
        v_priv, cmp_priv = rec_p.reconcile_pr("acme/widget", 9).verdict, cli_p.compare_commits_metadata("acme/widget", SHAS[0], SHAS[1])
        [self.assertRaises(PermissionProfileError, cli_p.request, "GET", p) for p in ("/repos/acme/widget/contents/code-mower.yml?ref=main", f"/repos/acme/widget/compare/{SHAS[0]}...{SHAS[1]}")]
        v_priv_ok = self._client_and_rec(server, allow_cfg=True, repo_policies={"acme/widget": policy_parity.parse_repo_policy_text(cfg_yml)})[1].reconcile_pr("acme/widget", 9).verdict
        server.prs[("acme/widget", 9)]["base"]["repo"].pop("private", None), cli.get_pull_request("acme/widget", 9), self.assertRaises(PermissionProfileError, cli.request, "GET", "/repos/acme/widget/contents/code-mower.yml?ref=main")
        server.prs[("acme/widget", 9)]["base"]["repo"]["private"], no_tl = False, not any("/timeline" in p for p in server.paths)
        server.comments[("acme/widget", 9)].append({"id": 951, "user": {"login": "triage-bot"}, "created_at": "2026-12-14T00:05:00Z", "body": f"<!-- code_mower_decision: {json.dumps({'id': 'D-L', 'scope': 'finding', 'finding_id': FID_A, 'by': 'owner'})} -->"}), server.config_by_ref.__setitem__(("acme/widget", "main"), (200, "version: 1\ndecisions:\n  authorities:\n    - triage-bot\n"))
        res_def_pub = self._client_and_rec(server, allow_cfg=True)[1].reconcile_pr("acme/widget", 9)
        self.assertEqual((v_priv.state, v_priv.reasons, v_priv_ok.state, cmp_priv, no_tl, any("/timeline" in p for p in server.paths), res_def_pub.status, res_act.status, res_act.verdict.state, res_tip.status, res_tip.verdict.state, res_tip.verdict.context, all(policy_parity.parse_repo_policy_text(b).policy_error == "repo_policy_invalid" for b in ("version: 1\naudit:\n  p2_round_limit: 0\n", "version: 1\ngate:\n  publisher: bogus\n", "not: [valid")), policy_parity.merge_decision_authorities(("Repo-Owner",), ("app-admin",), env={"CODE_MOWER_DECISION_AUTHORITIES": "env-owner,repo-owner"}, include_env=True)), ("pending", ("repo_policy_private_config_required",), "success", None, True, True, "skipped_unchanged", "shadow_observed", "success", "published", "success", GATE_STATUS_CONTEXT, True, ("repo-owner", "app-admin", "env-owner")))
    def test_code_mower_decision_waivers_for_findings_and_protected_paths(self) -> None:
        head = SHAS[0]
        pub_c, run_full, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=head, lane="codex", verdict="BLOCKED", run_id=501, comment_id=901, created_at=1_797_206_640, findings=[{"finding_id": FID_A, "severity": "P2", "file": "src/a.py", "line": 12, "title": "Handle retry timeout"}, {"finding_id": "codex:33333333333333333333", "severity": "P3", "file": "src/a.py", "line": 20, "title": "Nit"}])
        _snap = lambda comments, files=("src/a.py",), cr=False, bc="", author="builder-bot", ovr=False, labels=("builder:antigravity", "codex-audit-blocked"), owners=("repo-owner",): PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=10, head_sha=head, state="open", draft=False, author=author, labels=labels, head_ref="antigravity/fix", base_ref="main", updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=files, check_runs=(CI_OK,), comments=comments, publication_runs={501: run_full}, actions_read_enabled=True, decision_authorities=("other-auth",) if ovr else ("triage-bot",), decision_authorities_override=ovr, owner_logins=owners, owner_changes_requested=cr, repo_policy=policy_parity.RepoPolicy(decision_authorities=("triage-bot",)) if ovr else None, latest_base_change_at=bc)  # noqa: E731
        kv_ok, kv_new, prot, p_ok, p_solo = _dec(903, "triage-bot", f'id=D-1 scope=finding finding_id="{FID_A}" by=owner ref="#99"'), _dec(912, "triage-bot", f'id=D-1 scope=finding finding_id="{FID_A}" by=owner ref="#99"', "2026-12-14T00:07:00Z"), (".github/workflows/ci.yml",), _dec(907, "repo-owner", {"id": "D-P1", "scope": "protected_path", "by": "owner", "head_sha": head}, "2026-12-14T00:02:00Z"), _dec(916, "acme", {"id": "D-PS", "scope": "protected_path", "by": "owner", "head_sha": head}, "2026-12-14T00:02:00Z")
        self.assertEqual((default_metadata_gate_evaluator(_snap((pub_c, _dec(902, "random-user", f'id=D-1 scope=finding finding_id="{FID_A}" by=owner')))).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok))).state, default_metadata_gate_evaluator(_snap((pub_c, _dec(915, "triage-bot", f'id=D-1 scope=finding finding_id="{FID_A}" by=owner head_sha={SHAS[1]}')))).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok), ovr=True)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok), bc="2026-12-14T00:06:00Z")).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_new), bc="2026-12-14T00:06:00Z")).reasons, default_metadata_gate_evaluator(_snap(({**pub_c, "created_at": "2026-12-14T00:07:00Z"}, kv_new), bc="2026-12-14T00:06:00Z")).reasons, default_metadata_gate_evaluator(_snap((pub_c, _dec(904, "triage-bot", {"id": "D-2", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head})))).state, default_metadata_gate_evaluator(_snap((pub_c, _dec(911, "triage-bot", {"id": "D-B", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head, "base_ref": "other"})))).reasons, default_metadata_gate_evaluator(_snap((pub_c, _dec(905, "repo-owner", {"id": "D-T", "scope": "topic", "resolves": "retry timeout", "by": "owner", "head_sha": head})))).reasons, default_metadata_gate_evaluator(_snap((pub_c, _dec(906, "repo-owner", {"id": "D-3", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": SHAS[1]})))).reasons), (("audit_blocked",), "success", ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), "success", ("audit_blocked",), ("audit_blocked",), ("audit_blocked",)))
        self.assertEqual((default_metadata_gate_evaluator(_snap((pub_c, kv_ok), prot)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok), (".github/workflows",))).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), prot)).state, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), prot, author="repo-owner")).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_solo), prot, author="acme", owners=("acme",))).state, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_solo), prot, author="acme", owners=("acme", "co-owner"))).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_solo), prot, author="acme", owners=("acme",), labels=("builder:human", "codex-audit-blocked"))).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), prot, bc="2026-12-14T00:03:00Z")).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, _dec(908, "triage-bot", {"id": "D-P2", "scope": "protected_path", "by": "owner", "head_sha": head})), prot)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, _dec(909, "repo-owner", {"id": "D-P3", "scope": "protected_path", "by": "owner", "head_sha": SHAS[1]})), prot)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, _dec(910, "repo-owner", {"id": "D-P4", "scope": "protected_path", "by": "orchestrator", "head_sha": head})), prot)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), prot, True)).reasons), (("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), "success", ("protected_path_owner_approval_required",), "success", ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",)))
        with mock.patch.dict(os.environ, {"CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE": "other-auth"}):
            v_env_ov_owner, v_env_ov_ok = default_metadata_gate_evaluator(_snap((pub_c, _dec(913, "repo-owner", {"id": "D-O", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head})))).reasons, default_metadata_gate_evaluator(_snap((pub_c, _dec(914, "other-auth", {"id": "D-OK", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head})))).state
        pub_bref, run_bref, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=head, lane="codex", verdict="PASS", run_id=503, comment_id=930, created_at=1_797_206_640, findings=[], base_ref="release-1")
        self.assertEqual((v_env_ov_owner, v_env_ov_ok, policy_parity.latest_base_change_timestamp([{"event": "base_ref_force_pushed", "created_at": "2026-12-14T00:06:00Z"}]), has_exact_head_owner_gate_override([{"event": "committed", "sha": head}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "repo-owner"}}, {"event": "base_ref_force_pushed", "commit_id": SHAS[7]}], labels=("gate:override",), head_sha=head, owner_logins=("repo-owner",)), has_exact_head_owner_gate_override([{"event": "committed", "sha": head}, {"event": "base_ref_force_pushed", "commit_id": SHAS[7]}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "repo-owner"}}], labels=("gate:override",), head_sha=head, owner_logins=("repo-owner",)), default_metadata_gate_evaluator(PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=10, head_sha=head, state="open", draft=False, author="builder-bot", labels=("builder:antigravity",), head_ref="antigravity/fix", base_ref="main", updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=("src/a.py",), check_runs=(CI_OK,), comments=(pub_bref,), publication_runs={503: run_bref}, actions_read_enabled=True)).reasons, default_metadata_gate_evaluator(PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=10, head_sha=head, state="open", draft=False, author="builder-bot", labels=("builder:antigravity",), head_ref="antigravity/fix", base_ref="release-1", updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=("src/a.py",), check_runs=(CI_OK,), comments=(pub_bref,), publication_runs={503: run_bref}, actions_read_enabled=True)).state, default_metadata_gate_evaluator(_snap((pub_c, _dec(913, "repo-owner", {"id": "D-O", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head})), ovr=True)).reasons, default_metadata_gate_evaluator(_snap((pub_c, kv_ok, p_ok), ({"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 2, "deletions": 0}, {"filename": "tests/test_x.py", "status": "removed", "additions": 0, "deletions": 15}))).reasons), (("audit_blocked",), "success", "2026-12-14T00:06:00Z", False, True, ("independent_review_required",), "success", ("audit_blocked",), ("test_integrity_guard_triggered",)))
    def test_p2_round_limit_auto_graduation_and_protected_path_checkin_e2e(self) -> None:
        server, comments, head = _PolicyFakeServer(profile_name="active", allow_actions_read=True), [], SHAS[5]
        server.config_by_ref[("acme/widget", "main")], ci_pr42 = (200, "version: 1\naudit:\n  p2_round_limit: 6\ngate:\n  publisher: cloud_app\n"), {**CI_OK, "pull_requests": [{"number": 42, "base": {"ref": "main"}}]}
        round_titles = ("Validate auth token expiry", "Bound retry queue depth", "Normalize cache key casing", "Guard null webhook payload", "Escape branch ref query", "Close idle socket handle")
        for idx in range(6):
            sha, rf = SHAS[idx], [{"finding_id": f"codex:{(idx + 1):020x}", "severity": "P2", "file": f"src/mod_{idx}.py", "line": 10 + idx, "title": round_titles[idx]}] + ([{"finding_id": FID_B, "severity": "P2", "file": "src/init.py", "line": 3, "title": "Init check"}] if idx == 0 else [])
            for lane, verd, fnds, off in (("codex", "BLOCKED", rf, 0), ("claude", "PASS", [], 1)):
                c, r, j = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=sha, lane=lane, verdict=verd, run_id=600 + idx * 2 + off, comment_id=1000 + idx * 2 + off, created_at=1_700_000_000 + idx * 120 + off * 10, findings=fnds)
                comments.append(c), server.workflow_runs.__setitem__(("acme/widget", r["id"]), r), server.workflow_run_jobs.__setitem__(("acme/widget", r["id"]), j)
            if idx == 2:
                server.workflow_runs[("acme/widget", 888)], server.workflow_runs[("acme/widget", 889)] = _wf_run(888, ".github/workflows/code-mower-agent-pr-labeler.yml", 42, sha, 8880), _wf_run(889, ".github/workflows/ci.yml", 42, sha, 8890)
            server.statuses[("acme/widget", sha)], _, _ = [{"context": GATE_SHADOW_STATUS_CONTEXT, "state": "failure"}], server.set_checks("acme/widget", sha, [_hk_chk("label", 888, 8880), _hk_chk("lint", 889, 8890, "skipped"), _hk_chk("label", 889, 8890, "success")] if idx == 2 else [ci_pr42]), (server.compares.__setitem__(("acme/widget", SHAS[idx - 1], sha), {"status": "ahead", "files": [{"filename": "src/init.py" if idx == 1 else f"src/mod_{idx - 1}.py", "status": "modified"}]}) if idx > 0 else None)
        c_opt, r_opt, j_opt = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=head, lane="coderabbit", verdict="PASS", run_id=790, comment_id=1890, created_at=1_700_000_890, findings=[])
        server.workflow_runs[("acme/widget", 790)], server.workflow_run_jobs[("acme/widget", 790)], comments = r_opt, j_opt, [*comments, c_opt]
        server.set_pr("acme/widget", 42, head_sha=head, labels=("builder:antigravity", "needs-codex-audit", "codex-audit-blocked"), repo_private=False)
        server.files[("acme/widget", 42)], grad_body, (_, rec_active) = [{"filename": "src/mod_5.py", "status": "modified", "additions": 4, "deletions": 2}], p2_cap.format_p2_cap_graduation_marker(head_sha=head, followup_issue="#777", counted_rounds=6, limit=6, remaining_finding_ids=(f"codex:{6:020x}",), pr_number=42), self._client_and_rec(server, allow_cfg=True, trusted_creators=("trusted-auditor[bot]",))
        grad_c, server.comments[("acme/widget", 42)] = {"id": 1900, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:05:00Z", "body": grad_body}, [*comments, {"id": 1899, "user": {"login": "github-actions[bot]"}, "created_at": "2026-12-14T00:05:00Z", "body": grad_body}]
        v_pend = rec_active.reconcile_pr("acme/widget", 42).verdict
        server.comments[("acme/widget", 42)], server.timelines[("acme/widget", 42)] = [*comments, grad_c], [{"event": "base_ref_changed", "created_at": "2026-12-14T00:04:00Z"}]
        v_ret, server.timelines[("acme/widget", 42)] = rec_active.reconcile_pr("acme/widget", 42).verdict, []
        res_ok, res_sh = rec_active.reconcile_pr("acme/widget", 42).verdict, self._client_and_rec(server, allow_cfg=True, repo_modes={"acme/widget": "shadow"}, shadow_ctx=GATE_SHADOW_STATUS_CONTEXT)[1].reconcile_pr("acme/widget", 42).verdict
        server.prs[("acme/widget", 42)]["base"]["repo"]["private"] = True
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"CODE_MOWER_GITHUB_APP_P2_DIFFS_FILE": str(df := Path(td) / "diffs.json")}):
            df.write_text(json.dumps({"acme/widget": {f"{a}...{b}": {"status": "ahead", "truncated": False, "changed": [f["filename"] for f in v["files"]]} for (_r, a, b), v in server.compares.items()}}), encoding="utf-8")
            res_priv_p2 = self._client_and_rec(server, allow_cfg=True, repo_policies={"acme/widget": policy_parity.parse_repo_policy_text("version: 1\naudit:\n  p2_round_limit: 6\ngate:\n  publisher: cloud_app\n")})[1].reconcile_pr("acme/widget", 42).verdict
        server.prs[("acme/widget", 42)]["base"]["repo"]["private"], server.check_runs[("acme/widget", SHAS[1])], server.statuses[("acme/widget", SHAS[1])] = False, [CI_OK], [{"context": "ci/ext", "state": "success"}]
        v_unbound_ci, server.check_runs[("acme/widget", SHAS[1])], server.statuses[("acme/widget", SHAS[1])] = rec_active.reconcile_pr("acme/widget", 42).verdict, [ci_pr42], []
        self.assertEqual((v_pend.reasons, v_ret.reasons, res_ok.state, res_ok.reasons, res_ok.context, res_sh.state, res_sh.context, res_priv_p2.state, res_priv_p2.reasons, v_unbound_ci.reasons), (("p2_cap_followup_logging_required",), ("audit_blocked",), "success", ("p2_round_limit_graduated",), GATE_STATUS_CONTEXT, "success", GATE_SHADOW_STATUS_CONTEXT, "success", ("p2_round_limit_graduated",), ("audit_blocked",)))
        server.statuses[("acme/widget", head)].append({"context": "code-mower/audit/codex", "state": "failure", "creator": {"login": "trusted-auditor[bot]"}})
        v_nb, _, server.prs[("acme/widget", 42)]["labels"] = rec_active.reconcile_pr("acme/widget", 42).verdict, server.statuses[("acme/widget", head)].pop(), [{"name": lbl} for lbl in ("builder:antigravity", "needs-codex-audit", "needs-devin-audit", "codex-audit-blocked")]
        v_pend_req, server.prs[("acme/widget", 42)]["labels"] = rec_active.reconcile_pr("acme/widget", 42).verdict, [{"name": lbl} for lbl in ("builder:antigravity", "needs-codex-audit", "codex-audit-blocked")]
        server.files[("acme/widget", 42)] = [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 4, "deletions": 2}]
        v_pr = rec_active.reconcile_pr("acme/widget", 42).verdict
        c_p3, r_p3, j_p3 = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=head, lane="codex", verdict="BLOCKED", run_id=798, comment_id=1998, created_at=1_700_000_998, findings=[{"finding_id": f"codex:{6:020x}", "severity": "P2", "file": "src/mod_5.py", "line": 15, "title": "P2"}, {"finding_id": "codex:aaaaaaaaaaaaaaaaaaaa", "severity": "P3", "file": "src/mod_5.py", "line": 16, "title": "P3 blocker"}], delta_envelope={"schema_version": "code_mower.deltaEnvelope.v1", "lane": "codex", "head_sha": head, "base_sha": "e" * 40, "verdict": "BLOCKED", "policy_digest": "a" * 64, "blocker_severities": ["P0", "P1", "P2", "P3"], "finding_ids": [f"codex:{6:020x}", "codex:aaaaaaaaaaaaaaaaaaaa"], "findings_complete": True, "created_at": "2026-12-14T00:00:00Z"})
        server.files[("acme/widget", 42)], server.workflow_runs[("acme/widget", 798)], server.workflow_run_jobs[("acme/widget", 798)], server.comments[("acme/widget", 42)] = [{"filename": "src/mod_5.py", "status": "modified", "additions": 4, "deletions": 2}], r_p3, j_p3, [*comments[:-3], c_p3, *comments[-2:], grad_c]
        v_p3 = rec_active.reconcile_pr("acme/widget", 42).verdict
        c_cb, r_cb, j_cb = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=head, lane="claude", verdict="BLOCKED", run_id=799, comment_id=1999, created_at=1_700_000_999, findings=[{"finding_id": "claude:33333333333333333333", "severity": "P2", "file": "src/mod_5.py", "line": 12, "title": "Peer P2"}])
        server.files[("acme/widget", 42)], server.workflow_runs[("acme/widget", 799)], server.workflow_run_jobs[("acme/widget", 799)], server.comments[("acme/widget", 42)] = [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 4, "deletions": 2}], r_cb, j_cb, [*comments[:-2], c_cb, grad_c]
        c_p2e, _, _ = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=head, lane="codex", verdict="BLOCKED", run_id=797, comment_id=1997, created_at=1_700_000_997, findings=[{"finding_id": f"codex:{6:020x}", "severity": "P2", "file": "src/mod_5.py", "line": 15, "title": "P2"}], delta_envelope={"schema_version": "code_mower.deltaEnvelope.v1", "lane": "codex", "head_sha": head, "base_sha": "e" * 40, "verdict": "BLOCKED", "policy_digest": "a" * 64, "blocker_severities": ["P0", "P1", "P2"], "finding_ids": [f"codex:{6:020x}"], "findings_complete": True, "created_at": "2026-12-14T00:00:00Z"})
        m_p2e = json.loads(c_p2e["body"].split("CODE_MOWER_AUDIT_PUBLICATION: ", 1)[1].split(" -->", 1)[0])
        self.assertEqual((v_nb.reasons, v_pend_req.reasons, v_pr.state, v_pr.reasons, v_p3.reasons, policy_parity.extract_p2_round_findings({"verdict": "BLOCKED", "lane": "codex", "head_sha_start": head, "findings": [{"finding_id": f"codex:{6:020x}", "severity": "P2", "file": "src/mod_5.py", "title": "P2"}], "findings_truncated": False, "findings_total": 1, "delta_envelope": json.loads(c_p3["body"].split("CODE_MOWER_AUDIT_PUBLICATION: ", 1)[1].split(" -->", 1)[0])["delta_envelope"]})[:3], policy_parity.extract_p2_round_findings(m_p2e)[:3], rec_active.reconcile_pr("acme/widget", 42).verdict.reasons), (("audit_blocked",), ("audit_blocked",), "pending", ("p2_round_limit_protected_path_owner_checkin",), ("audit_blocked",), (1, 0, 0), (0, 0, 1), ("audit_blocked",)))
    def test_agent_pr_labeler_check_classification_issue_1300(self) -> None:
        server, head = _PolicyFakeServer(profile_name="active", allow_actions_read=True), SHAS[0]
        server.set_pr("acme/widget", 749, head_sha=head, labels=("builder:codex",))
        server.files[("acme/widget", 749)], _, server.workflow_runs[("acme/widget", 801)], server.workflow_runs[("acme/widget", 802)], (_, rec) = [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}], server.add_attested_audit("acme/widget", head, lane="claude"), _wf_run(801, ".github/workflows/code-mower-agent-pr-labeler.yml", 749, head, 8010), _wf_run(802, ".github/workflows/ci.yml", 749, head, 8020), self._client_and_rec(server, allow_cfg=False)
        [self.assertEqual((server.set_checks("acme/widget", head, [CI_OK, _hk_chk(n, 801, 8010)]) or rec.reconcile_pr("acme/widget", 749).verdict.state), "success") for n in ("label", "agent-pr-labeler", "code-mower-agent-pr-labeler / label")]
        [self.assertEqual((server.files.__setitem__(("acme/widget", 749), [{"filename": fpath, "status": "modified", "additions": 2, "deletions": 0}]) or server.set_checks("acme/widget", head, checks) or rec.reconcile_pr("acme/widget", 749).verdict.reasons), want) for fpath, checks, want in (("src/app.py", [_hk_chk("label", 801, 8010, "success")], ("ci_missing",)), ("src/app.py", [_hk_chk("label", 802, 8020, "success")], ("gate_passed",)), (".github/workflows/code-mower-agent-pr-labeler.yml", [CI_OK, _hk_chk("label", 801, 8010)], ("ci_failed",)), ("src/app.py", [CI_OK, _hk_chk("label", 802, 8020)], ("ci_failed",)))]
        self.assertEqual((default_metadata_gate_evaluator(PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=749, head_sha=head, state="open", draft=False, author="dev", labels=("builder:codex",), head_ref="feat/x", base_ref="main", updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=("src/app.py",), check_runs=(_hk_chk("label", 801, 8010, "success"),), commit_statuses=({"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "trusted-auditor[bot]"}},), actions_read_enabled=False), trusted_audit_creators=("trusted-auditor[bot]",)).reasons, len(calls := []) or (policy_parity.collect_p2_history_evidence(type("C", (), {"actions_read_enabled": True, "get_publication_workflow_run": lambda _s, _r, rid: calls.append(rid) or (_ for _ in ()).throw(GitHubAPIError("err", status=500, path="/x"))})(), "acme/widget", repo_id=101, pr_number=42, head_sha=SHAS[5], default_branch="main", base_branch="main", repo_private=False, labels=("builder:antigravity", "needs-codex-audit", "codex-audit-blocked"), comments=[_make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=SHAS[i if i < 6 else 5], lane="codex", verdict="BLOCKED", run_id=3000 + i, comment_id=4000 + i, created_at=1_700_000_000 + i * 10, findings=[{"finding_id": FID_A, "severity": "P2", "file": "src/a.py", "line": 1, "title": "t"}])[0] for i in range(40)], publication_runs={3005: _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=42, head_sha=SHAS[5], lane="codex", verdict="BLOCKED", run_id=3005, comment_id=4005, created_at=1_700_000_050, findings=[{"finding_id": FID_A, "severity": "P2", "file": "src/a.py", "line": 1, "title": "t"}])[1]}, repo_policy=policy_parity.RepoPolicy(p2_round_limit=6), parse_binding=lambda c, **_k: (m := json.loads(c["body"].split("CODE_MOWER_AUDIT_PUBLICATION: ", 1)[1].split(" -->", 1)[0]), m["source_run_id"] - 1000, c["id"], None), is_internal_check=lambda *_a, **_k: False, housekeeping_re=policy_parity._FULL_SHA_RE, passing_conclusions=frozenset({"success"}), norm_builder=lambda s: s, norm_product=lambda s: s, recognized_builders=frozenset({"antigravity"})) and False) or (len(calls), set(range(3000, 3005)).issubset(calls[:6]))), (("ci_missing",), (24, True)))

    def test_thin_caller_housekeeping_empty_prt_and_solo_owner_override(self) -> None:
        server, head = _PolicyFakeServer(profile_name="active", allow_actions_read=True), SHAS[0]
        server.set_pr("acme/widget", 888, head_sha=head, labels=("builder:antigravity",))
        server.prs[("acme/widget", 888)]["user"] = {"login": "solo-owner"}
        server.prs[("acme/widget", 888)]["created_at"] = "2026-12-14T00:00:00Z"
        server.prs[("acme/widget", 888)]["head"]["repo"] = {"id": 101, "full_name": "acme/widget"}
        server.files[("acme/widget", 888)] = [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}]
        server.add_attested_audit("acme/widget", head, lane="claude")
        prov = InstallationTokenProvider(_make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=True, app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep)
        rec = Reconciler(cli, clock=server.clock, owner_logins=("solo-owner",))
        def _prt(rid: int, path: str, sid: int, *, event: str = "pull_request_target", prs: Any = (), sha: str = head, branch: str = "feat/pr-888", head_repo_id: int = 101, created_at: str = "2026-12-14T00:05:00Z") -> dict[str, Any]:
            return {"id": rid, "path": path, "event": event, "head_branch": branch, "head_sha": sha, "check_suite_id": sid, "created_at": created_at, "repository": {"id": 101, "full_name": "acme/widget"}, "head_repository": {"id": head_repo_id, "full_name": "acme/widget"}, "pull_requests": list(prs) if isinstance(prs, tuple) else prs}
        server.workflow_runs.update({
            ("acme/widget", 901): _prt(901, ".github/workflows/code-mower.yml", 9010),
            ("acme/widget", 902): _prt(902, ".github/workflows/code-mower-gate.yml", 9020),
            ("acme/widget", 903): _prt(903, ".github/workflows/code-mower-pr-ops.yml", 9030),
            ("acme/widget", 904): _prt(904, ".github/workflows/code-mower-agent-pr-labeler.yml", 9040),
            ("acme/widget", 905): _prt(905, ".github/workflows/code-mower-agent-pr-labeler.yml", 9050, event="pull_request"),
            ("acme/widget", 906): _prt(906, ".github/workflows/code-mower.yml", 9060, prs=None),
            ("acme/widget", 907): _prt(907, ".github/workflows/code-mower.yml", 9070, sha=SHAS[1]),
            ("acme/widget", 908): _prt(908, ".github/workflows/code-mower.yml", 9080, branch="feat/other"),
            ("acme/widget", 909): _prt(909, ".github/workflows/code-mower.yml", 9090, head_repo_id=999),
            ("acme/widget", 910): _prt(910, ".github/workflows/code-mower.yml", 9100, created_at="2026-12-13T23:59:00Z"),
        })
        for chk in (_hk_chk("gate / publish Code Mower gate status", 901, 9010, "cancelled"), _hk_chk("code-mower-gate / publish Code Mower gate status", 902, 9020, "cancelled"), _hk_chk("pr-ops / reconcile Code Mower PR ops", 903, 9030, "failure"), _hk_chk("label", 904, 9040, "failure")):
            server.set_checks("acme/widget", head, [CI_OK, chk])
            self.assertEqual(rec.reconcile_pr("acme/widget", 888).verdict.state, "success")
        server.set_checks("acme/widget", head, [_hk_chk("gate / publish Code Mower gate status", 901, 9010, "success"), _hk_chk("resolve", 901, 9010, "success")])
        self.assertEqual(rec.reconcile_pr("acme/widget", 888).verdict.reasons, ("ci_missing",))
        for bad_chk in (_hk_chk("label", 901, 9010), _hk_chk("label", 903, 9030), _hk_chk("gate / publish Code Mower gate status", 904, 9040), _hk_chk("pr-ops / reconcile Code Mower PR ops", 904, 9040), _hk_chk("label", 905, 9050), _hk_chk("gate / publish Code Mower gate status", 906, 9060), _hk_chk("gate / publish Code Mower gate status", 907, 9070), _hk_chk("gate / publish Code Mower gate status", 908, 9080), _hk_chk("gate / publish Code Mower gate status", 909, 9090), _hk_chk("gate / publish Code Mower gate status", 910, 9100), _hk_chk("gate / publish Code Mower gate status", 901, 9999)):
            server.set_checks("acme/widget", head, [CI_OK, bad_chk])
            self.assertEqual(rec.reconcile_pr("acme/widget", 888).verdict.reasons, ("ci_failed",))
        # Retargeted PR (pre-base-change run), missing head.repo, and shared-HEAD sibling PR all fail closed.
        server.set_checks("acme/widget", head, [CI_OK, _hk_chk("gate / publish Code Mower gate status", 901, 9010, "cancelled")])
        server.timelines[("acme/widget", 888)] = [{"event": "base_ref_changed", "created_at": "2026-12-14T00:06:00Z"}]
        self.assertEqual(rec.reconcile_pr("acme/widget", 888).verdict.reasons, ("ci_failed",))
        server.timelines[("acme/widget", 888)] = [{"event": "base_ref_changed", "created_at": "2026-12-14T00:04:00Z"}]
        self.assertEqual(rec.reconcile_pr("acme/widget", 888).verdict.state, "success")
        server.timelines[("acme/widget", 888)] = []
        server.prs[("acme/widget", 888)]["head"].pop("repo")
        self.assertEqual(rec.reconcile_pr("acme/widget", 888).verdict.reasons, ("ci_failed",))
        server.prs[("acme/widget", 888)]["head"]["repo"] = {"id": 101, "full_name": "acme/widget"}
        server.set_pr("acme/widget", 889, head_sha=head, state="closed", base_ref="release/1.0", labels=("builder:antigravity",))
        self.assertEqual(rec.reconcile_pr("acme/widget", 888).verdict.reasons, ("ci_failed",))
        server.prs.pop(("acme/widget", 889))
        from code_mower.github_app import reconciler as cm_rec
        ok_cp = [server.prs[("acme/widget", 888)]]
        bad_cp = [server.prs[("acme/widget", 888)], {"number": 889, "base": {"ref": "release/1.0", "repo": {"id": 101}}, "head": {"sha": head}}]
        self.assertEqual(policy_parity.classify_housekeeping_workflow(server.workflow_runs[("acme/widget", 901)], slug="acme/widget", repo_id=101, pr_number=888, target_sha=head, default_branch="main", base_branch="main", run_suite_id=9010, touched_paths=frozenset(), hk_wf_re=cm_rec._INTERNAL_HOUSEKEEPING_WORKFLOW_RE, pr_hk_wf_re=cm_rec._PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE, head_ref="feat/pr-888", commit_pulls=ok_cp, latest_base_change_at="", pr_created_at="2026-12-14T00:00:00Z")[0], ".github/workflows/code-mower.yml")
        self.assertIsNone(policy_parity.classify_housekeeping_workflow(server.workflow_runs[("acme/widget", 910)], slug="acme/widget", repo_id=101, pr_number=888, target_sha=head, default_branch="main", base_branch="main", run_suite_id=9100, touched_paths=frozenset(), hk_wf_re=cm_rec._INTERNAL_HOUSEKEEPING_WORKFLOW_RE, pr_hk_wf_re=cm_rec._PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE, head_ref="feat/pr-888", commit_pulls=ok_cp, latest_base_change_at="", pr_created_at="2026-12-14T00:00:00Z")[0])
        self.assertIsNone(policy_parity.classify_housekeeping_workflow(server.workflow_runs[("acme/widget", 901)], slug="acme/widget", repo_id=101, pr_number=888, target_sha=head, default_branch="main", base_branch="main", run_suite_id=9010, touched_paths=frozenset(), hk_wf_re=cm_rec._INTERNAL_HOUSEKEEPING_WORKFLOW_RE, pr_hk_wf_re=cm_rec._PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE, head_ref="feat/pr-888", commit_pulls=ok_cp, latest_base_change_at="2026-12-14T00:06:00Z", pr_created_at="2026-12-14T00:00:00Z")[0])
        self.assertIsNone(policy_parity.classify_housekeeping_workflow(server.workflow_runs[("acme/widget", 901)], slug="acme/widget", repo_id=101, pr_number=888, target_sha=head, default_branch="main", base_branch="main", run_suite_id=9010, touched_paths=frozenset(), hk_wf_re=cm_rec._INTERNAL_HOUSEKEEPING_WORKFLOW_RE, pr_hk_wf_re=cm_rec._PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE, head_ref="feat/pr-888", commit_pulls=bad_cp, latest_base_change_at="", pr_created_at="2026-12-14T00:00:00Z")[0])
        self.assertIsNone(policy_parity.classify_housekeeping_workflow(server.workflow_runs[("acme/widget", 905)], slug="acme/widget", repo_id=101, pr_number=888, target_sha=head, default_branch="main", base_branch="main", run_suite_id=9050, touched_paths=frozenset(), hk_wf_re=cm_rec._INTERNAL_HOUSEKEEPING_WORKFLOW_RE, pr_hk_wf_re=cm_rec._PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE, head_ref="feat/pr-888", commit_pulls=ok_cp, latest_base_change_at="", pr_created_at="2026-12-14T00:00:00Z")[0])
        tl_solo = [{"event": "committed", "sha": head}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "solo-owner"}}]
        self.assertTrue(has_exact_head_owner_gate_override(tl_solo, labels=("builder:claude", "gate:override"), head_sha=head, owner_logins=("solo-owner",), pr_author="solo-owner", repo="solo-owner/widget"))
        self.assertFalse(has_exact_head_owner_gate_override(tl_solo, labels=("builder:claude", "gate:override"), head_sha=head, owner_logins=("solo-owner",), pr_author="solo-owner", repo="acme/widget"))
        self.assertFalse(has_exact_head_owner_gate_override(tl_solo, labels=("builder:claude", "gate:override"), head_sha=head, owner_logins=("solo-owner", "co-owner"), pr_author="solo-owner", repo="solo-owner/widget"))
        self.assertFalse(has_exact_head_owner_gate_override(tl_solo, labels=("builder:human", "gate:override"), head_sha=head, owner_logins=("solo-owner",), pr_author="solo-owner", repo="solo-owner/widget"))
        self.assertFalse(has_exact_head_owner_gate_override(tl_solo, labels=("gate:override",), head_sha=head, owner_logins=("solo-owner",), pr_author="solo-owner", repo="solo-owner/widget"))
        self.assertFalse(has_exact_head_owner_gate_override([{"event": "committed", "sha": head}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "intruder"}}], labels=("builder:claude", "gate:override"), head_sha=head, owner_logins=("solo-owner",), pr_author="solo-owner", repo="solo-owner/widget"))
        server_solo = _PolicyFakeServer(profile_name="active", allow_actions_read=True)
        server_solo.set_pr("solo-owner/widget", 888, head_sha=head, labels=("builder:antigravity", "gate:override"))
        server_solo.prs[("solo-owner/widget", 888)]["user"] = {"login": "solo-owner"}
        server_solo.files[("solo-owner/widget", 888)] = [{"filename": ".github/workflows/code-mower-gate.yml", "status": "modified", "additions": 2, "deletions": 1}]
        server_solo.set_checks("solo-owner/widget", head, [CI_OK])
        server_solo.add_attested_audit("solo-owner/widget", head, lane="claude")
        server_solo.timelines[("solo-owner/widget", 888)] = tl_solo
        rec_solo = Reconciler(GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="active", repos=("solo-owner/widget",), allow_actions_read=True, app_slug="code-mower-app"), transport=server_solo.auth_transport, signer=_dummy_signer, clock=server_solo.clock), transport=server_solo.api_transport, clock=server_solo.clock, sleep=server_solo.clock.sleep), clock=server_solo.clock, owner_logins=("solo-owner",))
        self.assertEqual(rec_solo.reconcile_pr("solo-owner/widget", 888).verdict.state, "success")

    def test_async_webhook_queue_coalescing_backpressure_broken_pipe_and_logging(self) -> None:
        gate_ev, entered, seen, forgotten = threading.Event(), threading.Event(), [], []
        def _slow_handler(task: ReconciliationTask) -> list[str]:
            seen.append((task.pr_number, task.delivery_id))
            if task.source == "webhook":
                entered.set()
                gate_ev.wait(timeout=3.0)
                if task.delivery_id == "d3":
                    raise RuntimeError("transient_boom")
            return ["ok"]
        q = QueuedTaskDispatcher(_slow_handler, max_queue_size=1, max_workers=1, inline_sources=("poll",), forget_delivery=forgotten.append)
        try:
            self.assertEqual(q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=1, head_sha=SHAS[0], source="poll")).mode, "inline")
            self.assertEqual(q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=1, head_sha=SHAS[0], source="webhook", delivery_id="d1")).mode, "queued")
            self.assertTrue(entered.wait(timeout=2.0))
            self.assertTrue(q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=1, head_sha=SHAS[0], source="webhook", delivery_id="d2")).accepted)
            self.assertTrue(q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=1, head_sha=SHAS[0], source="webhook", delivery_id="d3")).accepted)
            self.assertFalse(q.dispatch(ReconciliationTask.create(repo="acme/widget", pr_number=2, head_sha=SHAS[1], source="webhook", delivery_id="d4")).accepted)
            gate_ev.set()
            q.close(timeout=3.0, drain=True)
            self.assertEqual((seen, sorted(forgotten)), ([(1, None), (1, "d1"), (1, "d3")], ["d2", "d3"]))
        finally:
            q.close(timeout=2.0)
        server, out_buf, err_buf = _PolicyFakeServer(profile_name="shadow", allow_actions_read=True), io.StringIO(), io.StringIO()
        server.set_pr("acme/widget", 15, head_sha=SHAS[0], labels=("builder:antigravity",))
        server.files[("acme/widget", 15)] = [{"filename": ".github/workflows/secret-internal.yml", "status": "modified", "additions": 1, "deletions": 0}]
        server.set_checks("acme/widget", SHAS[0], [CI_OK])
        server.add_attested_audit("acme/widget", SHAS[0], lane="claude")
        prov = InstallationTokenProvider(_make_config(profile_name="shadow", repos=("acme/widget",), allow_actions_read=True), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep)
        rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, owner_logins=("solo-owner",))
        second_done = threading.Event()
        def _on_res(t: ReconciliationTask, r: Any) -> None:
            github_app_cli._log_webhook_task_results(t, r, out_stream=out_buf)
            if t.delivery_id == "async-d2":
                second_done.set()
        qd = QueuedTaskDispatcher(rec.execute_task, max_queue_size=4, max_workers=1, inline_sources=("poll",), on_result=_on_res, on_error=lambda t, e: github_app_cli._log_webhook_task_error(t, e, err_stream=err_buf), forget_delivery=rec.deduplicator.forget, is_result_incomplete=github_app_cli._is_queued_result_incomplete)
        rec._dispatcher = qd
        http_srv = github_app_cli.create_webhook_http_server(rec, host="127.0.0.1", port=0)
        srv_t = threading.Thread(target=http_srv.serve_forever, daemon=True)
        srv_t.start()
        try:
            body = json.dumps({"action": "synchronize", "repository": {"id": 101, "full_name": "acme/widget"}, "pull_request": {"number": 15, "head": {"sha": SHAS[0]}}}).encode()
            hdrs = {"Content-Type": "application/json", "X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "async-d1", "X-Hub-Signature-256": compute_webhook_signature(body, WEBHOOK_HMAC_FIXTURE)}
            conn = http.client.HTTPConnection("127.0.0.1", http_srv.server_address[1], timeout=5)
            conn.request("POST", "/webhook", body=body, headers=hdrs)
            resp = conn.getresponse()
            resp_body = json.loads(resp.read().decode())
            conn.close()
            self.assertEqual((resp.status, resp_body["status"], resp_body["dispatch_receipt"]["mode"]), (202, "dispatched", "queued"))
            self.assertTrue(qd.wait_idle(timeout=3.0))
            with socket.create_connection(("127.0.0.1", http_srv.server_address[1]), timeout=2) as sock:
                sock.sendall(f"POST /webhook HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {len(body)}\r\nX-GitHub-Event: pull_request\r\nX-GitHub-Delivery: async-d2\r\nX-Hub-Signature-256: {compute_webhook_signature(body, WEBHOOK_HMAC_FIXTURE)}\r\n\r\n".encode() + body)
            self.assertTrue(second_done.wait(timeout=3.0) and qd.wait_idle(timeout=3.0))
            github_app_cli.run_background_poll_cycle(rec, github_app_cli.BackgroundPollStatus(), out_stream=out_buf, err_stream=err_buf)
            events = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
            self.assertTrue(any(e["event"] == "github_app_verdict" and e["source"] == "webhook" and e["status"] == "shadow_observed" and e["reasons"] == ["protected_path_owner_approval_required"] for e in events) and any(e["event"] == "github_app_poll_sweep" and e["outcome"] == "ok" and e["evaluated_prs"] == 1 for e in events))
            self.assertNotIn("secret-internal.yml", out_buf.getvalue())
            self.assertEqual(err_buf.getvalue(), "")
            rec.invalidate_poll_freshness("acme/widget", 15)
            self.assertEqual(rec._pr_poll_freshness["acme/widget#15"][2], "error")
            qd.close(timeout=2.0)
            conn_closed = http.client.HTTPConnection("127.0.0.1", http_srv.server_address[1], timeout=5)
            conn_closed.request("POST", "/webhook", body=body, headers={**hdrs, "X-GitHub-Delivery": "async-d3"})
            resp_closed = conn_closed.getresponse()
            resp_closed.read()
            conn_closed.close()
            self.assertEqual(resp_closed.status, 503)
            self.assertNotIn("async-d3", rec.deduplicator._seen)
        finally:
            http_srv.shutdown(), http_srv.server_close(), qd.close(timeout=2.0), srv_t.join(timeout=3.0)

    def test_local_audit_request_housekeeping_parity(self) -> None:
        server, head = _PolicyFakeServer(profile_name="active", allow_actions_read=True), SHAS[0]
        server.set_pr("acme/widget", 910, head_sha=head, labels=("builder:codex",))
        server.prs[("acme/widget", 910)]["created_at"] = "2026-12-14T00:00:00Z"
        server.prs[("acme/widget", 910)]["head"]["repo"] = {"id": 101, "full_name": "acme/widget"}
        server.files[("acme/widget", 910)] = [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}]
        server.add_attested_audit("acme/widget", head, lane="claude")
        _, rec = self._client_and_rec(server, allow_cfg=False)
        pr_entry = [{"number": 910, "base": {"ref": "main", "repo": {"id": 101}}, "head": {"ref": "feat/pr-910", "sha": head}}]
        def _run(rid: int, path: str, sid: int, *, event: str = "pull_request_target", prs: list[dict[str, Any]] = ()) -> dict[str, Any]:
            return {"id": rid, "path": path, "event": event, "head_branch": "feat/pr-910", "head_sha": head, "check_suite_id": sid, "created_at": "2026-12-14T00:05:00Z", "repository": {"id": 101, "full_name": "acme/widget"}, "head_repository": {"id": 101, "full_name": "acme/widget"}, "pull_requests": list(prs)}
        server.workflow_runs.update({
            ("acme/widget", 911): _run(911, ".github/workflows/local-audit-request.yml", 9110, prs=[]),
            ("acme/widget", 912): _run(912, ".github/workflows/local-audit-request.yaml", 9120, prs=pr_entry),
            ("acme/widget", 913): _run(913, ".github/workflows/local-audit-request.yml", 9130, event="pull_request", prs=pr_entry),
            ("acme/widget", 914): _run(914, ".github/workflows/ci.yml", 9140, event="pull_request", prs=pr_entry),
            ("acme/widget", 915): _run(915, ".github/workflows/code-mower-agent-pr-labeler.yml", 9150, prs=pr_entry),
        })
        # Failing, cancelled, or in-progress request checks from local-audit-request.y{,a}ml are ignored as housekeeping.
        for chk in (
            _hk_chk("request", 911, 9110, "failure"),
            _hk_chk("local-audit-request / request", 911, 9110, "cancelled"),
            _hk_chk("Code Mower Local Audit Request / request", 912, 9120, "failure"),
            {"name": "request", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}, "check_suite": {"id": 9110}, "details_url": "https://github.com/acme/widget/actions/runs/911/job/1"},
        ):
            server.set_checks("acme/widget", head, [CI_OK, chk])
            self.assertEqual(rec.reconcile_pr("acme/widget", 910).verdict.state, "success")
        # Passing request from local-audit-request.yml never counts as affirmative CI; passing request from ci.yml does.
        for checks, expected_reasons in (
            ([_hk_chk("request", 911, 9110, "success")], ("ci_missing",)),
            ([_hk_chk("request", 912, 9120, "success")], ("ci_missing",)),
            ([_hk_chk("request", 913, 9130, "success")], ("ci_missing",)),
            ([_hk_chk("request", 914, 9140, "success")], ("gate_passed",)),
            # Cross-workflow / wrong-event / non-housekeeping failures must fail closed as CI failures.
            ([CI_OK, _hk_chk("request", 914, 9140, "failure")], ("ci_failed",)),
            ([CI_OK, _hk_chk("request", 915, 9150, "failure")], ("ci_failed",)),
            ([CI_OK, _hk_chk("label", 911, 9110, "failure")], ("ci_failed",)),
            ([CI_OK, _hk_chk("request", 913, 9130, "failure")], ("ci_failed",)),
        ):
            server.set_checks("acme/widget", head, checks)
            self.assertEqual(rec.reconcile_pr("acme/widget", 910).verdict.reasons, expected_reasons)
        # Without actions:read, a passing "request" check fails closed and cannot satisfy affirmative CI.
        snap_no_act = PullRequestSnapshot(
            repo="acme/widget", repo_id=101, pr_number=910, head_sha=head, state="open", draft=False,
            author="dev", labels=("builder:codex",), head_ref="feat/pr-910", base_ref="main",
            updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=("src/app.py",),
            check_runs=(_hk_chk("request", 911, 9110, "success"),),
            commit_statuses=({"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "trusted-auditor[bot]"}},),
            actions_read_enabled=False,
        )
        self.assertEqual(default_metadata_gate_evaluator(snap_no_act, trusted_audit_creators=("trusted-auditor[bot]",)).reasons, ("ci_missing",))

    def test_structured_repo_policy_projection_validation_and_roundtrip(self) -> None:
        full_proj = {
            "p2_round_limit": 4,
            "p2_limit_require_owner": True,
            "protected_paths": [".github/workflows/", "security/", "security/"],
            "decision_authorities": ["Triage-Bot", "Repo-Owner", "code-mower-app[bot]", "triage-bot"],
            "owner_logins": ["Repo-Owner", "repo-owner"],
            "gate_publisher": "cloud_app",
        }
        yaml_cfg = "version: 1\nowner_surface:\n  owner_login: repo-owner\naudit:\n  p2_round_limit: 4\n  p2_limit_require_owner: true\n  protected_paths:\n    - .github/workflows/\n    - security/\ndecisions:\n  authorities:\n    - triage-bot\ngate:\n  publisher: cloud_app\n"
        p_full, p_min, p_yaml = policy_parity.parse_repo_policy_projection(full_proj), policy_parity.parse_repo_policy_projection({}), policy_parity.parse_repo_policy_text(yaml_cfg)
        self.assertEqual(
            (p_full.p2_round_limit, p_full.p2_limit_require_owner, p_full.protected_paths, p_full.decision_authorities, p_full.owner_logins, p_full.gate_publisher, p_full.gate_publisher_explicit, p_full.policy_error),
            (4, True, (".github/workflows/", "security/"), ("triage-bot", "repo-owner", "code-mower-app[bot]"), ("repo-owner",), "cloud_app", True, None),
        )
        self.assertEqual(
            (p_min.p2_round_limit, p_min.p2_limit_require_owner, p_min.protected_paths, p_min.decision_authorities, p_min.owner_logins, p_min.gate_publisher, p_min.gate_publisher_explicit, p_min.policy_error),
            (None, False, cm_config.DEFAULT_PROTECTED_PATHS, (), (), cm_config.DEFAULT_GATE_PUBLISHER, False, None),
        )
        self.assertEqual(p_yaml.p2_round_limit, 4)
        # Invalid structured projections must fail closed.
        invalid_cases: tuple[Any, ...] = (
            {"p2_round_limit": 6, "unknown_key": True},
            {"p2_round_limit": True},
            {"p2_round_limit": False},
            {"p2_round_limit": 0},
            {"p2_round_limit": -2},
            {"p2_round_limit": "6"},
            {"p2_round_limit": 6.0},
            {"p2_limit_require_owner": 1},
            {"p2_limit_require_owner": "true"},
            {"protected_paths": "security/"},
            {"protected_paths": [""]},
            {"protected_paths": ["../escape"]},
            {"protected_paths": ["/abs"]},
            {"protected_paths": [123]},
            {"decision_authorities": "owner"},
            {"decision_authorities": [""]},
            {"decision_authorities": ["   "]},
            {"decision_authorities": ["bad login"]},
            {"decision_authorities": ["@owner"]},
            {"decision_authorities": ["-bad"]},
            {"decision_authorities": ["bad-"]},
            {"decision_authorities": ["bad--login"]},
            {"decision_authorities": ["owner_underscore"]},
            {"decision_authorities": [" owner "]},
            {"decision_authorities": ["owner\n"]},
            {"decision_authorities": ["a" * 40]},
            {"decision_authorities": ["TODO_OWNER_LOGIN"]},
            {"owner_logins": ["owner", 42]},
            {"owner_logins": ["@invalid"]},
            {"gate_publisher": "dual"},
            {"gate_publisher": "bogus"},
            {"gate_publisher": None},
            {"gate_publisher": "CLOUD_APP"},
        )
        for bad in invalid_cases:
            self.assertEqual(policy_parity.parse_repo_policy_projection(bad).policy_error, "repo_policy_invalid", msg=f"case={bad!r}")
        self.assertEqual(policy_parity.parse_repo_policy_projection(["not-a-dict"]).policy_error, "repo_policy_invalid")  # type: ignore[arg-type]
        for non_entry in (123, None, ["bad"]):
            self.assertEqual(
                policy_parity.parse_repo_policy_projection(non_entry).policy_error,  # type: ignore[arg-type]
                "repo_policy_invalid",
            )
        # Round-trip export_repo_policy_projection -> parse_repo_policy_projection matches parse_repo_policy_text.
        for sample_cfg, expect_explicit_pub in (
            (yaml_cfg, True),
            ("version: 1\n", False),
            ("version: 1\nowner_surface:\n  owner_login: TODO_OWNER_LOGIN\n", False),
            ("version: 1\naudit:\n  p2_round_limit: null\ngate:\n  publisher: actions\n", True),
        ):
            exported = policy_parity.export_repo_policy_projection(sample_cfg)
            self.assertEqual("gate_publisher" in exported, expect_explicit_pub)
            self.assertEqual(policy_parity.parse_repo_policy_projection(exported), policy_parity.parse_repo_policy_text(sample_cfg))
        for bad_yaml in (
            "",
            "not: [valid",
            "version: 2\n",
            "version: 1\nowner_surface:\n  owner_login: '@bad'\n",
            "version: 1\nowner_surface:\n  owner_login: 'alice,bob'\n",
            "version: 1\nowner_surface:\n  owner_login:\n    - alice\n",
            "version: 1\nowner_surface: invalid\n",
            "version: 1\ndecisions:\n  authorities:\n    - 'bad--login'\n",
            "version: 1\ndecisions:\n  authorities: 123\n",
            "version: 1\ndecisions:\n  authorities:\n    - TODO_OWNER_LOGIN\n",
        ):
            self.assertRaises(ValueError, policy_parity.export_repo_policy_projection, bad_yaml)

    def test_private_repo_zero_content_read_structured_projection_e2e(self) -> None:
        server, comments, head = _PolicyFakeServer(profile_name="active", allow_actions_read=True), [], SHAS[2]
        ci_pr55 = {**CI_OK, "pull_requests": [{"number": 55, "base": {"ref": "main"}}]}
        round_titles = ("Validate token expiry", "Bound retry queue", "Close idle socket")
        diff_map: dict[str, dict[str, Any]] = {}
        for idx in range(3):
            sha = SHAS[idx]
            rf = [{"finding_id": f"codex:{(idx + 1):020x}", "severity": "P2", "file": f"src/mod_{idx}.py", "line": 10 + idx, "title": round_titles[idx]}]
            for lane, verd, fnds, off in (("codex", "BLOCKED", rf, 0), ("claude", "PASS", [], 1)):
                c, r, j = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=55, head_sha=sha, lane=lane, verdict=verd, run_id=1600 + idx * 2 + off, comment_id=2000 + idx * 2 + off, created_at=1_700_000_000 + idx * 120 + off * 10, findings=fnds)
                r["repository"]["private"] = True
                comments.append(c), server.workflow_runs.__setitem__(("acme/widget", r["id"]), r), server.workflow_run_jobs.__setitem__(("acme/widget", r["id"]), j)
            server.set_checks("acme/widget", sha, [ci_pr55])
            if idx > 0:
                diff_map[f"{SHAS[idx - 1]}...{sha}"] = {"status": "ahead", "truncated": False, "changed": [f"src/mod_{idx - 1}.py"]}
        server.set_pr("acme/widget", 55, head_sha=head, labels=("builder:antigravity", "needs-codex-audit", "codex-audit-blocked"), repo_private=True)
        grad_body = p2_cap.format_p2_cap_graduation_marker(head_sha=head, followup_issue="#888", counted_rounds=3, limit=3, remaining_finding_ids=(f"codex:{3:020x}",), pr_number=55)
        server.comments[("acme/widget", 55)] = [*comments, {"id": 2900, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:05:00Z", "body": grad_body}]
        proj = {
            "p2_round_limit": 3,
            "p2_limit_require_owner": False,
            "protected_paths": [".github/workflows/", "billing/"],
            "decision_authorities": ["repo-owner"],
            "owner_logins": ["repo-owner"],
            "gate_publisher": "cloud_app",
        }
        with mock.patch.dict(os.environ, {"CODE_MOWER_GITHUB_APP_P2_DIFFS_JSON": json.dumps({"acme/widget": diff_map})}):
            _, rec = self._client_and_rec(server, allow_cfg=False, repo_policies={"acme/widget": policy_parity.parse_repo_policy_projection(proj)})
            server.files[("acme/widget", 55)] = [{"filename": "src/mod_2.py", "status": "modified", "additions": 4, "deletions": 2}]
            v_grad = rec.reconcile_pr("acme/widget", 55).verdict
            server.files[("acme/widget", 55)] = [{"filename": "billing/charge.py", "status": "modified", "additions": 4, "deletions": 2}]
            v_prot_p2 = rec.reconcile_pr("acme/widget", 55).verdict
        self.assertEqual((v_grad.state, v_grad.reasons, v_grad.context), ("success", ("p2_round_limit_graduated",), GATE_STATUS_CONTEXT))
        self.assertEqual((v_prot_p2.state, v_prot_p2.reasons), ("pending", ("p2_round_limit_protected_path_owner_checkin",)))
        # Custom protected_paths and gate_publisher also apply on normal PRs; unknown keys fail closed.
        server.set_pr("acme/widget", 56, head_sha=SHAS[5], labels=("builder:codex",), repo_private=True)
        server.files[("acme/widget", 56)] = [{"filename": "billing/charge.py", "status": "modified", "additions": 2, "deletions": 0}]
        server.set_checks("acme/widget", SHAS[5], [CI_OK])
        server.add_attested_audit("acme/widget", SHAS[5], lane="claude")
        v_prot_std = self._client_and_rec(server, allow_cfg=False, repo_policies={"acme/widget": policy_parity.parse_repo_policy_projection(proj)})[1].reconcile_pr("acme/widget", 56).verdict
        res_act = self._client_and_rec(server, allow_cfg=False, repo_policies={"acme/widget": policy_parity.parse_repo_policy_projection({**proj, "gate_publisher": "actions"})})[1].reconcile_pr("acme/widget", 56)
        v_bad = self._client_and_rec(server, allow_cfg=False, repo_policies={"acme/widget": policy_parity.parse_repo_policy_projection({**proj, "typo_key": 1})})[1].reconcile_pr("acme/widget", 56).verdict
        self.assertEqual((v_prot_std.state, v_prot_std.reasons), ("pending", ("protected_path_owner_approval_required",)))
        self.assertEqual(res_act.status, "shadow_observed")
        self.assertEqual((v_bad.state, v_bad.reasons), ("pending", ("repo_policy_invalid",)))
        self.assertFalse(any("/contents/" in p for p in server.paths))

    def test_auto_merge_projection_defaults_round_trip_and_invalid_fail_closed(self) -> None:
        default_am = policy_parity.AutoMergePolicy()
        self.assertEqual((default_am.enabled, default_am.method, default_am.require_label, default_am.delete_branch), (False, "squash", None, True))
        legacy = policy_parity.parse_repo_policy_projection({"p2_round_limit": 6})
        v1 = policy_parity.parse_repo_policy_text("version: 1\nowner_surface:\n  auto_merge_label: code-mower:auto-merge\n")
        self.assertEqual((legacy.policy_error, legacy.auto_merge, v1.policy_error, v1.auto_merge), (None, default_am, None, default_am))
        self.assertEqual(policy_parity.parse_repo_policy_text("version: 1\nauto_merge: null\n").policy_error, "repo_policy_invalid")
        v1_flow = 'version: 1\nauto_merge: {enabled: true, method: squash, require_label: "code-mower:auto-merge", delete_branch: false}\n'
        v1_flow_pol = policy_parity.parse_repo_policy_text(v1_flow)
        self.assertEqual(v1_flow_pol.auto_merge, policy_parity.AutoMergePolicy(enabled=True, method="squash", require_label="code-mower:auto-merge", delete_branch=False))
        self.assertEqual(policy_parity.parse_repo_policy_projection(policy_parity.export_repo_policy_projection(v1_flow)), v1_flow_pol)
        self.assertNotIn("auto_merge", policy_parity.export_repo_policy_projection("version: 1\n"))

        v2_yml = "version: 2\npreset: team\nauto_merge:\n  enabled: true\n  method: squash\n  require_label: code-mower:auto-merge\n  delete_branch: true\n"
        exported = policy_parity.export_repo_policy_projection(v2_yml)
        self.assertEqual(exported["auto_merge"], {"enabled": True, "method": "squash", "require_label": "code-mower:auto-merge", "delete_branch": True})
        round_tripped = policy_parity.parse_repo_policy_projection(exported)
        self.assertEqual(round_tripped, policy_parity.parse_repo_policy_text(v2_yml))
        self.assertEqual(round_tripped.auto_merge, policy_parity.AutoMergePolicy(enabled=True, method="squash", require_label="code-mower:auto-merge", delete_branch=True))

        for bad_am in (
            None,
            [],
            {"enabled": "true"},
            {"method": "merge"},
            {"method": "rebase"},
            {"delete_branch": "yes"},
            {"require_label": ""},
            {"require_label": "   "},
            {"require_label": "bad\nlabel"},
            {"require_label": "x" * 51},
            {"allow_protected_paths": True},
        ):
            with self.subTest(bad_am=bad_am):
                self.assertEqual(policy_parity.parse_repo_policy_projection({"auto_merge": bad_am}).policy_error, "repo_policy_invalid")

    def test_check_run_findings_parser_and_decision_waivers_without_comments(self) -> None:
        from code_mower.github_app import audit_dispatch, reconciler as cm_rec
        head, norm = SHAS[0], cm_rec._normalize_audit_product_lane
        def _mk_cr(*, pr: int = 10, sha: str = head, lane: str = "codex", verdict: str = "blocked", findings: list[dict[str, Any]] | None = None, count: int | None = None, trunc: bool = False, cid: int = 100, ts: str = "2026-12-14T00:05:00Z", slug: str = "code-mower-app") -> dict[str, Any]:
            pl = audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=pr, head_sha=sha, lane=lane, verdict=verdict, digest="a" * 64, summary="Structured check run", findings_count=(len(findings) if count is None and findings is not None else count), findings=tuple(findings) if findings is not None else None, findings_truncated=trunc).to_check_run_payload()
            return {**pl, "id": cid, "app": {"slug": slug}, "started_at": ts, "completed_at": ts}
        f5 = [{"finding_id": FID_A, "severity": "P2", "file": "src/a.py", "line": 12, "title": "Handle retry timeout"}, {"finding_id": "F2", "severity": "P3", "file": "src/a.py", "line": 20, "title": "Minor nit"}]
        f6 = [{**f5[0], "fix_hint": "Cap retry backoff to 3 attempts"}, f5[1]]
        cr5, cr6 = _mk_cr(findings=f5), _mk_cr(findings=f6)
        cr6_hint, cr_agy = {**cr6, "output": {**cr6["output"], "text": cr6["output"]["text"].replace("| Fix Hint |", "| Hint |")}}, _mk_cr(lane="antigravity", findings=[{"finding_id": "antigravity-cli:" + "4" * 20, "severity": "P1", "file": "src/b.py", "line": 7, "title": "Missing guard", "fix_hint": "Validate input before use"}])
        p5, p6, p6h, pagy = (policy_parity.parse_check_run_findings(r, expected_lane=ln, expected_pr_number=10, norm_lane=norm) for r, ln in ((cr5, "codex"), (cr6, "codex"), (cr6_hint, "codex"), (cr_agy, "antigravity")))
        bad_crs = (_mk_cr(findings=f6, trunc=True), _mk_cr(findings=f6, count=5), _mk_cr(pr=11, findings=f6), _mk_cr(findings=[{"finding_id": "F1", "severity": "P1", "file": "src/a.py", "line": 2, "title": "Display id blocker"}]), _mk_cr(findings=[{"finding_id": "claude:" + "1" * 20, "severity": "P2", "file": "src/a.py", "line": 2, "title": "Wrong lane id"}]), _mk_cr(findings=[{"finding_id": "F1", "severity": "P3", "file": "src/a.py", "line": 2, "title": "P3 only"}]), {**cr6, "conclusion": "timed_out"}, {**cr6, "output": {**cr6["output"], "summary": ""}}, {**cr6, "output": {**cr6["output"], "summary": cr6["output"]["summary"].replace(" Findings: 2.", "")}}, {**cr6, "output": {**cr6["output"], "text": cr6["output"]["text"] + "\n\nExtra line"}}, {**cr6, "output": {**cr6["output"], "text": cr6["output"]["text"].replace("| 12 |", f"| {'9' * 5000} |")}}, {**cr6, "output": {**cr6["output"], "title": f"PR #{'9' * 5000} codex audit - blocked"}})
        self.assertEqual((len(p5 or ()), p6[0]["fix_hint"], p6h[0]["fix_hint"], pagy[0]["finding_id"], all(policy_parity.parse_check_run_findings(bad, expected_lane="codex", expected_pr_number=10, norm_lane=norm) is None for bad in bad_crs)), (2, "Cap retry backoff to 3 attempts", "Cap retry backoff to 3 attempts", "antigravity-cli:" + "4" * 20, True))
        _snap, ev = (lambda runs, comments, bc="": PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=10, head_sha=head, state="open", draft=False, author="builder-bot", labels=("builder:antigravity", "codex-audit-blocked"), head_ref="antigravity/fix", base_ref="main", updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=("src/a.py",), check_runs=(CI_OK, *runs), comments=comments, decision_authorities=("triage-bot",), owner_logins=("repo-owner",), latest_base_change_at=bc)), (lambda s: default_metadata_gate_evaluator(s, trusted_audit_app_slugs=("code-mower-app",)))
        kv_ok, js_ok, two_blk = _dec(903, "triage-bot", f'id=D-1 scope=finding finding_id="{FID_A}" by=owner ref="#99"'), _dec(904, "triage-bot", {"id": "D-2", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head}), _mk_cr(findings=[f6[0], {"finding_id": FID_B, "severity": "P1", "file": "src/b.py", "line": 8, "title": "Second blocker"}])
        solo_yml = "version: 1\naudit:\n  policy_profile: solo\n"
        solo_pol, no_prof_pol, solo_f = policy_parity.parse_repo_policy_text(solo_yml), policy_parity.parse_repo_policy_text("version: 1\naudit:\n  blocker_severities: [P0, P1]\n"), [{"finding_id": FID_A, "severity": "P1", "file": "src/a.py", "line": 4, "title": "Real P1 blocker"}, {"finding_id": "F2", "severity": "P2", "file": "src/a.py", "line": 9, "title": "Advisory P2 on solo"}]
        solo_cr, (solo_pub_c, solo_pub_r, _) = _mk_cr(findings=solo_f), _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=10, head_sha=head, lane="codex", verdict="BLOCKED", run_id=509, comment_id=959, created_at=1_797_206_640, findings=solo_f)
        pre_bc_p2, _mk_solo = policy_parity.collect_publication_signals(PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=10, head_sha=head, state="open", draft=False, author="builder-bot", labels=("builder:antigravity", "codex-audit-blocked"), head_ref="antigravity/fix", base_ref="main", updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=("src/a.py",), check_runs=(CI_OK, _mk_cr(findings=f6, ts="2026-12-14T00:10:00Z")), comments=(solo_pub_c,), publication_runs={509: solo_pub_r}, actions_read_enabled=True, latest_base_change_at="2026-12-14T00:05:00Z"), trusted_audit_authors=frozenset({"github-actions[bot]"}), exact_head_verdicts={}, collect_p2_history=True, parse_binding=cm_rec._parse_publication_comment_binding, is_attested=cm_rec._is_publication_comment_attested, norm_lane=norm, is_trusted_check_run=lambda r: (r.get("app") or {}).get("slug") == "code-mower-app")[2], (lambda files=("src/a.py",), bref="main", runs=(solo_cr,), comms=(js_ok,), pruns=None, pol=solo_pol: PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=10, head_sha=head, state="open", draft=False, author="builder-bot", labels=("builder:antigravity", "codex-audit-blocked"), head_ref="antigravity/fix", base_ref=bref, updated_at="2026-12-14T00:00:00Z", default_branch="main", changed_files=files, check_runs=(CI_OK, *runs), comments=comms, publication_runs=pruns or {}, actions_read_enabled=bool(pruns), decision_authorities=("triage-bot",), owner_logins=("repo-owner",), repo_policy=pol))
        self.assertEqual((policy_parity.parse_repo_policy_projection(policy_parity.export_repo_policy_projection(solo_yml)), policy_parity.parse_repo_policy_projection({"p2_round_limit": 20}).p2_round_limit, bool(pre_bc_p2) and all(e.p0 > 0 or e.p1 > 0 for e in pre_bc_p2 if e.head_sha == head and e.lane == "codex")), (solo_pol, 20, True))
        self.assertEqual((ev(_snap((cr5,), (kv_ok,))).state, ev(_snap((cr6,), (js_ok,))).state, ev(_snap((cr6_hint,), (kv_ok,))).state, ev(_mk_solo()).state, ev(_mk_solo(files=("auth/login.py",))).reasons, ev(_mk_solo(files=({"filename": "docs/notes.md", "status": "renamed", "previous_filename": "auth/login.py"},))).reasons, ev(_mk_solo(files=("src/a.py", ""))).reasons, ev(_mk_solo(files=({"filename": "src/a.py", "status": "renamed"},))).reasons, ev(_mk_solo(files=({"filename": "src/a.py", "status": "renamed", "previous_filename": " auth/login.py "},))).reasons, ev(_mk_solo(files=(("docs/notes.md", "modified", 0, 0, ""),))).reasons, ev(_mk_solo(bref="release/1.0")).reasons, ev(_mk_solo(pol=no_prof_pol)).state, ev(_mk_solo(files=("auth/login.py",), pol=no_prof_pol)).reasons, ev(_mk_solo(runs=(), comms=(solo_pub_c, js_ok), pruns={509: solo_pub_r})).state, ev(_snap((cr6,), (_dec(905, "random-user", {"id": "D-U", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": head}),))).reasons, ev(_snap((cr6,), (_dec(906, "triage-bot", {"id": "D-S", "scope": "finding", "finding_id": FID_A, "by": "owner", "head_sha": SHAS[1]}),))).reasons, ev(_snap((cr6,), (_dec(907, "triage-bot", {"id": "D-T", "scope": "topic", "resolves": "Handle retry timeout", "by": "owner", "head_sha": head}),))).reasons, ev(_snap((_mk_cr(findings=f6, trunc=True),), (js_ok,))).reasons, ev(_snap(({**cr6, "conclusion": "timed_out"},), (js_ok,))).reasons, ev(_snap((two_blk,), (js_ok,))).reasons, ev(_snap((cr6,), (kv_ok,), bc="2026-12-14T00:06:00Z")).reasons, ev(_snap(({**cr6, "started_at": "", "completed_at": ""},), (js_ok,))).reasons, ev(_snap((_mk_cr(pr=99, lane="claude", verdict="pass", findings=None),), ())).reasons), ("success", "success", "success", "success", ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), "success", ("audit_blocked",), "success", ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), ("audit_blocked",)))

    def test_check_run_p2_round_limit_auto_graduation_without_legacy_comments(self) -> None:
        from code_mower.github_app import audit_dispatch
        server, head, ci_pr = _PolicyFakeServer(profile_name="active", allow_actions_read=False), SHAS[5], {**CI_OK, "pull_requests": [{"number": 77, "base": {"ref": "main"}}]}
        server.config_by_ref[("acme/widget", "main")], titles, timeline = (200, "version: 2\npreset: team\nblocking:\n  p2_round_limit: 6\n"), ("Validate auth token expiry", "Bound retry queue depth", "Normalize cache key casing", "Guard null webhook payload", "Escape branch ref query", "Close idle socket handle"), []
        for idx in range(6):
            sha, ts = SHAS[idx], f"2026-12-14T00:{idx * 2 + 1:02d}:00Z"
            timeline.append({"event": "committed", "sha": sha})
            fnds = [{"finding_id": f"codex:{(idx + 1):020x}", "severity": "P2", "file": f"src/mod_{idx}.py", "line": 10 + idx, "title": titles[idx], **({"fix_hint": f"Adjust round {idx} check cleanly"} if idx % 2 == 1 else {})}] + ([{"finding_id": FID_B, "severity": "P2", "file": "src/init.py", "line": 3, "title": "Init check"}] if idx == 0 else [])
            codex_pl, claude_pl = audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=77, head_sha=sha, lane="codex", verdict="blocked", digest="a" * 64, summary="P2 findings", findings_count=len(fnds), findings=tuple(fnds)).to_check_run_payload(), audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=77, head_sha=sha, lane="claude", verdict="pass", digest="b" * 64, summary="Clean", findings_count=0).to_check_run_payload()
            server.set_checks("acme/widget", sha, [ci_pr, {**codex_pl, "id": 200 + idx * 2, "app": {"slug": "code-mower-app"}, "started_at": ts, "completed_at": ts}, {**claude_pl, "id": 201 + idx * 2, "app": {"slug": "code-mower-app"}, "started_at": ts, "completed_at": ts}])
            if idx > 0: server.compares[("acme/widget", SHAS[idx - 1], sha)] = {"status": "ahead", "files": [{"filename": "src/init.py" if idx == 1 else f"src/mod_{idx - 1}.py", "status": "modified"}]}  # noqa: E701
        server.set_pr("acme/widget", 77, head_sha=head, labels=("builder:antigravity", "needs-codex-audit", "codex-audit-blocked"), repo_private=False)
        server.files[("acme/widget", 77)], server.timelines[("acme/widget", 77)] = [{"filename": "src/mod_5.py", "status": "modified", "additions": 4, "deletions": 2}], timeline
        cli = GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=False, app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock), transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=True)
        rec, grad_body = Reconciler(cli, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",), trusted_audit_creators=("trusted-auditor[bot]",)), p2_cap.format_p2_cap_graduation_marker(head_sha=head, followup_issue="#888", counted_rounds=6, limit=6, remaining_finding_ids=(f"codex:{6:020x}",), pr_number=77)
        v_need_log, server.comments[("acme/widget", 77)], paths_before = rec.reconcile_pr("acme/widget", 77).verdict, [{"id": 3000, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:20:00Z", "body": grad_body}], len(server.paths)
        v_grad, hist_cr_fetches, server.files[("acme/widget", 77)] = rec.reconcile_pr("acme/widget", 77).verdict, [p for p in server.paths[paths_before:] if p.endswith("/check-runs") and head not in p], [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 2, "deletions": 0}]
        v_prot, server.files[("acme/widget", 77)], server.statuses[("acme/widget", head)] = rec.reconcile_pr("acme/widget", 77).verdict, [{"filename": "src/mod_5.py", "status": "modified", "additions": 4, "deletions": 2}], [{"context": "code-mower/audit/codex", "state": "failure", "creator": {"login": "trusted-auditor[bot]"}}]
        v_status_blk, server.statuses[("acme/widget", head)], orig_head_runs = rec.reconcile_pr("acme/widget", 77).verdict, [], list(server.check_runs[("acme/widget", head)])
        server.check_runs[("acme/widget", head)], waived_cl_fid = [*orig_head_runs, {**orig_head_runs[1], "id": 999, "started_at": "2026-12-14T00:15:00Z", "completed_at": "2026-12-14T00:15:00Z", "output": {"title": orig_head_runs[1]["output"]["title"], "summary": orig_head_runs[1]["output"]["summary"]}}], "claude:" + "5" * 20
        v_opaque, waived_cl_pl = rec.reconcile_pr("acme/widget", 77).verdict, audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=77, head_sha=head, lane="claude", verdict="blocked", digest="c" * 64, summary="Waived claude P2", findings_count=1, findings=({"finding_id": waived_cl_fid, "severity": "P2", "file": "src/mod_5.py", "line": 4, "title": "Peer nit"},)).to_check_run_payload()
        server.prs[("acme/widget", 77)]["labels"], server.check_runs[("acme/widget", head)], server.comments[("acme/widget", 77)] = [{"name": lbl} for lbl in ("builder:antigravity", "needs-codex-audit", "needs-claude-audit", "codex-audit-blocked")], [orig_head_runs[0], orig_head_runs[1], {**waived_cl_pl, "id": 299, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:11:00Z", "completed_at": "2026-12-14T00:11:00Z"}], [{"id": 3000, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:20:00Z", "body": grad_body}, _dec(3001, "repo-owner", {"id": "D-W", "scope": "finding", "finding_id": waived_cl_fid, "by": "owner", "head_sha": head}, "2026-12-14T00:12:00Z")]
        v_waived_peer, p1_cr_pl, (newer_p2_c, newer_r, newer_j) = Reconciler(cli, clock=server.clock, owner_logins=("repo-owner",), trusted_audit_app_slugs=("code-mower-app",), trusted_audit_creators=("trusted-auditor[bot]",)).reconcile_pr("acme/widget", 77).verdict, audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=77, head_sha=head, lane="codex", verdict="blocked", digest="d" * 64, summary="P1 blocker", findings_count=1, findings=({"finding_id": f"codex:{6:020x}", "severity": "P1", "file": "src/mod_5.py", "line": 15, "title": "Real P1"},)).to_check_run_payload(), _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=77, head_sha=head, lane="codex", verdict="BLOCKED", run_id=950, comment_id=3050, created_at=1_797_207_600, findings=[{"finding_id": f"codex:{6:020x}", "severity": "P2", "file": "src/mod_5.py", "line": 15, "title": "Close idle socket handle"}])
        server.workflow_runs[("acme/widget", 950)], server.workflow_run_jobs[("acme/widget", 950)], server.check_runs[("acme/widget", head)], server.comments[("acme/widget", 77)] = newer_r, newer_j, [orig_head_runs[0], {**p1_cr_pl, "id": 298, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:11:00Z", "completed_at": "2026-12-14T00:11:00Z"}, orig_head_runs[2]], [{"id": 3000, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:25:00Z", "body": grad_body}, newer_p2_c]
        cli_act = GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=True, app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock), transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=True)
        rec_act, mixed_comments = Reconciler(cli_act, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",)), []
        v_p1_masked = rec_act.reconcile_pr("acme/widget", 77).verdict
        for idx in range(3):
            sha, fnds = SHAS[idx], [{"finding_id": f"codex:{(idx + 1):020x}", "severity": "P2", "file": f"src/mod_{idx}.py", "line": 10 + idx, "title": titles[idx]}] + ([{"finding_id": FID_B, "severity": "P2", "file": "src/init.py", "line": 3, "title": "Init check"}] if idx == 0 else [])
            for lane, verd, fl, off in (("codex", "BLOCKED", fnds, 0), ("claude", "PASS", [], 1)):
                mc, mr, mj = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=77, head_sha=sha, lane=lane, verdict=verd, run_id=960 + idx * 2 + off, comment_id=3100 + idx * 2 + off, created_at=1_797_206_460 + idx * 120 + off * 10, findings=fl)
                mixed_comments.append(mc); server.workflow_runs[("acme/widget", mr["id"])] = mr; server.workflow_run_jobs[("acme/widget", mr["id"])] = mj  # noqa: E702
            server.check_runs[("acme/widget", sha)] = [ci_pr]
        (older_cl_blk, older_r, older_j), (newer_cl_pass, newer_pr, newer_pj) = _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=77, head_sha=head, lane="claude", verdict="BLOCKED", run_id=970, comment_id=3200, created_at=1_797_206_400, findings=[{"finding_id": "claude:" + "6" * 20, "severity": "P2", "file": "src/mod_5.py", "line": 4, "title": "Old claude P2"}]), _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=77, head_sha=head, lane="claude", verdict="PASS", run_id=971, comment_id=3201, created_at=1_797_207_060, findings=[])
        server.workflow_runs[("acme/widget", 970)], server.workflow_run_jobs[("acme/widget", 970)], server.workflow_runs[("acme/widget", 971)], server.workflow_run_jobs[("acme/widget", 971)], server.check_runs[("acme/widget", head)], server.prs[("acme/widget", 77)]["labels"], server.comments[("acme/widget", 77)] = older_r, older_j, newer_pr, newer_pj, orig_head_runs, [{"name": lbl} for lbl in ("builder:antigravity", "needs-codex-audit", "codex-audit-blocked")], [*mixed_comments, older_cl_blk, newer_cl_pass, {"id": 3000, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:25:00Z", "body": grad_body}]
        v_mixed, server.timelines[("acme/widget", 77)] = rec_act.reconcile_pr("acme/widget", 77).verdict, [*({"event": "committed", "sha": f"{(100 + i):040x}"} for i in range(25)), *timeline[3:]]
        v_gap_blocked, server.timelines[("acme/widget", 77)], server.check_runs[("acme/widget", head)], server.comments[("acme/widget", 77)], tl_before = rec_act.reconcile_pr("acme/widget", 77).verdict, timeline, [orig_head_runs[0]], [older_cl_blk, newer_cl_pass], sum("/timeline" in p for p in server.paths)
        no_obs_tl, (unfetched_c, _, _) = (bool(rec_act.reconcile_pr("acme/widget", 77)) and sum("/timeline" in p for p in server.paths) == tl_before), _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=77, head_sha=SHAS[2], lane="codex", verdict="BLOCKED", run_id=9999, comment_id=3299, created_at=1_797_206_800, findings=[{"finding_id": FID_A, "severity": "P1", "file": "src/mod_2.py", "line": 1, "title": "Unfetched P1"}])
        server.check_runs[("acme/widget", head)], server.comments[("acme/widget", 77)] = orig_head_runs, [*mixed_comments, unfetched_c, {"id": 3000, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:25:00Z", "body": grad_body}]
        v_unfetched, other_pr_cl = rec_act.reconcile_pr("acme/widget", 77).verdict, audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=99, head_sha=head, lane="claude", verdict="pass", digest="f" * 64, summary="Other PR pass", findings_count=0).to_check_run_payload()
        server.comments[("acme/widget", 77)], server.check_runs[("acme/widget", head)], paths_cp = [*mixed_comments, {"id": 3000, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:25:00Z", "body": grad_body}], [orig_head_runs[0], orig_head_runs[1], {**other_pr_cl, "id": 398, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:11:00Z", "completed_at": "2026-12-14T00:11:00Z"}], len(server.paths)
        v_other_pr, server.check_runs[("acme/widget", head)], orig_r3 = rec_act.reconcile_pr("acme/widget", 77).verdict, orig_head_runs, list(server.check_runs[("acme/widget", SHAS[3])])
        self.assertEqual((len(hist_cr_fetches), sum(p.endswith(f"/{head}/check-runs") for p in server.paths[paths_cp:]), policy_parity.collect_check_run_p2_history_evidence(cli_act, "acme/widget", pr_number=77, head_sha=head, base_branch="main", repo_private=False, labels=(), check_runs=(), timeline=timeline, repo_policy=policy_parity.RepoPolicy(p2_round_limit=9999), is_trusted_check_run=lambda _r: True, is_internal_check=lambda *_a, **_k: False, housekeeping_re=policy_parity._FULL_SHA_RE, passing_conclusions=frozenset({"success"}), norm_builder=lambda s: s, norm_product=lambda s: s, recognized_builders=frozenset({"antigravity"})), policy_parity._timeline_head_shas([{"event": "committed", "sha": head}, {"event": "committed", "sha": SHAS[4]}, {"event": "committed", "sha": head}], head_sha=head, latest_base_change_at=""), policy_parity._timeline_head_shas([{"event": "committed", "sha": SHAS[0]}, {"event": "committed", "sha": SHAS[1]}, {"event": "committed", "sha": SHAS[0]}, {"event": "committed", "sha": head}], head_sha=head, latest_base_change_at=""), policy_parity._timeline_head_shas([{"event": "committed", "sha": SHAS[0]}, {"event": "head_ref_force_pushed", "commit_id": SHAS[0]}, {"event": "committed", "sha": head}, {"event": "head_ref_force_pushed", "commit_id": head}], head_sha=head, latest_base_change_at=""), [r["id"] for r in policy_parity._expand_cross_pr_audit_check_runs(type("_U", (), {"list_check_runs": staticmethod(lambda *_a, **_k: [{"id": 701, "name": "code-mower/audit/claude", "status": "completed", "conclusion": "success", "app": {"slug": "code-mower-app"}, "output": {"title": "claude audit"}}, {"id": 702, "name": "code-mower/audit/claude", "status": "in_progress", "conclusion": None, "app": {"slug": "code-mower-app"}, "output": {"title": ""}}, {"id": 703, "name": "code-mower/audit/claude", "status": "completed", "conclusion": "timed_out", "app": {"slug": "code-mower-app"}, "output": {"title": "claude audit timed out"}}, {"id": 704, "name": "code-mower/audit/claude", "status": "in_progress", "conclusion": None, "app": {"slug": "code-mower-app"}, "output": {"title": "PR #99 claude audit - in progress"}}, orig_head_runs[2]])})(), "acme/widget", head, [{**other_pr_cl, "id": 398, "app": {"slug": "code-mower-app"}}], pr_number=77, is_trusted_check_run=lambda r: (r.get("app") or {}).get("slug") == "code-mower-app", norm_lane=lambda s: s)[0]], policy_parity._expand_cross_pr_audit_check_runs(cli_act, "acme/widget", head, [{**other_pr_cl, "id": 397, "app": {"slug": "evil-app"}}], pr_number=77, is_trusted_check_run=lambda r: (r.get("app") or {}).get("slug") == "code-mower-app", norm_lane=lambda s: s)[1], policy_parity._expand_cross_pr_audit_check_runs(type("_C", (), {"list_check_runs": staticmethod(lambda *_a, **_k: (_ for _ in ()).throw(GitHubAPIError("GET", "/x", 502, "boom")))})(), "acme/widget", head, [{**other_pr_cl, "id": 398, "app": {"slug": "code-mower-app"}}], pr_number=77, is_trusted_check_run=lambda _r: True, norm_lane=lambda s: s)[1], policy_parity._expand_cross_pr_audit_check_runs(type("_T", (), {"list_check_runs": staticmethod(lambda _s, _h: [])})(), "acme/widget", head, [{**other_pr_cl, "id": 398, "app": {"slug": "code-mower-app"}}], pr_number=77, is_trusted_check_run=lambda _r: True, norm_lane=lambda s: s)[1]), (len(set(hist_cr_fetches)), 2, ({}, {}, ()), [], [], [SHAS[0], head], [398, 702, 703, orig_head_runs[2]["id"]], True, False, False))
        server.check_runs[("acme/widget", SHAS[3])] = [orig_r3[0], {**orig_r3[1], "started_at": "2026-12-14T00:30:00Z", "completed_at": "2026-12-14T00:30:00Z"}, orig_r3[2]]
        v_late_r3, server.prs[("acme/widget", 77)]["labels"], server.check_runs[("acme/widget", SHAS[3])] = rec_act.reconcile_pr("acme/widget", 77).verdict, [{"name": lbl} for lbl in ("builder:antigravity", "needs-codex-audit", "needs-claude-audit", "codex-audit-blocked")], [orig_r3[0], orig_r3[1], {**orig_r3[2], "started_at": "2026-12-14T00:10:00Z", "completed_at": "2026-12-14T00:10:00Z"}]
        v_oo_nonadj, server.check_runs[("acme/widget", SHAS[3])] = policy_parity.collect_check_run_p2_history_evidence(cli_act, "acme/widget", pr_number=77, head_sha=head, base_branch="main", repo_private=False, labels=("builder:antigravity", "needs-codex-audit", "needs-claude-audit", "codex-audit-blocked"), check_runs=orig_head_runs, timeline=timeline, repo_policy=policy_parity.RepoPolicy(p2_round_limit=2), is_trusted_check_run=lambda r: (r.get("app") or {}).get("slug") == "code-mower-app", is_internal_check=lambda n, **_k: n.startswith("code-mower/"), housekeeping_re=policy_parity._FULL_SHA_RE, passing_conclusions=frozenset({"success"}), norm_builder=lambda s: s, norm_product=lambda s: s, recognized_builders=frozenset({"antigravity"}))[1], [orig_r3[0], orig_r3[1], {**orig_r3[2], "started_at": "2026-12-14T00:30:00Z", "completed_at": "2026-12-14T00:30:00Z"}]
        v_late_peer, trunc_r3, server.timelines[("acme/widget", 77)], paths_short = rec_act.reconcile_pr("acme/widget", 77).verdict, audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=77, head_sha=SHAS[3], lane="codex", verdict="blocked", digest="e" * 64, summary="Truncated", findings_count=1, findings=({"finding_id": f"codex:{4:020x}", "severity": "P2", "file": "src/mod_3.py", "line": 13, "title": titles[3]},), findings_truncated=True).to_check_run_payload(), timeline[-2:], len(server.paths)
        no_short_hist_cr, server.timelines[("acme/widget", 77)], server.check_runs[("acme/widget", SHAS[3])] = (rec.reconcile_pr("acme/widget", 77) and not any(p.endswith("/check-runs") and head not in p for p in server.paths[paths_short:])), timeline, [ci_pr, {**trunc_r3, "id": 399, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:07:00Z", "completed_at": "2026-12-14T00:07:00Z"}, orig_r3[2]]
        v_hist_trunc, server.check_runs[("acme/widget", SHAS[3])], server.statuses[("acme/widget", SHAS[3])] = rec_act.reconcile_pr("acme/widget", 77).verdict, orig_r3, [{"context": "code-mower/audit/claude", "state": "success", "creator": {"login": "untrusted-user"}}, {"context": "code-mower/audit/claude", "state": "failure", "creator": {"login": "trusted-auditor[bot]"}}]
        v_hist_st_blk, server.statuses[("acme/widget", SHAS[3])], server.comments[("acme/widget", 77)], server.prs[("acme/widget", 77)]["base"]["repo"]["private"], paths_priv = Reconciler(cli_act, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",), trusted_audit_creators=("trusted-auditor[bot]",)).reconcile_pr("acme/widget", 77).verdict, [], [], True, len(server.paths)
        rec_priv = Reconciler(cli, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",), trusted_audit_creators=("trusted-auditor[bot]",), repo_policies={"acme/widget": policy_parity.parse_repo_policy_text("version: 2\npreset: team\nblocking:\n  p2_round_limit: 6\n")})
        no_priv_tl, server.prs[("acme/widget", 77)]["base"]["repo"]["private"], server.check_runs[("acme/widget", head)], server.comments[("acme/widget", 77)], paths_w = (rec_priv.reconcile_pr("acme/widget", 77) and not any("/timeline" in p for p in server.paths[paths_priv:])), False, orig_head_runs, [_dec(3099, "repo-owner", {"id": "D-ALL", "scope": "finding", "finding_id": f"codex:{6:020x}", "by": "owner", "head_sha": head}, "2026-12-14T00:12:00Z")], len(server.paths)
        no_waived_hist, (old_ec, old_er, old_ej) = (bool(Reconciler(cli, clock=server.clock, owner_logins=("repo-owner",), trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr("acme/widget", 77)) and not any(p.endswith("/check-runs") and head not in p for p in server.paths[paths_w:])), _make_pub_comment(repo_id=101, repo="acme/widget", pr_number=77, head_sha=f"{90:040x}", lane="codex", verdict="BLOCKED", run_id=955, comment_id=3090, created_at=1_797_206_400, findings=[{"finding_id": f"codex:{9:020x}", "severity": "P2", "file": "src/old.py", "line": 1, "title": "Old P2"}])
        server.workflow_runs[("acme/widget", 955)], server.workflow_run_jobs[("acme/widget", 955)], server.timelines[("acme/widget", 77)], server.comments[("acme/widget", 77)] = old_er, old_ej, [*({"event": "committed", "sha": f"{(150 + i):040x}"} for i in range(19)), *timeline[3:]], [old_ec, *mixed_comments, {"id": 3000, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:25:00Z", "body": grad_body}]
        v_long_tl, server.timelines[("acme/widget", 77)], cl_p1_pl = rec_act.reconcile_pr("acme/widget", 77).verdict, timeline, audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=77, head_sha=head, lane="claude", verdict="blocked", digest="9" * 64, summary="Peer P1", findings_count=1, findings=({"finding_id": "claude:" + "9" * 20, "severity": "P1", "file": "src/mod_5.py", "line": 2, "title": "Peer P1 blocker"},)).to_check_run_payload()
        server.check_runs[("acme/widget", head)], server.comments[("acme/widget", 77)], paths_p1 = [orig_head_runs[0], orig_head_runs[1], {**cl_p1_pl, "id": 297, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:11:00Z", "completed_at": "2026-12-14T00:11:00Z"}], [], len(server.paths)
        no_p1_hist, server.check_runs[("acme/widget", head)], paths_cif = (bool(rec.reconcile_pr("acme/widget", 77)) and not any("/timeline" in p or (p.endswith("/check-runs") and head not in p) for p in server.paths[paths_p1:])), [{**ci_pr, "conclusion": "failure"}, orig_head_runs[1], orig_head_runs[2]], len(server.paths)
        no_ci_fail_hist = bool(rec.reconcile_pr("acme/widget", 77)) and not any("/timeline" in p or (p.endswith("/check-runs") and head not in p) for p in server.paths[paths_cif:])
        self.assertEqual((v_need_log.reasons, v_grad.state, v_grad.reasons, v_prot.state, v_prot.reasons, v_status_blk.reasons, v_opaque.reasons, v_waived_peer.state, v_waived_peer.reasons, v_p1_masked.reasons, v_mixed.state, v_mixed.reasons, v_gap_blocked.reasons, no_obs_tl, v_unfetched.reasons, v_other_pr.reasons, v_late_r3.reasons, v_oo_nonadj, v_late_peer.reasons, no_short_hist_cr, v_hist_trunc.reasons, v_hist_st_blk.reasons, no_priv_tl, no_waived_hist, v_long_tl.state, v_long_tl.reasons, no_p1_hist, no_ci_fail_hist), (("p2_cap_followup_logging_required",), "success", ("p2_round_limit_graduated",), "pending", ("p2_round_limit_protected_path_owner_checkin",), ("audit_blocked",), ("audit_blocked",), "success", ("p2_round_limit_graduated",), ("audit_blocked",), "success", ("p2_round_limit_graduated",), ("audit_blocked",), True, ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), {}, ("audit_blocked",), True, ("audit_blocked",), ("audit_blocked",), True, True, "success", ("p2_round_limit_graduated",), True, True))

    def test_solo_org_preset_override_and_protected_path_decisions(self) -> None:
        from code_mower import policy_spec
        head, org_repo = SHAS[0], "codemower-ai/code-mower"
        solo_p2_yml = "version: 2\npreset: solo\nblocking:\n  severities: [P0, P1, P2]\n"
        solo_p2 = policy_parity.parse_repo_policy_text(solo_p2_yml)
        solo_proj = policy_spec.export_cloud_gate_projection(policy_spec.load_policy_spec_text(solo_p2_yml))
        self.assertEqual((solo_p2.policy_profile, solo_p2.blocker_severities, solo_proj.get("policy_profile")), ("solo", ("P0", "P1", "P2"), "solo"))
        self.assertEqual(policy_parity.parse_repo_policy_projection(solo_proj), solo_p2)
        self.assertEqual(policy_parity.parse_repo_policy_projection(policy_parity.export_repo_policy_projection(solo_p2_yml)), solo_p2)
        for bad_prof in ("", "bogus", 1):
            self.assertEqual(policy_parity.parse_repo_policy_projection({"policy_profile": bad_prof}).policy_error, "repo_policy_invalid")
        tl_owner = [{"event": "committed", "sha": head}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "solo-owner"}}]
        tl_intruder = [{"event": "committed", "sha": head}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "intruder"}}]
        self.assertTrue(has_exact_head_owner_gate_override(tl_owner, labels=("builder:antigravity", "gate:override"), head_sha=head, owner_logins=("solo-owner",), pr_author="solo-owner", repo=org_repo, allow_solo_org=True))
        for tl, lbls, owners, allow in (
            (tl_owner, ("builder:antigravity", "gate:override"), ("solo-owner",), False),
            (tl_owner, ("builder:antigravity", "gate:override"), ("solo-owner",), "yes"),
            (tl_owner, ("builder:antigravity", "gate:override"), ("solo-owner", "co-owner"), True),
            (tl_owner, ("builder:human", "gate:override"), ("solo-owner",), True),
            (tl_owner, ("gate:override",), ("solo-owner",), True),
            (tl_intruder, ("builder:antigravity", "gate:override"), ("solo-owner",), True),
            ([{"event": "committed", "sha": head}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "todo_owner_login"}}], ("builder:antigravity", "gate:override"), ("todo_owner_login",), True),
        ):
            self.assertFalse(has_exact_head_owner_gate_override(tl, labels=lbls, head_sha=head, owner_logins=owners, pr_author="solo-owner", repo=org_repo, allow_solo_org=allow))  # type: ignore[arg-type]

        def _eval_org(*, repo_policy: policy_parity.RepoPolicy | None, owners: tuple[str, ...] = ("solo-owner",), labels: tuple[str, ...] = ("builder:antigravity", "gate:override"), timeline: list[dict[str, Any]] | None = None, comments: tuple[dict[str, Any], ...] = (), owner_meta: tuple[str, str] | None = ("codemower-ai", "Organization")):
            srv = _PolicyFakeServer(profile_name="active", allow_actions_read=True)
            srv.set_pr(org_repo, 888, head_sha=head, labels=labels)
            srv.prs[(org_repo, 888)]["user"] = {"login": "solo-owner"}
            if owner_meta is not None:
                srv.prs[(org_repo, 888)]["base"]["repo"]["owner"] = {"login": owner_meta[0], "type": owner_meta[1]}
            srv.files[(org_repo, 888)] = [{"filename": ".github/workflows/code-mower-gate.yml", "status": "modified", "additions": 2, "deletions": 1}]
            srv.set_checks(org_repo, head, [CI_OK])
            srv.add_attested_audit(org_repo, head, lane="claude")
            srv.timelines[(org_repo, 888)] = list(tl_owner if timeline is None else timeline)
            if comments:
                srv.comments[(org_repo, 888)].extend(comments)
            cli = GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="active", repos=(org_repo,), allow_actions_read=True, app_slug="code-mower-app"), transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock), transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep)
            rec = Reconciler(cli, clock=srv.clock, owner_logins=owners, repo_policies=({org_repo: repo_policy} if repo_policy is not None else {}))
            return rec.reconcile_pr(org_repo, 888).verdict

        dec_owner = _dec(991, "solo-owner", {"id": "D-PROT", "scope": "protected_path", "by": "owner", "head_sha": head})
        dec_intruder = _dec(992, "intruder", {"id": "D-PROT", "scope": "protected_path", "by": "owner", "head_sha": head})
        self.assertEqual(_eval_org(repo_policy=solo_p2).state, "success")
        self.assertEqual(_eval_org(repo_policy=solo_p2, labels=("builder:antigravity",), comments=(dec_owner,)).state, "success")
        for non_solo in (
            policy_parity.parse_repo_policy_projection({"policy_profile": "team"}),
            policy_parity.parse_repo_policy_projection({"policy_profile": "regulated"}),
            policy_parity.RepoPolicy(from_default_branch_config=True, policy_profile=""),
            policy_parity.RepoPolicy(from_default_branch_config=False, policy_profile="solo"),
            None,
        ):
            self.assertEqual(_eval_org(repo_policy=non_solo).reasons, ("gate_override_invalid_or_stale",))
            self.assertEqual(_eval_org(repo_policy=non_solo, labels=("builder:antigravity",), comments=(dec_owner,)).reasons, ("protected_path_owner_approval_required",))
        for bad_owner_meta in (("codemower-ai", "User"), ("other-org", "Organization"), ("", "Organization"), None):
            self.assertEqual(_eval_org(repo_policy=solo_p2, owner_meta=bad_owner_meta).reasons, ("gate_override_invalid_or_stale",))
            self.assertEqual(_eval_org(repo_policy=solo_p2, labels=("builder:antigravity",), comments=(dec_owner,), owner_meta=bad_owner_meta).reasons, ("protected_path_owner_approval_required",))
        for bad_kw in (
            dict(owners=("solo-owner", "co-owner")),
            dict(labels=("builder:human", "gate:override")),
            dict(labels=("gate:override",)),
            dict(timeline=tl_intruder),
        ):
            self.assertEqual(_eval_org(repo_policy=solo_p2, **bad_kw).reasons, ("gate_override_invalid_or_stale",))
        for bad_kw, want_reason in (
            (dict(owners=("solo-owner", "co-owner"), labels=("builder:antigravity",), comments=(dec_owner,)), ("protected_path_owner_approval_required",)),
            (dict(labels=("builder:human",), comments=(dec_owner,)), ("protected_path_owner_approval_required",)),
            (dict(labels=(), comments=(dec_owner,)), ("builder_provenance_missing",)),
            (dict(labels=("builder:antigravity",), comments=(dec_intruder,)), ("protected_path_owner_approval_required",)),
        ):
            self.assertEqual(_eval_org(repo_policy=solo_p2, **bad_kw).reasons, want_reason)

    def test_single_lane_p2_convergence_history_verdict_and_reconciler_e2e(self) -> None:
        from code_mower.github_app import audit_dispatch
        req = frozenset({"codex", "claude"})
        entries: list[policy_parity.P2RoundEntry] = []
        diffs: dict[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {}
        ci_map: dict[str, bool] = {}
        titles = ("Validate token expiry", "Bound retry depth", "Normalize cache key")
        for idx in range(3):
            sha, ts = SHAS[idx], f"2026-12-14T00:{idx * 2 + 1:02d}:00Z"
            fids = (f"codex:{(idx + 1):020x}", *((FID_B,) if idx == 0 else ()))
            ffiles = ((f"codex:{(idx + 1):020x}", f"src/mod_{idx}.py"), *(((FID_B, "src/init.py"),) if idx == 0 else ()))
            ftitles = ((f"codex:{(idx + 1):020x}", titles[idx]), *(((FID_B, "Init check"),) if idx == 0 else ()))
            entries.append(policy_parity.P2RoundEntry(sha, "codex", "blocked", 0, 0, len(fids), fids, ffiles, ftitles, ts, 100 + idx * 2, idx * 2))
            entries.append(policy_parity.P2RoundEntry(sha, "claude", "pass", 0, 0, 0, (), (), (), ts, 101 + idx * 2, idx * 2 + 1))
            if idx > 0:
                diffs[(SHAS[idx - 1], sha)] = (("src/init.py" if idx == 1 else f"src/mod_{idx - 1}.py",), ())
            ci_map[sha] = True
        head = SHAS[2]
        ev_team = policy_parity.evaluate_p2_history(entries, current_head_sha=head, repo_policy=policy_parity.RepoPolicy(p2_round_limit=4), required_lanes=req, current_ci_passed=True, round_diffs=diffs, round_ci_passed=ci_map)
        ev_lim6 = policy_parity.evaluate_p2_history(entries, current_head_sha=head, repo_policy=policy_parity.RepoPolicy(p2_round_limit=6), required_lanes=req, current_ci_passed=True, round_diffs=diffs, round_ci_passed=ci_map)
        ev_owner = policy_parity.evaluate_p2_history(entries, current_head_sha=head, repo_policy=policy_parity.RepoPolicy(p2_round_limit=6, p2_limit_require_owner=True), required_lanes=req, current_ci_passed=True, round_diffs=diffs, round_ci_passed=ci_map)
        ev_gap = policy_parity.evaluate_p2_history(entries, current_head_sha=head, repo_policy=policy_parity.RepoPolicy(p2_round_limit=4), required_lanes=req, current_ci_passed=True, round_diffs={(SHAS[1], SHAS[2]): diffs[(SHAS[1], SHAS[2])]}, round_ci_passed=ci_map)
        two_lane_entries = [*entries[:-1], policy_parity.P2RoundEntry(head, "claude", "blocked", 0, 0, 1, ("claude:" + "3" * 20,), (("claude:" + "3" * 20, "src/peer.py"),), (("claude:" + "3" * 20, "Peer P2"),), "2026-12-14T00:05:00Z", 105, 5)]
        ev_two = policy_parity.evaluate_p2_history(two_lane_entries, current_head_sha=head, repo_policy=policy_parity.RepoPolicy(p2_round_limit=4), required_lanes=req, current_ci_passed=True, round_diffs=diffs, round_ci_passed=ci_map)
        assert ev_team is not None and ev_lim6 is not None and ev_two is not None
        self.assertEqual((ev_team.eligible, ev_team.reason, ev_team.counted_rounds, ev_team.limit, ev_lim6.eligible, ev_lim6.limit, ev_owner, ev_gap, ev_two.eligible, ev_two.reason), (True, "p2_single_lane_convergence_reached", 3, 3, True, 3, None, None, False, "below_p2_round_limit"))
        grad_c = {"id": 900, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:10:00Z", "body": p2_cap.format_p2_cap_graduation_marker(head_sha=head, followup_issue="#321", counted_rounds=3, limit=3, remaining_finding_ids=(f"codex:{3:020x}",), pr_number=88)}
        self.assertEqual((
            policy_parity.resolve_p2_cap_verdict(ev_team, comments=(grad_c,), pr_number=88, head_sha=head, protected_hits=(), independent_passed=("claude",), trusted_authors=("code-mower-app[bot]",))[0:3:2],  # type: ignore[index]
            policy_parity.resolve_p2_cap_verdict(ev_team, comments=(grad_c,), pr_number=88, head_sha=head, protected_hits=(".github/workflows/ci.yml",), independent_passed=("claude",), trusted_authors=("code-mower-app[bot]",))[0:3:2],  # type: ignore[index]
            policy_parity.resolve_p2_cap_verdict(ev_team, comments=(grad_c,), pr_number=88, head_sha=head, protected_hits=(), independent_passed=(), trusted_authors=("code-mower-app[bot]",)),
        ), (("success", ("p2_round_limit_graduated",)), ("pending", ("p2_round_limit_protected_path_owner_checkin",)), None))

        # E2E Reconciler Check-Run 3-round single-lane convergence: graduates on team, holds protected path, stays blocked on regulated.
        server, ci_pr, timeline = _PolicyFakeServer(profile_name="active", allow_actions_read=False), {**CI_OK, "pull_requests": [{"number": 88, "base": {"ref": "main"}}]}, []
        server.config_by_ref[("acme/widget", "main")] = (200, "version: 2\npreset: team\n")
        for idx in range(3):
            sha, ts = SHAS[idx], f"2026-12-14T00:{idx * 2 + 1:02d}:00Z"
            timeline.append({"event": "committed", "sha": sha})
            fnds = [{"finding_id": f"codex:{(idx + 1):020x}", "severity": "P2", "file": f"src/mod_{idx}.py", "line": 10 + idx, "title": titles[idx]}] + ([{"finding_id": FID_B, "severity": "P2", "file": "src/init.py", "line": 3, "title": "Init check"}] if idx == 0 else [])
            cx = audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=88, head_sha=sha, lane="codex", verdict="blocked", digest="a" * 64, summary="P2 findings", findings_count=len(fnds), findings=tuple(fnds)).to_check_run_payload()
            cl = audit_dispatch.AuditVerdictPayload(repo="acme/widget", pr_number=88, head_sha=sha, lane="claude", verdict="pass", digest="b" * 64, summary="Clean", findings_count=0).to_check_run_payload()
            server.set_checks("acme/widget", sha, [ci_pr, {**cx, "id": 500 + idx * 2, "app": {"slug": "code-mower-app"}, "started_at": ts, "completed_at": ts}, {**cl, "id": 501 + idx * 2, "app": {"slug": "code-mower-app"}, "started_at": ts, "completed_at": ts}])
            if idx > 0:
                server.compares[("acme/widget", SHAS[idx - 1], sha)] = {"status": "ahead", "files": [{"filename": "src/init.py" if idx == 1 else f"src/mod_{idx - 1}.py", "status": "modified"}]}
        server.set_pr("acme/widget", 88, head_sha=head, labels=("builder:antigravity", "needs-codex-audit", "needs-claude-audit", "codex-audit-blocked"), repo_private=False)
        server.files[("acme/widget", 88)], server.timelines[("acme/widget", 88)], server.comments[("acme/widget", 88)] = [{"filename": "src/mod_2.py", "status": "modified", "additions": 3, "deletions": 1}], timeline, [grad_c]
        cli = GitHubAppClient(InstallationTokenProvider(_make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=False, app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock), transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=True)
        rec = Reconciler(cli, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",))
        v_ok = rec.reconcile_pr("acme/widget", 88).verdict
        server.files[("acme/widget", 88)] = [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 2, "deletions": 0}]
        v_prot = rec.reconcile_pr("acme/widget", 88).verdict
        server.files[("acme/widget", 88)], server.config_by_ref[("acme/widget", "main")] = [{"filename": "src/mod_2.py", "status": "modified", "additions": 3, "deletions": 1}], (200, "version: 2\npreset: regulated\n")
        v_reg = Reconciler(cli, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr("acme/widget", 88).verdict
        self.assertEqual((v_ok.state, v_ok.reasons, v_prot.state, v_prot.reasons, v_reg.state, v_reg.reasons), ("success", ("p2_round_limit_graduated",), "pending", ("p2_round_limit_protected_path_owner_checkin",), "failure", ("audit_blocked",)))
        # Solo 2-round convergence (both default p2_round_limit=2 and solo with p2_round_limit=4): graduates at Round 2 on non-protected paths, holds on protected paths, stays blocked on team.
        head2 = SHAS[1]
        entries2, diffs2, ci2 = entries[:4], {(SHAS[0], head2): diffs[(SHAS[0], head2)]}, {SHAS[0]: True, head2: True}
        ev_solo_2 = policy_parity.evaluate_p2_history(entries2, current_head_sha=head2, repo_policy=policy_parity.RepoPolicy(p2_round_limit=2, policy_profile="solo"), required_lanes=req, current_ci_passed=True, round_diffs=diffs2, round_ci_passed=ci2)
        ev_solo_4 = policy_parity.evaluate_p2_history(entries2, current_head_sha=head2, repo_policy=policy_parity.RepoPolicy(p2_round_limit=4, policy_profile="solo"), required_lanes=req, current_ci_passed=True, round_diffs=diffs2, round_ci_passed=ci2)
        ev_team_2 = policy_parity.evaluate_p2_history(entries2, current_head_sha=head2, repo_policy=policy_parity.RepoPolicy(p2_round_limit=4, policy_profile="team"), required_lanes=req, current_ci_passed=True, round_diffs=diffs2, round_ci_passed=ci2)
        assert ev_solo_2 is not None and ev_solo_4 is not None
        self.assertEqual((ev_solo_2.eligible, ev_solo_2.reason, ev_solo_2.limit, ev_solo_4.eligible, ev_solo_4.reason, ev_solo_4.limit, ev_team_2), (True, "p2_round_limit_reached", 2, True, "p2_single_lane_convergence_reached", 2, None))
        grad_c2 = {"id": 901, "user": {"login": "code-mower-app[bot]"}, "created_at": "2026-12-14T00:10:00Z", "body": p2_cap.format_p2_cap_graduation_marker(head_sha=head2, followup_issue="#322", counted_rounds=2, limit=2, remaining_finding_ids=(f"codex:{2:020x}",), pr_number=88)}
        server.set_pr("acme/widget", 88, head_sha=head2, labels=("builder:antigravity", "needs-codex-audit", "needs-claude-audit", "codex-audit-blocked"), repo_private=False)
        server.files[("acme/widget", 88)], server.timelines[("acme/widget", 88)], server.comments[("acme/widget", 88)] = [{"filename": "src/mod_1.py", "status": "modified", "additions": 3, "deletions": 1}], timeline[:2], [grad_c2]
        server.config_by_ref[("acme/widget", "main")] = (200, "version: 2\npreset: solo\nblocking:\n  severities: [P0, P1, P2]\n  p2_round_limit: 4\n")
        v_solo_ok = Reconciler(cli, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr("acme/widget", 88).verdict
        server.files[("acme/widget", 88)] = [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 2, "deletions": 0}]
        v_solo_prot = Reconciler(cli, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr("acme/widget", 88).verdict
        server.files[("acme/widget", 88)], server.config_by_ref[("acme/widget", "main")] = [{"filename": "src/mod_1.py", "status": "modified", "additions": 3, "deletions": 1}], (200, "version: 2\npreset: team\n")
        v_team_r2 = Reconciler(cli, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr("acme/widget", 88).verdict
        self.assertEqual((v_solo_ok.state, v_solo_ok.reasons, v_solo_prot.state, v_solo_prot.reasons, v_team_r2.state, v_team_r2.reasons), ("success", ("p2_round_limit_graduated",), "pending", ("p2_round_limit_protected_path_owner_checkin",), "failure", ("audit_blocked",)))
