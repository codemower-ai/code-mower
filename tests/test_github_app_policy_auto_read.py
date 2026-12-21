"""Unit tests for Wave 2 PR-G1: policy auto-read, SQLite caching, and push invalidation (Ref #1420)."""
from __future__ import annotations

import base64, json, socket, unittest  # noqa: E401
from contextlib import closing
from http.client import HTTPConnection
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

from code_mower.github_app import (DB_FREE_POST_BOUNDED_STATUS_ADDENDUM, DB_FREE_PR_OPS_ADDENDUM, FORBIDDEN_PERMISSIONS, GATE_STATUS_CONTEXT, PROFILE_ACTIVE, PROFILE_ACTIVE_PR_OPS, PROFILE_SHADOW, GitHubAPIError, GitHubAppClient, InstallationTokenProvider, PermissionProfileError, RawHttpResponse, Reconciler, ReconciliationCheckpoint, cli as github_app_cli, compute_webhook_signature, parse_webhook_event, policy_parity, validate_granted_permissions)
from code_mower.github_app.state_store import GateStateStore, GateStateStoreError
from tests.test_github_app import WEBHOOK_HMAC_FIXTURE, FakeGitHubServer, _dummy_signer, _json_response, _make_config

REPO, SHA_A, BLOB_1, BLOB_2 = "acme/widget", "a" * 40, "1" * 40, "2" * 40
POLICY_V2_A = "version: 2\npreset: team\nblocking:\n  severities: [P0, P1, P2]\n  p2_round_limit: 4\nlanes: [codex, claude]\ngate_publisher: cloud_app\nprotected_paths:\n  - .github/workflows/\n  - security/\n"
POLICY_V2_B = "version: 2\npreset: team\nblocking:\n  severities: [P0, P1, P2]\n  p2_round_limit: 2\nlanes: [codex, claude]\ngate_publisher: cloud_app\nprotected_paths:\n  - .github/workflows/\n"
POLICY_V1 = "version: 1\nowner_surface:\n  owner_login: repo-owner\naudit:\n  p2_round_limit: 5\ngate:\n  publisher: cloud_app\n"


class _AutoReadServer(FakeGitHubServer):
    def __init__(self, *, profile_name: str = "active_pr_ops") -> None:
        super().__init__(profile_name=profile_name, allow_actions_read=True)
        self.files_by_key: dict[tuple[str, str, str], tuple[int, Any]] = {}
        self.content_calls: list[tuple[str, str]] = []
        self.on_content_fetch: Any = None

    def set_policy_file(self, repo: str, rel_path: str, ref: str, text: str, *, sha: str = BLOB_1, file_type: str = "file", status: int = 200, size: int | None = None) -> None:
        raw = text.encode("utf-8")
        self.files_by_key[(repo.lower(), rel_path, ref)] = (status, {"type": file_type, "path": rel_path, "encoding": "base64", "sha": sha, "size": len(raw) if size is None else size, "content": base64.b64encode(raw).decode("ascii")})

    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        base, _, query = url.split("https://api.github.com", 1)[1].partition("?")
        parts = base.strip("/").split("/")
        slug, tail = f"{parts[1]}/{parts[2]}".lower(), parts[3:]
        if method == "GET" and len(tail) >= 2 and tail[0] == "contents":
            rel_path, ref = "/".join(tail[1:]), parse_qs(query).get("ref", [""])[0]
            self.content_calls.append((rel_path, ref))
            if callable(self.on_content_fetch):
                self.on_content_fetch(rel_path, ref)
            entry = self.files_by_key.get((slug, rel_path, ref))
            return _json_response(404, {"message": "Not Found"}) if entry is None else _json_response(entry[0], entry[1])
        return super().api_transport(method, url, headers, body, timeout)


def _push_headers(body: bytes, delivery_id: str) -> dict[str, str]:
    return {"X-GitHub-Event": "push", "X-GitHub-Delivery": delivery_id, "X-Hub-Signature-256": compute_webhook_signature(body, WEBHOOK_HMAC_FIXTURE)}


