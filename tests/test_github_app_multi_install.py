"""Unit tests for multi-installation GitHub App support in Cloud Gate."""
from __future__ import annotations
import http.client, json, threading, unittest  # noqa: E401
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit
from code_mower.github_app import cli as github_app_cli
from code_mower.github_app.auth import (GitHubAppAuthError, GitHubAppConfig, GitHubAppRateLimitError, InstallationRevokedError, InstallationTokenProvider, MutationsHaltedError, RawHttpResponse, RepositoryAllowlist, RepositoryNotAllowedError)
from code_mower.github_app.client import GitHubAppClient
from code_mower.github_app.dispatcher import ReconciliationTask
from code_mower.github_app.profiles import PROFILE_SHADOW
from code_mower.github_app.reconciler import Reconciler
from code_mower.github_app.webhook import compute_webhook_signature

P_REPO, P_REPO_2, O_REPO, P_IID, O_IID, SHA_A, SHA_B, SECRET = "alice/app-a", "alice/app-b", "acme-org/code-mower", 100101, 200202, "a" * 40, "b" * 40, "multi-install-secret"
_resp = lambda st, pl, hdr=None: RawHttpResponse(status=st, headers=hdr or {}, body=json.dumps(pl).encode())  # noqa: E731
_tok = lambda t, now: _resp(201, {"token": t, "expires_at": datetime.fromtimestamp(now + 3600, tz=timezone.utc).isoformat().replace("+00:00", "Z"), "permissions": dict(PROFILE_SHADOW.required_permissions)})  # noqa: E731
class _Clock:
    def __init__(self, now: float = 1_770_000_000.0) -> None: self.now = now  # noqa: E701
    def __call__(self) -> float: return self.now  # noqa: E701
    def advance(self, seconds: float) -> None: self.now += seconds  # noqa: E701
