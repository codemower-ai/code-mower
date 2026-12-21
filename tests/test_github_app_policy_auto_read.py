"""Unit tests for Wave 2 PR-G1: policy auto-read, SQLite caching, and push invalidation (Ref #1420)."""
from __future__ import annotations

import base64, hashlib, json, socket, unittest  # noqa: E401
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


def _make_client(server: _AutoReadServer, *, profile_name: str = "active_pr_ops", allow_cfg: bool | None = True, allow_auto: bool | None = None, allow_private: bool | None = True, default_branches: dict[str, str] | None = None) -> GitHubAppClient:
    prov = InstallationTokenProvider(_make_config(profile_name=profile_name, repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
    return GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_single_file_config_read=allow_cfg, allow_policy_auto_read=allow_auto, allow_private_policy_read=allow_private, repo_default_branches=default_branches)


class PolicyAutoReadTests(unittest.TestCase):
    def test_profiles_and_bounded_policy_file_read(self) -> None:
        self.assertEqual((DB_FREE_POST_BOUNDED_STATUS_ADDENDUM["contents_permission"], DB_FREE_PR_OPS_ADDENDUM["contents_permission"], "contents" in FORBIDDEN_PERMISSIONS), ("none", "none", True))
        for frozen in (PROFILE_SHADOW, PROFILE_ACTIVE):
            self.assertRaises(PermissionProfileError, frozen.token_request_permissions, allow_contents_read=True)
            self.assertFalse(validate_granted_permissions(frozen, {**frozen.required_permissions, "contents": "read"}, allow_contents_read=True).valid)
        base = dict(PROFILE_ACTIVE_PR_OPS.required_permissions)
        self.assertEqual(("contents" in PROFILE_ACTIVE_PR_OPS.token_request_permissions(), PROFILE_ACTIVE_PR_OPS.token_request_permissions(allow_contents_read=True)["contents"]), (False, "read"))
        self.assertEqual((validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": "read"}).valid, validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": "read"}, allow_contents_read=True).valid, validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, base, allow_contents_read=True).valid), (False, True, True))
        self.assertFalse(any(validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**base, "contents": over}, allow_contents_read=True).valid for over in ("write", "admin")))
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

    def test_sqlite_cache_ttl_corrupt_eviction_long_branch_and_race_guards(self) -> None:
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)
        cli, ckpt = _make_client(server, allow_private=True, default_branches={REPO: "main"}), ReconciliationCheckpoint()
        main_actor = f"github_api_auto_read:{hashlib.sha256(b'main').hexdigest()[:24]}"
        with GateStateStore(":memory:", clock=server.clock) as store:
            rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, checkpoint=ckpt, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=60.0)
            self.assertIsNone(rec._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec.get_repo_policy(REPO)))
            pol1 = rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert pol1 is not None and pol1.policy_error is None
            self.assertEqual((pol1.p2_round_limit, "security/" in pol1.protected_paths, len(server.content_calls), rec._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec.get_repo_policy(REPO)), store.get_repo_policy(REPO)["updated_by"]), (4, True, 1, GATE_STATUS_CONTEXT, main_actor))
            # Auto-read disabled ignores persisted auto-read rows and never overwrites pinned policies.
            cli_off = _make_client(server, allow_cfg=False, allow_auto=False, allow_private=False)
            rec_off = Reconciler(cli_off, clock=server.clock, state_store=store)
            self.assertIsNone(rec_off._resolve_repo_policy(REPO, default_branch="main"))
            pinned_v1 = policy_parity.parse_repo_policy_text(POLICY_V1)
            rec_pinned = Reconciler(cli, clock=server.clock, state_store=store, repo_policies={REPO: pinned_v1})
            rec_pinned.set_repo_policy(REPO, pol1)  # simulates startup wire_state_store restoring auto-read row
            self.assertEqual(rec_pinned.get_repo_policy(REPO), pinned_v1)
            # Restart loads from DB without API calls; TTL expiry refetches even if push webhook was missed.
            rec2 = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, policy_auto_read_ttl_seconds=60.0); rec2.attach_state_store(store)  # noqa: E702
            self.assertEqual((rec2._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, len(server.content_calls)), (4, 1))
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_B, sha=BLOB_2); server.clock.sleep(60.0)  # noqa: E702
            self.assertIsNone(rec2.get_repo_policy(REPO))
            self.assertEqual(rec2._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, 2)
            # Long default branches (>100 chars) retain distinct SHA-256 identity across restarts.
            br_a, br_b = "release/" + "a" * 120 + "-1", "release/" + "a" * 120 + "-2"
            server.set_policy_file(REPO, ".code-mower/policy.yml", br_a, POLICY_V2_A, sha=BLOB_1)
            server.set_policy_file(REPO, ".code-mower/policy.yml", br_b, POLICY_V2_B, sha=BLOB_2)
            cli._record_repo_meta(REPO, {"default_branch": br_a, "private": True})
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch=br_a, repo_private=True).p2_round_limit, 4)
            cli._record_repo_meta(REPO, {"default_branch": br_b, "private": True})
            rec3 = Reconciler(cli, clock=server.clock, state_store=store)
            self.assertEqual(rec3._resolve_repo_policy(REPO, default_branch=br_b, repo_private=True).p2_round_limit, 2)
            # Corrupt cached auto-read row in SQLite is evicted and refetched cleanly.
            store._conn_or_raise().execute("UPDATE repo_policies SET policy_json='{\"bad\":true}' WHERE repo=?", (REPO,))
            rec_corrupt = Reconciler(cli, clock=server.clock, state_store=store)
            self.assertEqual(rec_corrupt._resolve_repo_policy(REPO, default_branch=br_b, repo_private=True).p2_round_limit, 2)
            # Invalidation clears memory, DB, ETags, freshness; mid-flight race retries or fails closed.
            cli._record_repo_meta(REPO, {"default_branch": "main", "private": True})
            cli.set_cached_etag(etag_key := f"/repos/{REPO}/pulls?state=open", 'W/"e1"')
            ckpt.etags[etag_key], rec._pr_poll_freshness[f"{REPO}#1"] = 'W/"e1"', (SHA_A, "2026-12-21T00:00:00Z", "published", 10.0)
            rec.invalidate_repo_policy(REPO)
            self.assertEqual((store.get_repo_policy(REPO), cli.get_cached_etag(etag_key), etag_key in ckpt.etags, rec._pr_poll_freshness[f"{REPO}#1"][2]), (None, None, False, "error"))
            calls = [0]
            def _race(_rel: str, _ref: str) -> None:
                calls[0] += 1
                if calls[0] == 1:
                    server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1); rec.invalidate_repo_policy(REPO)  # noqa: E702
            server.on_content_fetch = _race
            self.assertEqual((rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, calls[0]), (4, 2))
            server.on_content_fetch = lambda _rel, _ref: rec.invalidate_repo_policy(REPO); rec.invalidate_repo_policy(REPO)  # noqa: E702
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).policy_error, "repo_policy_invalidated")
            server.on_content_fetch = None
            # Failed SQLite lookup/delete during invalidation evicts memory & never restores stale DB policy.
            self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).p2_round_limit, 4)
            with mock.patch.object(store, "get_repo_policy_actor", side_effect=GateStateStoreError("busy")):
                self.assertRaises(GateStateStoreError, rec.invalidate_repo_policy, REPO, auto_read_only=True)
                self.assertNotIn(REPO, rec._repo_policies)
            with mock.patch.object(store, "delete_repo_policy", side_effect=GateStateStoreError("busy")):
                self.assertIsNone(rec.get_repo_policy(REPO))
                self.assertEqual(rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True).policy_error, "repo_policy_invalid")

    def test_push_webhook_invalidation_and_cli_wiring(self) -> None:
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)
        cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        base_repo = {"id": 101, "full_name": REPO, "default_branch": "main"}
        with GateStateStore(":memory:", clock=server.clock) as store:
            rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store)
            send = lambda d, p: rec.handle_webhook(_push_headers(b := json.dumps(p).encode(), d), b)  # noqa: E731
            def _pl(commits: Any, *, ref: str = "refs/heads/main", repo: dict[str, Any] = base_repo, **kw: Any) -> dict[str, Any]:
                return {"ref": ref, "repository": repo, "commits": commits, **kw}
            clean = [{"added": [], "modified": ["src/app.py"], "removed": []}]
            pol_add = [{"added": [".code-mower/policy.yml"], "modified": [], "removed": []}]
            proj = policy_parity.export_repo_policy_projection(POLICY_V1)
            store.upsert_repo_policy(REPO, proj, updated_by="policy-sync")
            rec.set_repo_policy(REPO, policy_parity.parse_repo_policy_projection(proj))
            self.assertEqual(send("d-pin", _pl(pol_add)).status, "ignored_non_policy_push")
            self.assertIsNotNone(store.get_repo_policy(REPO)); rec.invalidate_repo_policy(REPO)  # noqa: E702
            rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            self.assertEqual((send("d-1", _pl(pol_add, ref="refs/heads/feat/x")).status, send("d-2", _pl(clean)).status, send("d-3", _pl(pol_add, repo={"id": 202, "full_name": "other/repo", "default_branch": "main"})).status), ("ignored_non_policy_push", "ignored_non_policy_push", "repository_not_allowed"))
            payloads = [
                ("d-4", _pl(pol_add)), ("d-5", _pl([{"added": [], "modified": [], "removed": ["code-mower.yml"]}])),
                ("d-6", _pl([{"modified": ["src/app.py"]}])), ("d-7", _pl(clean, forced=True)),
                ("d-8", _pl([])), ("d-9", _pl(clean * 20)), ("d-10", _pl(clean, truncated=True)),
            ]
            for delivery_id, payload in payloads:
                rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                self.assertEqual((send(delivery_id, payload).status, store.get_repo_policy(REPO)), ("policy_invalidated", None), delivery_id)
            self.assertEqual(send("d-4", payloads[0][1]).status, "duplicate_delivery")
            parsed = parse_webhook_event(_push_headers(b := json.dumps(payloads[0][1]).encode(), "d-parse"), b, secret=WEBHOOK_HMAC_FIXTURE)
            self.assertEqual((parsed.push_ref, parsed.default_branch, parsed.push_touches_policy), ("refs/heads/main", "main", True))
            store.close(); raw_fail = json.dumps(payloads[0][1]).encode("utf-8")  # noqa: E702
            with mock.patch.object(github_app_cli.ThreadingHTTPServer, "server_bind"), mock.patch.object(github_app_cli.ThreadingHTTPServer, "server_activate"), github_app_cli.create_webhook_http_server(rec, port=0) as http_srv:
                c_sock, s_sock = socket.socketpair()
                with c_sock, s_sock, closing(HTTPConnection("localhost")) as conn:
                    c_sock.settimeout(3); conn.sock = c_sock  # noqa: E702
                    conn.request("POST", "/webhook", raw_fail, _push_headers(raw_fail, "d-retryable"))
                    http_srv.finish_request(s_sock, ("127.0.0.1", 0))
                    resp = conn.getresponse()
                    self.assertEqual((resp.status, json.loads(resp.read())["error"]), (503, "state_store_unavailable"))
            self.assertFalse(rec.deduplicator.check_and_record("d-retryable"))
        base_env = {github_app_cli.ENV_APP_ID: "123", github_app_cli.ENV_INSTALLATION_ID: "456", github_app_cli.ENV_APP_SLUG: "test-app", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem", github_app_cli.ENV_REPO_ALLOWLIST: REPO, github_app_cli.ENV_PROFILE: "active_pr_ops"}
        with GateStateStore(":memory:") as store:
            args = github_app_cli.build_parser().parse_args(["serve", "--allow-policy-auto-read"])
            rec = github_app_cli._build_reconciler_from_args(args, env=base_env, webhook_secret="s", state_store=store)
            self.assertEqual((rec.client.allow_single_file_config_read, rec.client.allow_policy_auto_read, rec.client.allow_private_policy_read, rec.state_store is store), (True, True, False, True))
            rec_env = github_app_cli._build_reconciler_from_args(github_app_cli.build_parser().parse_args(["reconcile", "--once"]), env=base_env | {github_app_cli.ENV_ALLOW_POLICY_AUTO_READ: "true"})
            self.assertEqual((rec_env.client.allow_single_file_config_read, rec_env.client.allow_policy_auto_read), (True, True))


if __name__ == "__main__":
    unittest.main()
