"""Unit tests for Wave 2 PR-G1: policy auto-read, SQLite caching, and push invalidation (Ref #1420)."""
from __future__ import annotations

import base64, json, socket, unittest  # noqa: E401
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from http.client import HTTPConnection
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

from code_mower.github_app import (DB_FREE_POST_BOUNDED_STATUS_ADDENDUM, DB_FREE_PR_OPS_ADDENDUM, FORBIDDEN_PERMISSIONS, GATE_STATUS_CONTEXT, PROFILE_ACTIVE, PROFILE_ACTIVE_PR_OPS, PROFILE_SHADOW, GitHubAPIError, GitHubAppAuthError, GitHubAppClient, InstallationPermissionError, InstallationTokenProvider, PermissionProfileError, RawHttpResponse, Reconciler, ReconciliationCheckpoint, cli as github_app_cli, compute_webhook_signature, parse_webhook_event, policy_parity, validate_granted_permissions)
from code_mower.github_app.state_store import GateStateStore, GateStateStoreError
from tests.test_github_app import WEBHOOK_HMAC_FIXTURE, FakeGitHubServer, _dummy_signer, _json_response, _make_config, _token_response

REPO, SHA_A, BLOB_1, BLOB_2 = "acme/widget", "a" * 40, "1" * 40, "2" * 40
POLICY_V2_A = "version: 2\npreset: team\nblocking:\n  severities: [P0, P1, P2]\n  p2_round_limit: 4\nlanes: [codex, claude]\ngate_publisher: cloud_app\nprotected_paths:\n  - .github/workflows/\n  - security/\n"
POLICY_V2_B = "version: 2\npreset: team\nblocking:\n  severities: [P0, P1, P2]\n  p2_round_limit: 2\nlanes: [codex, claude]\ngate_publisher: cloud_app\nprotected_paths:\n  - .github/workflows/\n"
POLICY_V2_C = "version: 2\npreset: team\nblocking:\n  severities: [P0, P1, P2]\n  p2_round_limit: 5\nlanes: [codex, claude]\ngate_publisher: cloud_app\n"
POLICY_V1 = "version: 1\nowner_surface:\n  owner_login: repo-owner\naudit:\n  p2_round_limit: 5\ngate:\n  publisher: cloud_app\n"

class _AutoReadServer(FakeGitHubServer):
    def __init__(self, *, profile_name: str = "active_pr_ops") -> None:
        super().__init__(profile_name=profile_name, allow_actions_read=True)
        self.files_by_key: dict[tuple[str, str, str], tuple[int, Any]] = {}; self.content_calls: list[tuple[str, str]] = []; self.token_requests: list[dict[str, Any]] = []; self.force_grant_contents: str | None = None; self.on_content_fetch: Any = None  # noqa: E702
    def auth_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        req = json.loads(body.decode("utf-8")) if body else {}; self.token_requests.append(req)  # noqa: E702
        perms = dict(self.profile.required_permissions) | ({"actions": "read"} if self.allow_actions_read else {})
        if self.force_grant_contents: perms["contents"] = self.force_grant_contents  # noqa: E701
        elif (req.get("permissions") or {}).get("contents") == "read": perms["contents"] = "read"  # noqa: E701
        return _token_response(expires_at=datetime.fromtimestamp(self.clock() + 3600, tz=timezone.utc), permissions=perms)
    def set_policy_file(self, repo: str, rel_path: str, ref: str, text: str, *, sha: str = BLOB_1, file_type: str = "file", status: int = 200, size: int | None = None) -> None:
        raw = text.encode("utf-8"); self.files_by_key[(repo.lower(), rel_path, ref)] = (status, {"type": file_type, "path": rel_path, "encoding": "base64", "sha": sha, "size": len(raw) if size is None else size, "content": base64.b64encode(raw).decode("ascii")})  # noqa: E702
    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        base, _, query = url.split("https://api.github.com", 1)[1].partition("?"); parts = base.strip("/").split("/"); slug, tail = f"{parts[1]}/{parts[2]}".lower(), parts[3:]  # noqa: E702
        if method == "GET" and len(tail) >= 2 and tail[0] == "contents":
            rel_path, ref = "/".join(tail[1:]), parse_qs(query).get("ref", [""])[0]; self.content_calls.append((rel_path, ref))  # noqa: E702
            if callable(self.on_content_fetch): self.on_content_fetch(rel_path, ref)  # noqa: E701
            entry = self.files_by_key.get((slug, rel_path, ref)); return _json_response(404, {"message": "Not Found"}) if entry is None else _json_response(entry[0], entry[1])  # noqa: E702
        return super().api_transport(method, url, headers, body, timeout)