class MultiInstallationGateTests(unittest.TestCase):
    def _cfg(self, repos: tuple[str, ...] = (P_REPO, P_REPO_2, O_REPO), **kw: Any) -> GitHubAppConfig: return GitHubAppConfig(app_id="12345", private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist(repos), profile=PROFILE_SHADOW, **kw)  # noqa: E701
    def _hdrs(self, body: bytes, event: str, did: str) -> dict[str, str]: return {"X-GitHub-Event": event, "X-GitHub-Delivery": did, "X-Hub-Signature-256": compute_webhook_signature(body, SECRET)}  # noqa: E701
    def _auth_tx(self, clock: _Clock, *, calls: list[Any] | None = None, rl_org: list[bool] | None = None) -> Any:
        iids = {P_REPO: P_IID, P_REPO_2: P_IID, O_REPO: O_IID}
        def tx(m: str, url: str, hdr: Any, body: bytes | None, to: float) -> RawHttpResponse:
            del hdr, to
            path = urlsplit(url).path
            if calls is not None: calls.append((m, path, json.loads(body.decode()) if body else None))  # noqa: E701
            if m == "GET" and path.endswith("/installation"): return _resp(200, {"id": iids["/".join(path.strip("/").split("/")[1:3])]})  # noqa: E701
            iid = int(path.strip("/").split("/")[2])
            if rl_org and rl_org[0] and iid == O_IID: rl_org[0] = False; return _resp(429, {"message": "rate limit"}, {"Retry-After": "30"})  # noqa: E701, E702
            return _tok(f"ghs_{iid}_{len(calls) if calls is not None else 0}", clock())
        return tx

    def test_discovery_scoping_isolation_and_nonblocking_health(self) -> None:
        clock, calls = _Clock(), []
        tp = InstallationTokenProvider(self._cfg(), transport=self._auth_tx(clock, calls=calls, rl_org=[True]), signer=lambda _: b"sig", clock=clock)
        with self.assertRaises(RepositoryNotAllowedError): tp.resolve_installation_id("evil/unallowlisted")  # noqa: E701
        tok_p = tp.get_token(repo=P_REPO)
        self.assertEqual((calls[0][1], tp.get_token(repo=P_REPO_2).token), (f"/repos/{P_REPO}/installation", tok_p.token))
        with self.assertRaises(GitHubAppRateLimitError): tp.get_token(repo=O_REPO)  # noqa: E701
        self.assertEqual(tp.get_token(repo=P_REPO).token, tok_p.token)
        clock.advance(31)
        tok_o = tp.get_token(repo=O_REPO)
        posts, n = {p: b["repositories"] for m, p, b in calls if m == "POST"}, len(calls)
        self.assertEqual((tp.installation_ids(), posts[f"/app/installations/{P_IID}/access_tokens"], posts[f"/app/installations/{O_IID}/access_tokens"], tp.get_token(repo=P_REPO).token, tp.get_token(repo=O_REPO).token, len(calls)), ((P_IID, O_IID), ["app-a", "app-b"], ["code-mower"], tok_p.token, tok_o.token, n))
        tp.invalidate_repo_installation(O_REPO)
        self.assertTrue(tp.get_token(repo=P_REPO).token == tok_p.token and tp.get_token(repo=O_REPO).token != tok_o.token)
        with self.assertRaises(GitHubAppAuthError): tp.get_token(installation_id=999999)  # noqa: E701
        with self.assertRaises(GitHubAppAuthError): tp.get_token(repo=P_REPO, installation_id=O_IID)  # noqa: E701
        self.assertIsNotNone(tp.record_installation_event("suspend", installation_id=O_IID))
        with self.assertRaises(MutationsHaltedError): tp.get_token(repo=O_REPO)  # noqa: E701
        snap = tp.health_snapshot()
        self.assertEqual((tp.is_halted, tp.is_halted_for(repo=O_REPO), tp.is_halted_for(repo=P_REPO), tp.get_token(repo=P_REPO).token, snap["mode"], snap["installation_count"], snap["halted_count"], P_REPO in json.dumps(snap)), (False, True, False, tok_p.token, "multi", 2, 1, False))
        tp.record_auth_failure(403, endpoint=f"/repos/{P_REPO}/pulls", repo=P_REPO)
        self.assertTrue(tp.is_halted)
        tp.reset_after_owner_recovery(installation_id=P_IID)
        self.assertEqual((tp.is_halted, tp.is_halted_for(installation_id=O_IID), GitHubAppConfig("12345", P_IID, "dummy-pem", RepositoryAllowlist((P_REPO,))).installation_id), (False, True, P_IID))
        bad_jwt = InstallationTokenProvider(self._cfg((P_REPO, O_REPO), repo_installations={P_REPO: P_IID, O_REPO: O_IID}), transport=lambda *a: _resp(401, {"message": "bad"}), signer=lambda _: b"sig", clock=clock)
        with self.assertRaises(InstallationRevokedError): bad_jwt.get_token(repo=O_REPO)  # noqa: E701
        self.assertEqual((bad_jwt.is_halted, bad_jwt.is_halted_for(repo=P_REPO)), (True, True))
        entered, release = threading.Event(), threading.Event()
        slow = InstallationTokenProvider(self._cfg((P_REPO,), repo_installations={P_REPO: P_IID}), transport=lambda *a: (entered.set(), release.wait(2.0), _tok("ghs_slow", clock()))[2], signer=lambda _: b"sig", clock=clock)
        t = threading.Thread(target=slow.get_token, kwargs={"repo": P_REPO}, daemon=True)
        t.start()
        self.assertTrue(entered.wait(2.0) and slow.health_snapshot()["halted"] is False)
        release.set(); t.join(timeout=2.0)  # noqa: E702

    def test_reconciler_multi_install_poll_webhooks_and_cli_readyz(self) -> None:
        clock, auth_headers = _Clock(), {}
        def api_tx(m: str, url: str, hdr: Any, body: bytes | None, to: float) -> RawHttpResponse:
            del m, body, to
            parts = urlsplit(url).path.strip("/").split("/")
            slug = f"{parts[1]}/{parts[2]}"
            auth_headers.setdefault(slug, []).append(hdr["Authorization"])
            pr = {"number": 1, "state": "open", "draft": False, "updated_at": "2026-12-20T00:00:00Z", "user": {"login": "dev"}, "labels": [], "head": {"sha": SHA_A if slug == P_REPO else SHA_B, "ref": "feat"}, "base": {"ref": "main", "sha": "0" * 40, "repo": {"id": 1, "default_branch": "main", "private": True}}}
            return _resp(200, [pr] if parts[-1] == "pulls" else (pr if parts[-2:] == ["pulls", "1"] else ({"check_runs": []} if parts[-1] == "check-runs" else [])))
        tp = InstallationTokenProvider(self._cfg((P_REPO, O_REPO)), transport=self._auth_tx(clock), signer=lambda _: b"sig", clock=clock)
        rec = Reconciler(GitHubAppClient(tp, transport=api_tx, clock=clock, sleep=lambda _: None), webhook_secret=SECRET, clock=clock, fetch_files_metadata=False)
        wh = json.dumps({"action": "opened", "installation": {"id": P_IID}, "repository": {"id": 1, "full_name": P_REPO}, "pull_request": {"number": 1, "head": {"sha": SHA_A}}}).encode()
        self.assertEqual((rec.handle_webhook(self._hdrs(wh, "pull_request", "d-1"), wh).status, tp.mapped_installation_id(P_REPO)), ("dispatched", P_IID))
        sweep = rec.poll_once(force=True)
        self.assertEqual((sweep.halted, {r.repo: r.status for r in sweep.repositories}, set(auth_headers[P_REPO]), set(auth_headers[O_REPO])), (False, {P_REPO: "reconciled", O_REPO: "reconciled"}, {f"Bearer ghs_{P_IID}_0"}, {f"Bearer ghs_{O_IID}_0"}))
        rem = json.dumps({"action": "removed", "installation": {"id": O_IID}, "repositories_removed": [{"full_name": O_REPO}]}).encode()
        self.assertEqual((rec.handle_webhook(self._hdrs(rem, "installation_repositories", "d-2"), rem).status, tp.is_halted_for(repo=O_REPO), tp.is_halted_for(repo=P_REPO)), ("halted", True, False))
        sweep_p, ps = rec.poll_once(force=True), github_app_cli.BackgroundPollStatus(clock=clock)
        ps.record_sweep_report(sweep_p)
        add = json.dumps({"action": "added", "installation": {"id": O_IID}, "repositories_added": [{"full_name": O_REPO}]}).encode()
        unk = json.dumps({"action": "deleted", "installation": {"id": 999999}}).encode()
        self.assertEqual((sweep_p.halted, {r.repo: r.status for r in sweep_p.repositories}, ps.is_ready, ps.has_degraded_repos, rec.handle_webhook(self._hdrs(add, "installation_repositories", "d-3"), add).status, tp.mapped_installation_id(O_REPO), rec.handle_webhook(self._hdrs(unk, "installation", "d-4"), unk).status, ReconciliationTask.from_dict(ReconciliationTask.create(repo=O_REPO, pr_number=1, head_sha=SHA_B, source="webhook", installation_id=O_IID).to_dict()).installation_id), (False, {P_REPO: "reconciled", O_REPO: "halted"}, True, True, "ignored_event", O_IID, "ignored_event", O_IID))
        base = {github_app_cli.ENV_APP_ID: "12345", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem", github_app_cli.ENV_REPO_ALLOWLIST: f"{P_REPO},{O_REPO}"}
        cfg = github_app_cli.build_config_from_env(env={**base, github_app_cli.ENV_INSTALLATION_IDS: f"{P_REPO}={P_IID},{O_REPO}={O_IID}"})
        self.assertEqual((github_app_cli.build_config_from_env(env=base).installation_id, cfg.installation_ids, dict(cfg.repo_installations)), (None, (P_IID, O_IID), {P_REPO: P_IID, O_REPO: O_IID}))
        with self.assertRaises(RepositoryNotAllowedError): github_app_cli.build_config_from_env(env={**base, github_app_cli.ENV_INSTALLATION_IDS: "evil/repo=123"})  # noqa: E701
        with self.assertRaises(GitHubAppAuthError): github_app_cli.build_config_from_env(env={**base, github_app_cli.ENV_INSTALLATION_ID: "bad"})  # noqa: E701
        server = github_app_cli.create_webhook_http_server(Reconciler(GitHubAppClient(InstallationTokenProvider(cfg, signer=lambda _: b"sig")), webhook_secret=SECRET), host="127.0.0.1", port=0)
        t = threading.Thread(target=server.serve_forever, daemon=True); t.start()  # noqa: E702
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5.0)
            conn.request("GET", "/readyz"); resp = conn.getresponse(); body = json.loads(resp.read().decode()); conn.close()  # noqa: E702
            self.assertEqual((resp.status, body["schema"], body["installations"]["mode"], body["installations"]["installation_count"], P_REPO in json.dumps(body)), (200, "code_mower.githubAppHealth.v1", "multi", 2, False))
        finally:
            server.shutdown(); server.server_close(); t.join(timeout=5.0)  # noqa: E702
