"""Tests for S2S POST /internal/decisions endpoint, persistence, and gate evaluation."""
from __future__ import annotations

import http.client, json, socket, sys, threading, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower.github_app import (
    ChangedFileMetadata, GitHubAppClient, GitHubAppConfig, InstallationTokenProvider,
    PullRequestSnapshot, RawHttpResponse, Reconciler, RepositoryAllowlist,
    audit_dispatch, cli, compute_webhook_signature, default_metadata_gate_evaluator,
    get_profile, policy_parity,
)
from code_mower.github_app.state_store import GateStateStore, GateStateStoreCorruptError

REPO, OTHER_REPO, SHA_A, SHA_B = "acme/widget", "acme/unlisted", "a" * 40, "b" * 40
FID_A, FID_B, S2S_FIXTURE = "codex:" + "1" * 20, "codex:" + "2" * 20, "s2s-internal-decision-hmac-val"


def _blocked_cr(pr_number: int, head_sha: str, findings: tuple[dict[str, Any], ...], *, lane: str = "codex", run_id: int = 501) -> dict[str, Any]:
    pl = audit_dispatch.AuditVerdictPayload(
        repo=REPO, pr_number=pr_number, head_sha=head_sha, lane=lane, verdict="blocked",
        digest="d" * 64, summary="Blocked with structured findings", findings_count=len(findings), findings=findings,
    ).to_check_run_payload()
    return {**pl, "id": run_id, "app": {"slug": "code-mower-gate"}, "started_at": "2026-12-30T10:00:00Z", "completed_at": "2026-12-30T10:00:00Z"}


def _pass_cr(head_sha: str, *, name: str = "code-mower/audit/claude", app_slug: str = "code-mower-gate", run_id: int = 502) -> dict[str, Any]:
    return {"id": run_id, "name": name, "head_sha": head_sha, "status": "completed", "conclusion": "success", "app": {"slug": app_slug}, "started_at": "2026-12-30T10:00:00Z", "completed_at": "2026-12-30T10:00:00Z"}


def _base_snapshot(**overrides: Any) -> PullRequestSnapshot:
    defaults: dict[str, Any] = {
        "repo": REPO, "repo_id": 101, "pr_number": 42, "head_sha": SHA_A, "state": "open", "draft": False,
        "author": "octocat", "labels": ("builder:antigravity", "needs-codex-audit", "needs-claude-audit"),
        "head_ref": "feat/s2s", "base_ref": "main", "updated_at": "2026-12-30T10:05:00Z", "default_branch": "main",
        "changed_files": (ChangedFileMetadata("src/app.py", "modified", 5, 2),), "changed_files_count": 1,
        "additions": 5, "deletions": 2, "pr_changed_lines": 7, "pr_changed_files": 1,
        "check_runs": (_pass_cr(SHA_A, name="ci / pytest", app_slug="github-actions", run_id=100), _pass_cr(SHA_A, name="code-mower/audit/codex", run_id=101), _pass_cr(SHA_A, name="code-mower/audit/claude", run_id=102)),
    }
    return PullRequestSnapshot(**(defaults | overrides))


def _eval(snap: PullRequestSnapshot) -> Any:
    return default_metadata_gate_evaluator(snap, trusted_audit_app_slugs=("code-mower-gate",))