def _push_headers(body: bytes, delivery_id: str) -> dict[str, str]: return {"X-GitHub-Event": "push", "X-GitHub-Delivery": delivery_id, "X-Hub-Signature-256": compute_webhook_signature(body, WEBHOOK_HMAC_FIXTURE)}  # noqa: E701
def _make_client(server: _AutoReadServer, *, profile_name: str = "active_pr_ops", allow_cfg: bool | None = True, allow_auto: bool | None = None, allow_private: bool | None = True, allow_contents: bool | None = None, default_branches: dict[str, str] | None = None) -> GitHubAppClient:
    cfg = _make_config(profile_name=profile_name, repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
    if (bool(allow_private) if allow_contents is None else allow_contents) and profile_name == "active_pr_ops": cfg = replace(cfg, allow_contents_read=True)  # noqa: E701
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock), transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=allow_cfg, allow_policy_auto_read=allow_auto, allow_private_policy_read=allow_private, repo_default_branches=default_branches)

class PolicyAutoReadTests(unittest.TestCase):
    def test_profiles_and_bounded_policy_file_read(self) -> None:
        self.assertEqual((DB_FREE_POST_BOUNDED_STATUS_ADDENDUM["contents_permission"], DB_FREE_PR_OPS_ADDENDUM["contents_permission"], "contents" in FORBIDDEN_PERMISSIONS), ("none", "none", True))
        for frozen in (PROFILE_SHADOW, PROFILE_ACTIVE):
            self.assertRaises(PermissionProfileError, frozen.token_request_permissions, allow_contents_read=True)
            self.assertFalse(validate_granted_permissions(frozen, {**frozen.required_permissions, "contents": "read"}, allow_contents_read=True).valid)
            self.assertRaises(GitHubAppAuthError, replace, _make_config(profile_name=frozen.name, repos=(REPO,), app_slug="code-mower-app"), allow_contents_read=True)
        base, server = dict(PROFILE_ACTIVE_PR_OPS.required_permissions), _AutoReadServer()
        self.assertEqual(("contents" in PROFILE_ACTIVE_PR_OPS.token_request_permissions(), PROFILE_ACTIVE_PR_OPS.token_request_permissions(allow_contents_read=True)["contents"], validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": "read"}).valid, validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": "read"}, allow_contents_read=True).valid, validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, base, allow_contents_read=True).valid, any(validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": over}, allow_contents_read=True).valid for over in ("write", "admin"))), (False, "read", False, True, True, False))
        base_cfg = _make_config(profile_name="active_pr_ops", repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
        tok_ok = InstallationTokenProvider(replace(base_cfg, allow_contents_read=True), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock).get_token(repo=REPO)
        self.assertEqual((server.token_requests[-1]["permissions"]["contents"], tok_ok.permissions["contents"]), ("read", "read"))
        server.force_grant_contents = "read"; self.assertRaises(InstallationPermissionError, InstallationTokenProvider(base_cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock).get_token, repo=REPO); server.force_grant_contents = None  # noqa: E702
        for bad_kw in (dict(profile_name="shadow", allow_private=True), dict(profile_name="active", allow_private=True), dict(allow_cfg=False, allow_private=True), dict(allow_private=True, allow_contents=False)): self.assertRaises(PermissionProfileError, _make_client, server, **bad_kw)  # noqa: E701
        cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        server.set_pr(REPO, 7, head_sha=SHA_A, labels=("builder:antigravity",), repo_private=True); cli.get_pull_request(REPO, 7)  # noqa: E702
        for bad_path in ("/repos/acme/widget/contents/README.md?ref=main", "/repos/acme/widget/contents/code-mower.yml?ref=main", "/repos/acme/widget/contents/.code-mower/other.yml?ref=main", "/repos/acme/widget/contents/.code-mower/../code-mower.yml?ref=main", "/repos/acme/widget/contents/.code-mower/policy.yml?ref=feat/evil", f"/repos/acme/widget/contents/.code-mower/policy.yml?ref={SHA_A}", "/repos/acme/widget/contents/.code-mower/policy.yml?ref=main&extra=1", "/repos/acme/widget/readme", "/repos/acme/widget/license", "/repos/acme/widget/git/refs/heads/main", "/repos/acme/widget/branches/main"): self.assertRaises(PermissionProfileError, cli.request, "GET", bad_path)  # noqa: E701
        self.assertEqual((cli.get_default_branch_policy_text(REPO, "main", repo_private=True), server.content_calls), (None, [(".code-mower/policy.yml", "main")]))
        server.set_policy_file(REPO, "code-mower.yml", "main", POLICY_V1, sha=BLOB_2); self.assertIsNone(cli.get_default_branch_policy_text(REPO, "main", repo_private=True))  # noqa: E702
        self.assertEqual(policy_parity.parse_repo_policy_text(POLICY_V1).policy_error, "repo_policy_invalid")
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1); self.assertEqual(cli.get_default_branch_policy_text(REPO, "main", repo_private=True), (POLICY_V2_A, ".code-mower/policy.yml", BLOB_1))  # noqa: E702
        for kw, mb, pat in ((dict(file_type="symlink"), 4096, "invalid or oversized"), (dict(text="x" * 200, size=200), 100, "invalid or oversized"), (dict(sha="not-a-sha"), 4096, "invalid blob sha")):
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", kw.pop("text", POLICY_V2_A), **kw); self.assertRaisesRegex(ValueError, pat, cli.get_default_branch_policy_text, REPO, "main", max_bytes=mb, repo_private=True)  # noqa: E702
        server.files_by_key[(REPO, ".code-mower/policy.yml", "main")] = (403, {"message": "Forbidden"})
        with self.assertRaises(GitHubAPIError) as err_ctx: cli.get_default_branch_policy_text(REPO, "main", repo_private=True)  # noqa: E701
        self.assertEqual((err_ctx.exception.status, cli.token_provider.is_halted), (403, False))

    def test_sqlite_cache_ttl_corrupt_eviction_privacy_and_race_guards(self) -> None:
        server = _AutoReadServer(); server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)  # noqa: E702
        cli, ckpt = _make_client(server, allow_private=True, default_branches={REPO: "main"}), ReconciliationCheckpoint()
        main_actor, proj_v2c = f"github_api_auto_read:{Reconciler._branch_tag('main')}", policy_parity.export_repo_policy_projection(POLICY_V2_C)
        with GateStateStore(":memory:", clock=server.clock) as store:
            rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, checkpoint=ckpt, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=60.0)
            self.assertEqual(rec._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec.get_repo_policy(REPO)), GATE_STATUS_CONTEXT)
            pol1 = rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True); assert pol1 is not None and pol1.policy_error is None  # noqa: E702
            self.assertEqual((pol1.p2_round_limit, "security/" in pol1.protected_paths, len(server.content_calls), store.get_repo_policy(REPO)["updated_by"]), (4, True, 1, main_actor))
            rec_off, cli_pub = Reconciler(_make_client(server, allow_cfg=False, allow_auto=False, allow_private=False), clock=server.clock, state_store=store), _make_client(server, allow_auto=True, allow_private=False, default_branches={REPO: "main"})
            cli_pub._record_repo_meta(REPO, {"default_branch": "main", "private": False}); rec_pub = Reconciler(cli_pub, clock=server.clock, state_store=store)  # noqa: E702
            self.assertEqual((rec_off._resolve_repo_policy(REPO, default_branch="main"), rec_pub._resolve_repo_policy(REPO, default_branch="main", repo_private=False).p2_round_limit), (None, 4))
            cli_pub._record_repo_meta(REPO, {"default_branch": "main", "private": True})
            self.assertEqual((rec_pub._resolve_repo_policy(REPO, default_branch="main", repo_private=True).policy_error, rec_pub.get_repo_policy(REPO), Reconciler(cli_pub, clock=server.clock, state_store=store)._resolve_repo_policy(REPO, default_branch="main", repo_private=True).policy_error), ("repo_policy_private_config_required", None, "repo_policy_private_config_required"))
            pinned_v2c = policy_parity.parse_repo_policy_text(POLICY_V2_C); rec_pinned = Reconciler(cli_pub, clock=server.clock, state_store=store, repo_policies={REPO: pinned_v2c}); rec_pinned.set_repo_policy(REPO, pol1)  # noqa: E702
            rec2 = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, policy_auto_read_ttl_seconds=60.0); rec2.attach_state_store(store)  # noqa: E702
            self.assertEqual((rec_pinned.get_repo_policy(REPO), rec_pinned._resolve_repo_policy(REPO, default_branch="main", repo_private=True), rec2._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, len(server.content_calls)), (pinned_v2c, pinned_v2c, 4, 1))
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_B, sha=BLOB_2); server.clock.sleep(60.0)  # noqa: E702
            self.assertEqual((rec2.get_repo_policy(REPO).p2_round_limit, rec2._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit), (4, 2))
            br_a, br_b = "release/" + "a" * 120 + "-1", "release/" + "a" * 120 + "-2"
            server.set_policy_file(REPO, ".code-mower/policy.yml", br_a, POLICY_V2_A, sha=BLOB_1); server.set_policy_file(REPO, ".code-mower/policy.yml", br_b, POLICY_V2_B, sha=BLOB_2)  # noqa: E702
            cli._record_repo_meta(REPO, {"default_branch": br_a, "private": True}); self.assertEqual(rec._resolve_repo_policy(REPO, default_branch=br_a, repo_private=True).p2_round_limit, 4)  # noqa: E702
            cli._record_repo_meta(REPO, {"default_branch": br_b, "private": True}); self.assertEqual(Reconciler(cli, clock=server.clock, state_store=store)._resolve_repo_policy(REPO, default_branch=br_b, repo_private=True).p2_round_limit, 2)  # noqa: E702
            rec.invalidate_repo_policy(REPO); server.on_content_fetch = lambda _rel, _ref: (rec._repo_policies.__setitem__(REPO, pol1), rec._policy_branches.__setitem__(REPO, rec._branch_tag(br_a)), rec._policy_cached_at.__setitem__(REPO, server.clock()))  # noqa: E702
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch=br_b, repo_private=True).policy_error, "repo_policy_invalidated")
            server.on_content_fetch = None; rec.invalidate_repo_policy(REPO); self.assertEqual(Reconciler(cli, clock=server.clock, state_store=store)._resolve_repo_policy(REPO, default_branch=br_b, repo_private=True).p2_round_limit, 2)  # noqa: E702
            for purge_first in (True, False):
                store._conn_or_raise().execute("UPDATE repo_policies SET policy_json='{\"bad\":true}' WHERE repo=?", (REPO,))
                if purge_first: self.assertEqual((store.purge_corrupt_auto_read_policies(), store.list_repo_policies()), (1, {}))  # noqa: E701
                self.assertEqual(Reconciler(cli, clock=server.clock, state_store=store)._resolve_repo_policy(REPO, default_branch=br_b, repo_private=True).p2_round_limit, 2)
            cli._record_repo_meta(REPO, {"default_branch": "main", "private": True}); rec.invalidate_repo_policy(REPO); self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, 2)  # noqa: E702
            for lookalike in ("github-api-auto-read:pinned", "GITHUB_API_AUTO_READ:pinned"):
                store.upsert_repo_policy(REPO, proj_v2c, updated_by=lookalike)
                self.assertEqual((store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_V2_A), updated_by=main_actor, preserve_pinned=True)["updated_by"], store.delete_repo_policy(REPO, auto_read_only=True), store.get_repo_policy(REPO)["updated_by"]), (lookalike, False, lookalike))
            store.upsert_repo_policy(REPO, proj_v2c, updated_by="policy-sync")
            self.assertEqual((store.delete_repo_policy(REPO, auto_read_only=True), store.get_repo_policy(REPO)["updated_by"], rec.invalidate_repo_policy(REPO, auto_read_only=True), rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit), (False, "policy-sync", False, 5))
            cli.set_cached_etag(etag_key := f"/repos/{REPO}/pulls?state=open", 'W/"e1"'); ckpt.etags[etag_key], rec._pr_poll_freshness[f"{REPO}#1"] = 'W/"e1"', (SHA_A, "2026-12-21T00:00:00Z", "published", 10.0)  # noqa: E702
            rec.invalidate_repo_policy(REPO); self.assertEqual((store.get_repo_policy(REPO), cli.get_cached_etag(etag_key), etag_key in ckpt.etags, rec._pr_poll_freshness[f"{REPO}#1"][2]), (None, None, False, "error"))  # noqa: E702
            calls = [0]
            def _race(_rel: str, _ref: str) -> None:
                calls[0] += 1
                if calls[0] == 1: server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1); rec.invalidate_repo_policy(REPO)  # noqa: E701,E702
            server.on_content_fetch = _race; self.assertEqual((rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, calls[0]), (4, 2))  # noqa: E702
            server.on_content_fetch = lambda _rel, _ref: rec.invalidate_repo_policy(REPO); rec.invalidate_repo_policy(REPO); self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).policy_error, "repo_policy_invalidated")  # noqa: E702
            server.on_content_fetch = lambda _rel, _ref: store.upsert_repo_policy(REPO, proj_v2c, updated_by="policy-sync"); rec.invalidate_repo_policy(REPO); self.assertEqual((rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, store.get_repo_policy(REPO)["updated_by"]), (5, "policy-sync"))  # noqa: E702
            server.on_content_fetch = None; rec.invalidate_repo_policy(REPO); self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, 4)  # noqa: E702
            server.set_pr(REPO, 7, head_sha=SHA_A, labels=("builder:antigravity",), repo_private=True); pr_ops_seen: list[bool] = []  # noqa: E702
            def _pr_ops_inv(*_a: Any, **_kw: Any) -> None:
                pr_ops_seen.append(f"{REPO}#7" in rec._pr_poll_freshness)
                if len(pr_ops_seen) == 1: server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_B, sha=BLOB_2); rec.invalidate_repo_policy(REPO)  # noqa: E701,E702
            with mock.patch.object(rec, "_reconcile_active_pr_ops", side_effect=_pr_ops_inv): rec.reconcile_pr(REPO, 7)  # noqa: E701
            self.assertEqual((pr_ops_seen, rec.get_repo_policy(REPO).p2_round_limit), ([False, False], 2))
            with mock.patch.object(store, "delete_repo_policy", side_effect=GateStateStoreError("busy")):
                self.assertRaises(GateStateStoreError, rec.invalidate_repo_policy, REPO, auto_read_only=True)
                self.assertEqual((REPO in rec._repo_policies, rec.get_repo_policy(REPO), rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).policy_error), (False, None, "repo_policy_invalid"))

    def test_push_webhook_invalidation_and_cli_wiring(self) -> None:
        server = _AutoReadServer(); server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)  # noqa: E702
        cli, base_repo = _make_client(server, allow_private=True, default_branches={REPO: "main"}), {"id": 101, "full_name": REPO, "default_branch": "main"}
        with GateStateStore(":memory:", clock=server.clock) as store:
            rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store)
            send = lambda d, p: rec.handle_webhook(_push_headers(b := json.dumps(p).encode(), d), b)  # noqa: E731
            pl = lambda c, r="refs/heads/main", rp=base_repo, **kw: {"ref": r, "repository": rp, "commits": c, **kw}  # noqa: E731
            clean, pol_add = [{"added": [], "modified": ["src/app.py"], "removed": []}], [{"added": [".code-mower/policy.yml"], "modified": [], "removed": []}]
            proj = policy_parity.export_repo_policy_projection(POLICY_V2_C); store.upsert_repo_policy(REPO, proj, updated_by="policy-sync"); rec.set_repo_policy(REPO, policy_parity.parse_repo_policy_projection(proj))  # noqa: E702
            self.assertEqual((send("d-pin", pl(pol_add)).status, store.get_repo_policy(REPO) is not None), ("ignored_non_policy_push", True))
            rec.invalidate_repo_policy(REPO); rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)  # noqa: E702
            self.assertEqual((send("d-1", pl(pol_add, "refs/heads/feat/x")).status, send("d-2", pl(clean)).status, send("d-v1", pl([{"added": [], "modified": [], "removed": ["code-mower.yml"]}])).status, send("d-3", pl(pol_add, rp={"id": 202, "full_name": "other/repo", "default_branch": "main"})).status), ("ignored_non_policy_push", "ignored_non_policy_push", "ignored_non_policy_push", "repository_not_allowed"))
            payloads = [("d-4", pl(pol_add)), ("d-5", pl([{"added": [], "modified": [], "removed": [".code-mower/policy.yml"]}])), ("d-6", pl([{"modified": ["src/app.py"]}])), ("d-7", pl(clean, forced=True)), ("d-8", pl([])), ("d-9", pl(clean * 20)), ("d-10", pl(clean, truncated=True))]
            for delivery_id, payload in payloads:
                rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True); self.assertEqual((send(delivery_id, payload).status, store.get_repo_policy(REPO)), ("policy_invalidated", None), delivery_id)  # noqa: E702
            parsed = parse_webhook_event(_push_headers(b := json.dumps(payloads[0][1]).encode(), "d-parse"), b, secret=WEBHOOK_HMAC_FIXTURE)
            self.assertEqual((send("d-4", payloads[0][1]).status, parsed.push_ref, parsed.default_branch, parsed.push_touches_policy), ("duplicate_delivery", "refs/heads/main", "main", True))
            store.close(); raw_fail = json.dumps(payloads[0][1]).encode("utf-8")  # noqa: E702
            with mock.patch.object(github_app_cli.ThreadingHTTPServer, "server_bind"), mock.patch.object(github_app_cli.ThreadingHTTPServer, "server_activate"), github_app_cli.create_webhook_http_server(rec, port=0) as http_srv:
                c_sock, s_sock = socket.socketpair()
                with c_sock, s_sock, closing(HTTPConnection("localhost")) as conn:
                    c_sock.settimeout(3); conn.sock = c_sock; conn.request("POST", "/webhook", raw_fail, _push_headers(raw_fail, "d-retryable")); http_srv.finish_request(s_sock, ("127.0.0.1", 0)); resp = conn.getresponse()  # noqa: E702
                    self.assertEqual((resp.status, json.loads(resp.read())["error"]), (503, "state_store_unavailable"))
            self.assertFalse(rec.deduplicator.check_and_record("d-retryable"))
        base_env = {github_app_cli.ENV_APP_ID: "123", github_app_cli.ENV_INSTALLATION_ID: "456", github_app_cli.ENV_APP_SLUG: "test-app", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem", github_app_cli.ENV_REPO_ALLOWLIST: REPO, github_app_cli.ENV_PROFILE: "active_pr_ops"}
        with GateStateStore(":memory:") as store:
            args = github_app_cli.build_parser().parse_args(["serve", "--allow-policy-auto-read"])
            rec, rec_env, rec_act = github_app_cli._build_reconciler_from_args(args, env=base_env, webhook_secret="s", state_store=store), github_app_cli._build_reconciler_from_args(github_app_cli.build_parser().parse_args(["reconcile", "--once"]), env=base_env | {github_app_cli.ENV_ALLOW_POLICY_AUTO_READ: "true"}), github_app_cli._build_reconciler_from_args(args, env=base_env | {github_app_cli.ENV_PROFILE: "active"}, webhook_secret="s")
            self.assertEqual((rec.client.allow_single_file_config_read, rec.client.allow_policy_auto_read, rec.client.allow_private_policy_read, rec.client.token_provider.config.allow_contents_read, rec.state_store is store, rec_env.client.allow_single_file_config_read, rec_env.client.allow_policy_auto_read, rec_env.client.allow_private_policy_read, rec_act.client.allow_policy_auto_read, rec_act.client.allow_private_policy_read, rec_act.client.token_provider.config.allow_contents_read), (True, True, True, True, True, True, True, True, True, False, False))

if __name__ == "__main__": unittest.main()  # noqa: E701