def _make_client(server: _AutoReadServer, *, profile_name: str = "active_pr_ops", allow_cfg: bool | None = True, allow_private: bool | None = True, default_branches: dict[str, str] | None = None) -> GitHubAppClient:
    prov = InstallationTokenProvider(_make_config(profile_name=profile_name, repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
    return GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=allow_cfg, allow_private_policy_read=allow_private, repo_default_branches=default_branches)


class PolicyAutoReadTests(unittest.TestCase):
    def test_profiles_keep_v1_frozen_and_opt_in_contents_read_only_on_active_pr_ops(self) -> None:
        self.assertEqual((DB_FREE_POST_BOUNDED_STATUS_ADDENDUM["contents_permission"], DB_FREE_PR_OPS_ADDENDUM["contents_permission"], "contents" in FORBIDDEN_PERMISSIONS), ("none", "none", True))
        for frozen in (PROFILE_SHADOW, PROFILE_ACTIVE):
            self.assertRaises(PermissionProfileError, frozen.token_request_permissions, allow_contents_read=True)
            self.assertFalse(validate_granted_permissions(frozen, {**frozen.required_permissions, "contents": "read"}, allow_contents_read=True).valid)
        base = dict(PROFILE_ACTIVE_PR_OPS.required_permissions)
        self.assertEqual(("contents" in PROFILE_ACTIVE_PR_OPS.token_request_permissions(), PROFILE_ACTIVE_PR_OPS.token_request_permissions(allow_contents_read=True)["contents"]), (False, "read"))
        self.assertEqual((validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": "read"}).valid, validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": "read"}, allow_contents_read=True).valid, validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, base, allow_contents_read=True).valid), (False, True, True))
        self.assertFalse(any(validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": over}, allow_contents_read=True).valid for over in ("write", "admin")))

    def test_bounded_policy_file_read_precedence_fallback_private_and_validation(self) -> None:
        server = _AutoReadServer()
        for bad_prof in ("shadow", "active"):
            self.assertRaises(PermissionProfileError, _make_client, server, profile_name=bad_prof, allow_private=True)
        self.assertRaises(PermissionProfileError, _make_client, server, allow_cfg=False, allow_private=True)
        cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        server.set_pr(REPO, 7, head_sha=SHA_A, labels=("builder:antigravity",), repo_private=True); cli.get_pull_request(REPO, 7)  # noqa: E702
        for bad_path in ("/repos/acme/widget/contents/README.md?ref=main", "/repos/acme/widget/contents/.code-mower/other.yml?ref=main", "/repos/acme/widget/contents/.code-mower/../code-mower.yml?ref=main", "/repos/acme/widget/contents/.code-mower/policy.yml?ref=feat/evil", f"/repos/acme/widget/contents/.code-mower/policy.yml?ref={SHA_A}", "/repos/acme/widget/contents/.code-mower/policy.yml?ref=main&extra=1"):
            self.assertRaises(PermissionProfileError, cli.request, "GET", bad_path)
        self.assertEqual((cli.get_default_branch_policy_text(REPO, "main", repo_private=True), server.content_calls), (None, [(".code-mower/policy.yml", "main"), ("code-mower.yml", "main")]))
        server.set_policy_file(REPO, "code-mower.yml", "main", POLICY_V1, sha=BLOB_2)
        self.assertEqual(cli.get_default_branch_policy_text(REPO, "main", repo_private=True), (POLICY_V1, "code-mower.yml", BLOB_2))
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)
        self.assertEqual(cli.get_default_branch_policy_text(REPO, "main", repo_private=True), (POLICY_V2_A, ".code-mower/policy.yml", BLOB_1))
        for kw in (dict(file_type="symlink"), dict(text="x" * 200, size=200), dict(sha="not-a-sha")):
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", kw.pop("text", POLICY_V2_A), **kw)
            self.assertRaises(ValueError, cli.get_default_branch_policy_text, REPO, "main", max_bytes=100, repo_private=True)
        server.files_by_key[(REPO, ".code-mower/policy.yml", "main")] = (403, {"message": "Forbidden"})
        with self.assertRaises(GitHubAPIError) as err_ctx:
            cli.get_default_branch_policy_text(REPO, "main", repo_private=True)
        self.assertEqual((err_ctx.exception.status, cli.token_provider.is_halted), (403, False))

    def test_sqlite_cache_invalidation_branch_change_race_and_dirty_store_guard(self) -> None:
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)
        cli, ckpt = _make_client(server, allow_private=True, default_branches={REPO: "main"}), ReconciliationCheckpoint()
        with GateStateStore(":memory:", clock=server.clock) as store:
            rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, checkpoint=ckpt, clock=server.clock, state_store=store)
            self.assertIsNone(rec._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec.get_repo_policy(REPO)))
            pol1 = rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert pol1 is not None and pol1.policy_error is None
            self.assertEqual((pol1.p2_round_limit, "security/" in pol1.protected_paths, len(server.content_calls), rec._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec.get_repo_policy(REPO)), store.get_repo_policy(REPO)["updated_by"]), (4, True, 1, GATE_STATUS_CONTEXT, "github_api_auto_read:main"))
            self.assertEqual((rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True), len(server.content_calls)), (pol1, 1))
            rec2 = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock); rec2.attach_state_store(store)  # noqa: E702
            self.assertEqual((rec2._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, len(server.content_calls)), (4, 1))
            server.set_policy_file(REPO, ".code-mower/policy.yml", "trunk", POLICY_V2_B, sha=BLOB_2); cli._record_repo_meta(REPO, {"default_branch": "trunk", "private": True})  # noqa: E702
            rec3 = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store)
            self.assertEqual(rec3._resolve_repo_policy(REPO, default_branch="trunk", repo_private=True).p2_round_limit, 2)
            cli._record_repo_meta(REPO, {"default_branch": "main", "private": True}); rec.invalidate_repo_policy(REPO)  # noqa: E702
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, 4)
            # Invalidation clears memory, DB, ETags, freshness, and blocks worker publication until re-fetched.
            cli.set_cached_etag(etag_key := f"/repos/{REPO}/pulls?state=open", 'W/"e1"')
            ckpt.etags[etag_key], rec._pr_poll_freshness[f"{REPO}#1"] = 'W/"e1"', (SHA_A, "2026-12-21T00:00:00Z", "published", 10.0)
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_B, sha=BLOB_2)
            rec.invalidate_repo_policy(REPO)
            self.assertEqual((store.get_repo_policy(REPO), cli.get_cached_etag(etag_key), etag_key in ckpt.etags, rec._pr_poll_freshness[f"{REPO}#1"][2], rec._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec.get_repo_policy(REPO))), (None, None, False, "error", None))
            # Mid-flight invalidation retries and never serves stale policy; persistent race fails closed.
            calls = [0]
            def _race(_rel: str, _ref: str) -> None:
                calls[0] += 1
                if calls[0] == 1:
                    server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)
                    rec.invalidate_repo_policy(REPO)
            server.on_content_fetch = _race
            pol_retried = rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            self.assertEqual((pol_retried.p2_round_limit, calls[0]), (4, 2))
            server.on_content_fetch = lambda _rel, _ref: rec.invalidate_repo_policy(REPO)
            rec.invalidate_repo_policy(REPO)
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).policy_error, "repo_policy_invalidated")
            server.on_content_fetch = None
            # Default-branch change (main -> trunk) invalidates cached policy and refetches from trunk.
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, 4)
            server.set_policy_file(REPO, ".code-mower/policy.yml", "trunk", POLICY_V2_B, sha=BLOB_2)
            cli._record_repo_meta(REPO, {"default_branch": "trunk", "private": True})
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="trunk", repo_private=True).p2_round_limit, 2)
            # Failed SQLite lookup/delete during invalidation evicts memory & never restores stale DB policy.
            with mock.patch.object(store, "get_repo_policy", side_effect=GateStateStoreError("busy")):
                self.assertRaises(GateStateStoreError, rec.invalidate_repo_policy, REPO, auto_read_only=True)
                self.assertNotIn(REPO, rec._repo_policies)
            with mock.patch.object(store, "delete_repo_policy", side_effect=GateStateStoreError("busy")):
                self.assertIsNone(rec.get_repo_policy(REPO))
                self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="trunk", repo_private=True).policy_error, "repo_policy_invalid")
            # Once SQLite recovers, dirty flag retries delete and refetches fresh policy.
            server.set_policy_file(REPO, ".code-mower/policy.yml", "trunk", POLICY_V2_A, sha=BLOB_1)
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="trunk", repo_private=True).p2_round_limit, 4)

    def test_push_webhook_invalidation_protects_pinned_and_synced_policies(self) -> None:
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)
        cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        base_repo = {"id": 101, "full_name": REPO, "default_branch": "main"}
        with GateStateStore(":memory:", clock=server.clock) as store:
            rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store)
            send = lambda d, p: rec.handle_webhook(_push_headers(b := json.dumps(p).encode(), d), b)  # noqa: E731
            # Pinned /policy-sync row MUST NOT be deleted by push webhooks.
            proj = policy_parity.export_repo_policy_projection(POLICY_V1)
            store.upsert_repo_policy(REPO, proj, updated_by="policy-sync")
            rec.set_repo_policy(REPO, policy_parity.parse_repo_policy_projection(proj))
            self.assertEqual(send("d-pin", {"ref": "refs/heads/main", "repository": base_repo, "commits": [{"added": [".code-mower/policy.yml"], "modified": [], "removed": []}]}).status, "ignored_non_policy_push")
            self.assertIsNotNone(store.get_repo_policy(REPO))
            rec.invalidate_repo_policy(REPO)
            # Non-default branch and clean non-policy commits are ignored; unallowlisted repo rejected.
            rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            self.assertEqual((send("d-1", {"ref": "refs/heads/feat/x", "repository": base_repo, "commits": [{"added": [], "modified": [".code-mower/policy.yml"], "removed": []}]}).status, send("d-2", {"ref": "refs/heads/main", "repository": base_repo, "commits": [{"added": [], "modified": ["src/app.py"], "removed": []}]}).status), ("ignored_non_policy_push", "ignored_non_policy_push"))
            self.assertIsNotNone(store.get_repo_policy(REPO))
            self.assertEqual(send("d-3", {"ref": "refs/heads/main", "repository": {"id": 202, "full_name": "other/repo", "default_branch": "main"}, "commits": [{"added": [], "modified": ["code-mower.yml"], "removed": []}]}).status, "repository_not_allowed")
            # Policy changes + fail-closed cases (incomplete file lists, forced, empty, >=20, truncated).
            cases = [
                ("d-4", {"added": [".code-mower/policy.yml"], "modified": [], "removed": []}),
                ("d-5", {"added": [], "modified": [], "removed": ["code-mower.yml"]}),
                ("d-6", {"modified": ["src/app.py"]}),
            ]
            payloads = [(d, {"ref": "refs/heads/main", "repository": base_repo, "commits": [c]}) for d, c in cases] + [
                ("d-7", {"ref": "refs/heads/main", "repository": base_repo, "forced": True, "commits": [{"added": [], "modified": ["README.md"], "removed": []}]}),
                ("d-8", {"ref": "refs/heads/main", "repository": base_repo, "commits": []}),
                ("d-9", {"ref": "refs/heads/main", "repository": base_repo, "commits": [{"added": [], "modified": ["README.md"], "removed": []}] * 20}),
                ("d-10", {"ref": "refs/heads/main", "repository": base_repo, "truncated": True, "commits": [{"added": [], "modified": ["README.md"], "removed": []}]}),
            ]
            for delivery_id, payload in payloads:
                rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                self.assertEqual((send(delivery_id, payload).status, store.get_repo_policy(REPO)), ("policy_invalidated", None), delivery_id)
            self.assertEqual(send("d-4", payloads[0][1]).status, "duplicate_delivery")
            parsed = parse_webhook_event(_push_headers(b := json.dumps(payloads[0][1]).encode(), "d-parse"), b, secret=WEBHOOK_HMAC_FIXTURE)
            self.assertEqual((parsed.push_ref, parsed.default_branch, parsed.push_touches_policy), ("refs/heads/main", "main", True))
            store.close()
            raw_fail = json.dumps(payloads[0][1]).encode("utf-8")
            with mock.patch.object(github_app_cli.ThreadingHTTPServer, "server_bind"), mock.patch.object(github_app_cli.ThreadingHTTPServer, "server_activate"), github_app_cli.create_webhook_http_server(rec, port=0) as http_srv:
                c_sock, s_sock = socket.socketpair()
                with c_sock, s_sock, closing(HTTPConnection("localhost")) as conn:
                    c_sock.settimeout(3); conn.sock = c_sock  # noqa: E702
                    conn.request("POST", "/webhook", raw_fail, _push_headers(raw_fail, "d-retryable"))
                    http_srv.finish_request(s_sock, ("127.0.0.1", 0))
                    resp = conn.getresponse()
                    self.assertEqual((resp.status, json.loads(resp.read())["error"]), (503, "state_store_unavailable"))
            self.assertFalse(rec.deduplicator.check_and_record("d-retryable"))

    def test_cli_flags_and_env_wire_policy_auto_read_and_state_store(self) -> None:
        base_env = {github_app_cli.ENV_APP_ID: "123", github_app_cli.ENV_INSTALLATION_ID: "456", github_app_cli.ENV_APP_SLUG: "test-app", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem", github_app_cli.ENV_REPO_ALLOWLIST: REPO, github_app_cli.ENV_PROFILE: "active_pr_ops"}
        with GateStateStore(":memory:") as store:
            args = github_app_cli.build_parser().parse_args(["serve", "--allow-policy-auto-read"])
            rec = github_app_cli._build_reconciler_from_args(args, env=base_env, webhook_secret="s", state_store=store)
            self.assertEqual((rec.client.allow_single_file_config_read, rec.client.allow_policy_auto_read, rec.client.allow_private_policy_read), (True, True, False))
            self.assertIsNone(rec._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec.get_repo_policy(REPO)))
            self.assertIs(rec.state_store, store)
            args_env = github_app_cli.build_parser().parse_args(["reconcile", "--once"])
            rec_env = github_app_cli._build_reconciler_from_args(args_env, env=base_env | {github_app_cli.ENV_ALLOW_POLICY_AUTO_READ: "true"})
            self.assertEqual((rec_env.client.allow_single_file_config_read, rec_env.client.allow_policy_auto_read), (True, True))


if __name__ == "__main__":
    unittest.main()