class InternalDecisionsTests(unittest.TestCase):
    def _start_server(self, rec: Reconciler, store: GateStateStore | None, **kwargs: Any) -> int:
        srv = cli.create_webhook_http_server(rec, host="127.0.0.1", port=0, state_store=store, **kwargs)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), t.join(timeout=3)))
        return int(srv.server_address[1])

    def _post(self, port: int, body: dict[str, Any] | bytes, *, secret: str | None = S2S_FIXTURE, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        hdrs = {"Content-Type": "application/json", **dict(headers or {})}
        if secret is not None and "X-Code-Mower-Signature-256" not in hdrs:
            hdrs["X-Code-Mower-Signature-256"] = compute_webhook_signature(raw, secret)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("POST", "/internal/decisions", body=raw, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def _raw_http(self, port: int, raw_request: bytes) -> tuple[int, dict[str, Any]]:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(raw_request)
            chunks: list[bytes] = []
            while chunk := sock.recv(4096):
                chunks.append(chunk)
            head, body = b"".join(chunks).split(b"\r\n\r\n", 1)
            return int(head.split(b" ", 2)[1]), json.loads(body.decode("utf-8"))

    def _make_fake_reconciler(self, *, state: dict[str, Any], store: GateStateStore | None = None, owner_logins: tuple[str, ...] = ()) -> Reconciler:
        cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile("active"), app_slug="code-mower-gate")
        auth_body = json.dumps({"token": "ghs_test", "expires_at": "2099-01-01T00:00:00Z", "permissions": {"metadata": "read", "pull_requests": "read", "issues": "read", "checks": "read", "statuses": "write"}}).encode("utf-8")

        def _api(method: str, url: str, _h: Any, body: bytes | None, _t: float) -> RawHttpResponse:
            head = state["head_sha"]
            if method == "POST" and f"/statuses/{head}" in url:
                rec_st = json.loads((body or b"{}").decode("utf-8"))
                state["published"].append(rec_st)
                state["statuses"].insert(0, {**rec_st, "creator": {"login": "code-mower-gate[bot]"}})
                return RawHttpResponse(201, {}, json.dumps(rec_st).encode("utf-8"))
            routes: list[tuple[str, Any]] = [
                ("/pulls/42/files", state["files"]),
                ("/issues/42/comments", []),
                ("/issues/42/timeline", state.get("timeline", [])),
                ("/pulls/42/reviews", state.get("reviews", [])),
                (f"/commits/{head}/check-runs", {"total_count": len(state["check_runs"]), "check_runs": state["check_runs"]}),
                (f"/commits/{head}/statuses", state["statuses"]),
                (f"/commits/{head}/pulls", [{"number": 42, "state": "open", "head": {"sha": head}}]),
            ]
            if method == "GET" and url.endswith("/pulls/42"):
                pr = {"number": 42, "state": "open", "draft": False, "title": "Add S2S decisions", "user": {"login": "octocat"}, "labels": [{"name": lbl} for lbl in state["labels"]], "head": {"sha": head, "ref": "feat/s2s", "repo": {"id": 101}}, "base": {"ref": "main", "sha": "9" * 40, "repo": {"id": 101, "default_branch": "main", "private": False, "owner": {"login": "acme", "type": "Organization"}}}, "changed_files": len(state["files"]), "additions": sum(f["additions"] for f in state["files"]), "deletions": sum(f["deletions"] for f in state["files"]), "updated_at": "2026-12-30T10:05:00Z"}
                return RawHttpResponse(200, {}, json.dumps(pr).encode("utf-8"))
            for needle, payload in routes:
                if method == "GET" and needle in url:
                    return RawHttpResponse(200, {}, json.dumps(payload).encode("utf-8"))
            return RawHttpResponse(404, {}, b'{"message":"not found"}')

        client = GitHubAppClient(InstallationTokenProvider(cfg, transport=lambda *_a: RawHttpResponse(201, {}, auth_body), signer=lambda _d: b"sig"), transport=_api)
        return Reconciler(client, webhook_secret="webhook-secret", trusted_audit_app_slugs=("code-mower-gate",), owner_logins=owner_logins, state_store=store)

    def test_auth_framing_and_schema_fail_closed(self) -> None:
        state = {"head_sha": SHA_A, "labels": [], "files": [], "check_runs": [], "statuses": [], "published": []}
        valid_body = {"repo": REPO, "pr_number": 42, "head_sha": SHA_A, "actor": "owner@example.com", "resolves": ["protected_path"], "note": "Owner approved"}
        with GateStateStore(":memory:") as store:
            rec = self._make_fake_reconciler(state=state, store=store)
            port_unset = self._start_server(rec, store, gate_s2s_secret=None)
            self.assertEqual((self._post(port_unset, valid_body, secret=S2S_FIXTURE), store.list_control_plane_decisions(REPO, 42, SHA_A)), ((403, {"error": "invalid_signature"}), []))

            port = self._start_server(rec, store, gate_s2s_secret=S2S_FIXTURE)
            chunked = b"POST /internal/decisions HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{}"
            self.assertEqual(
                (self._post(port, valid_body, secret=None), self._post(port, valid_body, secret="wrong"), self._raw_http(port, chunked), self._post(port, b"{" + b" " * (cli.MAX_INTERNAL_DECISION_BYTES + 1) + b"}"), self._post(port, {**valid_body, "repo": OTHER_REPO})),
                ((403, {"error": "invalid_signature"}), (403, {"error": "invalid_signature"}), (400, {"error": "invalid_content_length"}), (413, {"error": "payload_too_large"}), (403, {"error": "repo_not_allowed"})),
            )
            for bad in (
                {**valid_body, "extra": 1}, {**valid_body, "repo": "acme/*"}, {**valid_body, "pr_number": 0}, {**valid_body, "pr_number": True},
                {**valid_body, "head_sha": "A" * 40}, {**valid_body, "head_sha": SHA_A + "\n"}, {**valid_body, "actor": "   "},
                {**valid_body, "actor": "a" * 121}, {**valid_body, "actor": "owner\nbad"}, {**valid_body, "resolves": [], "waives": []},
                {**valid_body, "resolves": ["unknown"]}, {**valid_body, "resolves": "protected_path"}, {**valid_body, "resolves": [], "waives": ["F1"]},
                {**valid_body, "resolves": [], "waives": ["codex:nothex"]}, {**valid_body, "note": "n" * 501}, {**valid_body, "note": "Bearer " + "x" * 24},
                b'{"repo":"acme/widget","repo":"acme/widget","pr_number":42,"head_sha":"' + SHA_A.encode() + b'","actor":"alice","resolves":["protected_path"]}',
            ):
                self.assertEqual(self._post(port, bad), (400, {"error": "invalid_internal_decision"}), msg=f"failed on {bad!r}")

            port_no_db = self._start_server(self._make_fake_reconciler(state=state, store=None), None, gate_s2s_secret=S2S_FIXTURE)
            self.assertEqual(self._post(port_no_db, valid_body), (503, {"error": "state_store_unavailable", "retryable": True}))
            with GateStateStore(":memory:") as other_store:
                self.assertRaises(ValueError, cli.create_webhook_http_server, rec, host="127.0.0.1", port=0, state_store=other_store, gate_s2s_secret=S2S_FIXTURE)
            with mock.patch.object(rec.dispatcher, "dispatch", return_value=mock.Mock(accepted=False)):
                self.assertEqual(self._post(port, valid_body), (503, {"error": "reconcile_dispatch_failed", "retryable": True}))

    def test_state_store_upsert_idempotency_and_sha_isolation(self) -> None:
        with GateStateStore(":memory:") as store:
            # Idempotent upsert updates actor/note and advances created_at monotonically so post-base-change re-approvals work.
            first = store.upsert_control_plane_decision(REPO, 42, SHA_A, actor="alice", resolves=["pr_size", "protected_path"], note="v1", now=100.0)
            dup = store.upsert_control_plane_decision(REPO, 42, SHA_A, actor="bob", resolves=["protected_path", "pr_size"], note="v2", now=120.0)
            waive = store.upsert_control_plane_decision(REPO, 42, SHA_A, actor="alice", waives=[FID_A], now=130.0)
            other = store.upsert_control_plane_decision(REPO, 42, SHA_B, actor="alice", resolves=["test_integrity"], now=140.0)
            rows_a, rows_b = store.list_control_plane_decisions(REPO, 42, SHA_A), store.list_control_plane_decisions(REPO, 42, SHA_B)
            self.assertEqual((first["decision_key"], len(rows_a), rows_a[0]["actor"], rows_a[0]["note"], rows_a[0]["created_at"], rows_a[0]["resolves"], rows_a[1]["waives"], [r["resolves"] for r in rows_b]), (dup["decision_key"], 2, "bob", "v2", 120.0, ["pr_size", "protected_path"], [FID_A], [["test_integrity"]]))
            self.assertNotEqual(waive["decision_key"], other["decision_key"])
            store._conn_or_raise().execute("UPDATE control_plane_decisions SET resolves_json='bad' WHERE head_sha=?", (SHA_B,))
            with self.assertRaises(GateStateStoreCorruptError):
                store.list_control_plane_decisions(REPO, 42, SHA_B)

    def test_resolves_waives_exact_head_and_owner_changes_requested(self) -> None:
        cp_base = {"repo": REPO, "pr_number": 42, "head_sha": SHA_A, "decision_key": "k1", "actor": "owner@acme.dev", "resolves": [], "waives": [], "created_at": 1000.0}
        cp_prot, cp_size, cp_test = {**cp_base, "resolves": ["protected_path"]}, {**cp_base, "resolves": ["pr_size"]}, {**cp_base, "resolves": ["test_integrity"]}
        cp_w1, cp_w12 = {**cp_base, "waives": [FID_A]}, {**cp_base, "waives": [FID_A, FID_B]}

        prot_files = (ChangedFileMetadata(".github/workflows/ci.yml", "modified", 2, 1),)
        self.assertEqual((_eval(_base_snapshot(changed_files=prot_files)).reasons, _eval(_base_snapshot(changed_files=prot_files, control_plane_decisions=({**cp_prot, "head_sha": SHA_B},))).reasons, _eval(_base_snapshot(changed_files=prot_files, control_plane_decisions=(cp_prot,))).state, _eval(_base_snapshot(changed_files=prot_files, control_plane_decisions=(cp_prot,), owner_changes_requested=True)).reasons), (("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",), "success", ("protected_path_owner_approval_required",)))

        size_kw = {"repo_policy": policy_parity.RepoPolicy(max_pr_lines=10), "additions": 20, "deletions": 5, "pr_changed_lines": 25}
        self.assertEqual((_eval(_base_snapshot(**size_kw)).reasons, _eval(_base_snapshot(**size_kw, control_plane_decisions=({**cp_size, "head_sha": SHA_B},))).reasons, _eval(_base_snapshot(**size_kw, control_plane_decisions=(cp_size,))).state, _eval(_base_snapshot(**size_kw, control_plane_decisions=(cp_size,), owner_changes_requested=True)).reasons), (("pr_size_exceeded",), ("pr_size_exceeded",), "success", ("pr_size_exceeded",)))

        del_test = (ChangedFileMetadata("tests/test_auth.py", "removed", 0, 50),)
        self.assertEqual((_eval(_base_snapshot(changed_files=del_test)).reasons, _eval(_base_snapshot(changed_files=del_test, control_plane_decisions=(cp_test,))).state, _eval(_base_snapshot(changed_files=del_test, control_plane_decisions=(cp_test,), owner_changes_requested=True)).reasons), (("test_integrity_guard_triggered",), "success", ("test_integrity_guard_triggered",)))

        blk_two = _blocked_cr(42, SHA_A, ({"finding_id": FID_A, "severity": "P2", "file": "src/app.py", "line": 10, "title": "Handle retry timeout"}, {"finding_id": FID_B, "severity": "P2", "file": "src/app.py", "line": 20, "title": "Validate input length"}))
        blk_kw = {"check_runs": (_pass_cr(SHA_A, name="ci / pytest", app_slug="github-actions", run_id=100), blk_two, _pass_cr(SHA_A, name="code-mower/audit/claude", run_id=102)), "labels": ("builder:antigravity", "needs-codex-audit", "needs-claude-audit", "codex-audit-blocked")}
        # Fresh post-base-change audit run (10:15Z) with base change at 10:10:00Z (epoch 1798625400):
        # earlier and same-second decisions fail closed; strictly later whole second passes.
        bc_ts = 1798625400.0
        fresh_blk = {**blk_two, "started_at": "2026-12-30T10:15:00Z", "completed_at": "2026-12-30T10:15:00Z"}
        fresh_blk_kw = {**blk_kw, "check_runs": (_pass_cr(SHA_A, name="ci / pytest", app_slug="github-actions", run_id=100), fresh_blk, _pass_cr(SHA_A, name="code-mower/audit/claude", run_id=102)), "latest_base_change_at": "2026-12-30T10:10:00Z"}
        self.assertEqual((
            _eval(_base_snapshot(**blk_kw)).reasons, _eval(_base_snapshot(**blk_kw, control_plane_decisions=(cp_w1,))).reasons,
            _eval(_base_snapshot(**blk_kw, control_plane_decisions=({**cp_w12, "head_sha": SHA_B},))).reasons,
            _eval(_base_snapshot(**blk_kw, control_plane_decisions=(cp_w12,))).state,
            _eval(_base_snapshot(**blk_kw, control_plane_decisions=(cp_w12,), owner_changes_requested=True)).reasons,
            _eval(_base_snapshot(**fresh_blk_kw, control_plane_decisions=({**cp_w12, "created_at": bc_ts - 1.0},))).reasons,
            _eval(_base_snapshot(**fresh_blk_kw, control_plane_decisions=({**cp_w12, "created_at": bc_ts + 0.5},))).reasons,
            _eval(_base_snapshot(**fresh_blk_kw, control_plane_decisions=({**cp_w12, "created_at": bc_ts + 1.0},))).state,
            _eval(_base_snapshot(changed_files=prot_files, owner_logins=("repo-owner",), control_plane_decisions=({**cp_prot, "actor": "non-owner"},))).reasons,
            _eval(_base_snapshot(changed_files=prot_files, owner_logins=("repo-owner",), control_plane_decisions=({**cp_prot, "actor": "repo-owner"},))).state,
            _eval(_base_snapshot(changed_files=prot_files, owner_logins=("repo-owner",), decision_authorities=("override-only",), decision_authorities_override=True, control_plane_decisions=({**cp_prot, "actor": "repo-owner"},))).reasons,
            _eval(_base_snapshot(changed_files=prot_files, labels=("builder:human", "needs-codex-audit"), author="octocat", control_plane_decisions=({**cp_prot, "actor": "octocat"},))).reasons,
        ), (("audit_blocked",), ("audit_blocked",), ("audit_blocked",), "success", ("audit_blocked",), ("audit_blocked",), ("audit_blocked",), "success", ("protected_path_owner_approval_required",), "success", ("protected_path_owner_approval_required",), ("protected_path_owner_approval_required",)))

    def test_http_post_internal_decisions_reconciles_gate_status_e2e(self) -> None:
        blk = _blocked_cr(42, SHA_A, ({"finding_id": FID_A, "severity": "P2", "file": "src/app.py", "line": 12, "title": "Handle timeout"},))
        state: dict[str, Any] = {
            "head_sha": SHA_A, "labels": ["builder:antigravity", "needs-codex-audit", "needs-claude-audit", "codex-audit-blocked"],
            "files": [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 3, "deletions": 1}],
            "check_runs": [_pass_cr(SHA_A, name="ci / pytest", app_slug="github-actions", run_id=100), blk, _pass_cr(SHA_A, name="code-mower/audit/claude", run_id=102)],
            "statuses": [], "published": [],
        }
        with GateStateStore(":memory:") as store:
            rec = self._make_fake_reconciler(state=state, store=None)
            port = self._start_server(rec, store, gate_s2s_secret=S2S_FIXTURE)
            initial = rec.reconcile_pr(REPO, 42)
            assert initial.verdict is not None
            self.assertEqual((initial.verdict.state, initial.verdict.reasons), ("failure", ("audit_blocked",)))

            st1, body1 = self._post(port, {"repo": REPO, "pr_number": 42, "head_sha": SHA_A, "actor": "repo-owner", "waives": [FID_A], "note": "Acceptable risk"})
            self.assertEqual((st1, body1, state["published"][-1]["state"]), (200, {"ok": True, "repo": REPO, "pr_number": 42, "head_sha": SHA_A, "resolves": [], "waives": [FID_A]}, "pending"))
            self.assertIn("protected path", state["published"][-1]["description"])

            st2, body2 = self._post(port, {"repo": REPO, "pr_number": 42, "head_sha": SHA_A, "actor": "repo-owner", "resolves": ["protected_path"]})
            self.assertEqual((st2, body2, state["published"][-1]["state"]), (200, {"ok": True, "repo": REPO, "pr_number": 42, "head_sha": SHA_A, "resolves": ["protected_path"], "waives": []}, "success"))

            state.update({"head_sha": SHA_B, "statuses": [], "labels": ["builder:antigravity", "needs-codex-audit", "needs-claude-audit"], "check_runs": [_pass_cr(SHA_B, name="ci / pytest", app_slug="github-actions", run_id=200), _pass_cr(SHA_B, name="code-mower/audit/codex", run_id=201), _pass_cr(SHA_B, name="code-mower/audit/claude", run_id=202)]})
            after_push = rec.reconcile_pr(REPO, 42)
            assert after_push.verdict is not None
            self.assertEqual((after_push.verdict.state, after_push.verdict.reasons), ("pending", ("protected_path_owner_approval_required",)))

            captured: dict[str, Any] = {}
            fake_srv = mock.Mock(server_address=("127.0.0.1", 8080))
            fake_srv.serve_forever.side_effect = KeyboardInterrupt
            with mock.patch.object(cli, "create_webhook_http_server", side_effect=lambda *a, **kw: captured.update(kw) or fake_srv):
                rc = cli.main(["serve", "--webhook-secret", "whsec"], env={"CODE_MOWER_GATE_S2S_SECRET": S2S_FIXTURE}, reconciler=rec)
            self.assertEqual((rc, captured.get("gate_s2s_secret")), (0, S2S_FIXTURE))


if __name__ == "__main__":
    unittest.main()
