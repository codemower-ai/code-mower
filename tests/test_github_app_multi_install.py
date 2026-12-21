"""Unit tests for multi-installation GitHub App support in Cloud Gate."""
from __future__ import annotations
import http.client, json, threading, unittest  # noqa: E401
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit
from code_mower.github_app import cli as github_app_cli
from code_mower.github_app.auth import GitHubAppAuthError, GitHubAppConfig, GitHubAppRateLimitError, InstallationRevokedError, InstallationTokenProvider, MutationsHaltedError, RawHttpResponse, RepositoryAllowlist, RepositoryNotAllowedError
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
            del hdr, to; path = urlsplit(url).path  # noqa: E702
            if calls is not None: calls.append((m, path, json.loads(body.decode()) if body else None))  # noqa: E701
            if m == "GET" and path.endswith("/installation"): return _resp(200, {"id": iids["/".join(path.strip("/").split("/")[1:3])]})  # noqa: E701
            iid = int(path.strip("/").split("/")[2]); return (_resp(429, {"message": "rate limit"}, {"Retry-After": "30"}) if (rl_org and rl_org[0] and iid == O_IID and not rl_org.__setitem__(0, False)) else _tok(f"ghs_{iid}_{len(calls) if calls is not None else 0}", clock()))  # noqa: E702
        return tx
    def test_discovery_scoping_isolation_and_nonblocking_health(self) -> None:
        clock, calls = _Clock(), []; tp = InstallationTokenProvider(self._cfg(), transport=self._auth_tx(clock, calls=calls, rl_org=[True]), signer=lambda _: b"sig", clock=clock)  # noqa: E702
        with self.assertRaises(RepositoryNotAllowedError): tp.resolve_installation_id("evil/unallowlisted")  # noqa: E701
        tok_p = tp.get_token(repo=P_REPO); self.assertEqual((calls[0][1], tp.get_token(repo=P_REPO_2).token), (f"/repos/{P_REPO}/installation", tok_p.token))  # noqa: E702
        with self.assertRaises(GitHubAppRateLimitError): tp.get_token(repo=O_REPO)  # noqa: E701
        clock.advance(31); tok_o = tp.get_token(repo=O_REPO); posts, n = {p: b["repositories"] for m, p, b in calls if m == "POST"}, len(calls)  # noqa: E702
        self.assertEqual((tp.installation_ids(), posts[f"/app/installations/{P_IID}/access_tokens"], posts[f"/app/installations/{O_IID}/access_tokens"], tp.get_token(repo=P_REPO).token, tp.get_token(repo=O_REPO).token, len(calls)), ((P_IID, O_IID), ["app-a", "app-b"], ["code-mower"], tok_p.token, tok_o.token, n)); tp.invalidate_repo_installation(O_REPO)  # noqa: E702
        for bad_kw in ({"installation_id": O_IID}, {"repo": O_REPO, "installation_id": P_IID}, {"installation_id": 999999}, {"repo": P_REPO, "installation_id": O_IID}):
            with self.assertRaises(GitHubAppAuthError): tp.get_token(**bad_kw)  # noqa: E701
        self.assertTrue(tp.get_token(repo=P_REPO).token == tok_p.token and tp.get_token(repo=O_REPO).token != tok_o.token and tp.record_installation_event("suspend", installation_id=O_IID) is not None)
        with self.assertRaises(MutationsHaltedError): tp.get_token(repo=O_REPO)  # noqa: E701
        snap, p_tok_c = tp.health_snapshot(), tp.get_token(repo=P_REPO).token; tp.record_auth_failure(403, endpoint=f"/repos/{P_REPO}/pulls", repo=P_REPO); all_h = tp.is_halted; tp.reset_after_owner_recovery(installation_id=P_IID)  # noqa: E702
        self.assertEqual((all_h, tp.is_halted, tp.is_halted_for(repo=O_REPO), tp.is_halted_for(repo=P_REPO), p_tok_c, snap["mode"], snap["installation_count"], snap["halted_count"], P_REPO in json.dumps(snap), GitHubAppConfig("12345", P_IID, "dummy-pem", RepositoryAllowlist((P_REPO,))).installation_id), (True, False, True, False, tok_p.token, "multi", 2, 1, False, P_IID))
        bad_jwt = InstallationTokenProvider(self._cfg((P_REPO, O_REPO), repo_installations={P_REPO: P_IID, O_REPO: O_IID}), transport=lambda *a: _resp(401, {"message": "bad"}), signer=lambda _: b"sig", clock=clock)
        with self.assertRaises(InstallationRevokedError): bad_jwt.get_token(repo=O_REPO)  # noqa: E701
        bsnap = bad_jwt.health_snapshot(); self.assertTrue(bad_jwt.is_halted and bad_jwt.is_halted_for(repo=P_REPO) and bsnap["global_halted"] and bsnap["halted_count"] == 2 and P_REPO not in json.dumps(bsnap) and O_REPO not in json.dumps(bsnap) and all(s["halted"] and s["owner_action_reason"] == "credentials_unavailable" for s in bsnap["installations"].values()))  # noqa: E702
        p_calls: list[Any] = []; pinned = InstallationTokenProvider(self._cfg((P_REPO, O_REPO), installation_ids=(P_IID, O_IID)), transport=lambda *a: (p_calls.append(a), _tok("ghs_x", clock()))[1], signer=lambda _: b"sig", clock=clock)  # noqa: E702
        mix_one = InstallationTokenProvider(self._cfg((P_REPO, O_REPO), installation_id=P_IID), transport=self._auth_tx(clock), signer=lambda _: b"sig", clock=clock)
        for fn in (lambda: pinned.register_repo_installation(P_REPO, 999999), lambda: pinned.get_token(installation_id=999999), lambda: pinned.get_token(repo=P_REPO, installation_id=999999), lambda: pinned.get_token(repo=P_REPO, installation_id=O_IID), lambda: mix_one.get_token(), lambda: mix_one.get_token(repo=O_REPO)):
            with self.assertRaises(GitHubAppAuthError): fn()  # noqa: E701
        tp.reset_after_owner_recovery(); tp.register_repo_installation(O_REPO, 300303)  # noqa: E702
        self.assertEqual((p_calls, tp.record_installation_event("removed", removed_repositories=(O_REPO,), installation_id=O_IID), tp.mapped_installation_id(O_REPO), tp.is_halted_for(repo=O_REPO)), ([], None, 300303, False))
        e1, r1, q1, ex_cnt, got, w_err = threading.Event(), threading.Event(), threading.Event(), [0], [], []
        def _catch(out: list[Any], fn: Any) -> None:
            try: fn()  # noqa: E701
            except Exception as exc: out.append(type(exc))  # noqa: E701
        class _GateLock:
            def __init__(self) -> None: self._l = threading.Lock()  # noqa: E701
            def __enter__(self) -> None: (None if self._l.acquire(blocking=False) else (q1.set(), self._l.acquire()))  # noqa: E701
            def __exit__(self, *a: Any) -> None: self._l.release()  # noqa: E701
        slow = InstallationTokenProvider(self._cfg((P_REPO,), repo_installations={P_REPO: P_IID}), transport=lambda *a: (ex_cnt.__setitem__(0, ex_cnt[0] + 1), e1.set(), r1.wait(2.0), _tok(f"ghs_sf_{ex_cnt[0]}", clock()))[3], signer=lambda _: b"sig", clock=clock); slow._slots[P_IID].exchange_lock = _GateLock()  # type: ignore[assignment]  # noqa: E702
        for fr in (False, True):
            e1.clear(); r1.clear(); q1.clear(); got.clear(); t1, t2 = (threading.Thread(target=lambda f=fr: got.append(slow.get_token(repo=P_REPO, force_refresh=f).token), daemon=True) for _ in range(2))  # noqa: E702
            t1.start(); self.assertTrue(e1.wait(2.0)); t2.start(); self.assertTrue(q1.wait(2.0) and slow.health_snapshot()["halted"] is False); r1.set(); t1.join(timeout=2.0); t2.join(timeout=2.0); self.assertEqual((ex_cnt[0], got), (2 if fr else 1, [f"ghs_sf_{2 if fr else 1}"] * 2))  # noqa: E702
        e1.clear(); r1.clear(); q1.clear(); t1, t2 = (threading.Thread(target=_catch, args=(w_err, lambda: slow.get_token(repo=P_REPO, force_refresh=True)), daemon=True) for _ in range(2))  # noqa: E702
        t1.start(); self.assertTrue(e1.wait(2.0)); t2.start(); self.assertTrue(q1.wait(2.0)); slow.invalidate_repo_installation(P_REPO); r1.set(); t1.join(timeout=2.0); t2.join(timeout=2.0)  # noqa: E702
        def _race(action: Any, kw: dict[str, Any], rsp: RawHttpResponse | None = None) -> tuple[Any, bool]:
            err: list[Any] = []; e1.clear(); r1.clear(); sl = InstallationTokenProvider(self._cfg((P_REPO,), repo_installations={P_REPO: P_IID}), transport=lambda *a: (e1.set(), r1.wait(2.0), rsp or _tok("ghs_stale", clock()))[2], signer=lambda _: b"sig", clock=clock)  # noqa: E702
            t = threading.Thread(target=_catch, args=(err, lambda: sl.get_token(**kw)), daemon=True); t.start(); self.assertTrue(e1.wait(2.0)); action(sl); r1.set(); t.join(timeout=2.0); return (err[0] if err else None), sl.health_snapshot()["installations"][str(P_IID)]["has_cached_token"]  # noqa: E702
        r_sus, r_inv, r_429, r_403 = _race(lambda s: s.record_installation_event("suspend", installation_id=P_IID), {"repo": P_REPO}), _race(lambda s: s.invalidate_repo_installation(P_REPO), {"installation_id": P_IID}), _race(lambda s: s.invalidate_repo_installation(P_REPO), {"installation_id": P_IID}, _resp(429, {"message": "rl"}, {"Retry-After": "10"})), _race(lambda s: s.invalidate_repo_installation(P_REPO), {"installation_id": P_IID}, _resp(403, {"message": "rev"}))
        tp4 = InstallationTokenProvider(self._cfg((O_REPO,), repo_installations={O_REPO: O_IID}), transport=lambda *a: _tok("ghs_old", clock()), signer=lambda _: b"sig", clock=clock)
        with self.assertRaises(InstallationRevokedError): GitHubAppClient(tp4, transport=lambda *a: (tp4.register_repo_installation(O_REPO, 300303), _resp(403, {"message": "revoked"}))[1], clock=clock, sleep=lambda _: None).request("GET", f"/repos/{O_REPO}/pulls")  # noqa: E701
        tp5 = InstallationTokenProvider(self._cfg((O_REPO,), repo_installations={O_REPO: O_IID}), transport=lambda m, u, *a: (tp5.register_repo_installation(O_REPO, 300303), _resp(429, {"message": "rl"}, {"Retry-After": "60"}))[1] if f"/{O_IID}/" in u else _tok("ghs_300", clock()), signer=lambda _: b"sig", clock=clock); cli5 = GitHubAppClient(tp5, transport=lambda *a: _resp(200, []), clock=clock, sleep=lambda _: None)  # noqa: E702
        with self.assertRaises(GitHubAppRateLimitError): cli5.request("GET", f"/repos/{O_REPO}/pulls")  # noqa: E701
        sc_calls: list[Any] = []; tp_sc = InstallationTokenProvider(self._cfg((P_REPO, P_REPO_2), repo_installations={P_REPO: P_IID}), transport=self._auth_tx(clock, calls=sc_calls), signer=lambda _: b"sig", clock=clock); t_n = tp_sc.get_token(installation_id=P_IID); tp_sc.register_repo_installation(P_REPO_2, P_IID); t_w = tp_sc.get_token(repo=P_REPO_2); sc2: list[Any] = []; tp_sc2 = InstallationTokenProvider(self._cfg((P_REPO, P_REPO_2), repo_installations={P_REPO: P_IID}), transport=self._auth_tx(clock, calls=sc2), signer=lambda _: b"sig", clock=clock); t_w2, t_n2 = tp_sc2.get_token(repo=P_REPO), tp_sc2.get_token(installation_id=P_IID)  # noqa: E702
        self.assertEqual((w_err, cli5.request("GET", f"/repos/{O_REPO}/pulls").status, r_sus, r_inv, r_429, r_403, tp4.is_halted_for(installation_id=O_IID), tp4.is_halted_for(installation_id=300303), sc_calls[0][2]["repositories"], sc_calls[1][2]["repositories"], t_n.token != t_w.token, sc2[0][2]["repositories"], sc2[1][2]["repositories"], t_w2.token != t_n2.token), ([GitHubAppAuthError, GitHubAppAuthError], 200, (MutationsHaltedError, False), (GitHubAppAuthError, False), (GitHubAppRateLimitError, False), (InstallationRevokedError, False), True, False, ["app-a"], ["app-a", "app-b"], True, ["app-a", "app-b"], ["app-a"], True))
    def test_reconciler_multi_install_poll_webhooks_and_cli_readyz(self) -> None:
        clock, auth_headers = _Clock(), {}
        def api_tx(m: str, url: str, hdr: Any, body: bytes | None, to: float) -> RawHttpResponse:
            del m, body, to; parts = urlsplit(url).path.strip("/").split("/"); slug = f"{parts[1]}/{parts[2]}"; auth_headers.setdefault(slug, []).append(hdr["Authorization"])  # noqa: E702
            pr = {"number": 1, "state": "open", "draft": False, "updated_at": "2026-12-20T00:00:00Z", "user": {"login": "dev"}, "labels": [], "head": {"sha": SHA_A if slug == P_REPO else SHA_B, "ref": "feat"}, "base": {"ref": "main", "sha": "0" * 40, "repo": {"id": 1, "default_branch": "main", "private": True}}}
            return _resp(200, [pr] if parts[-1] == "pulls" else (pr if parts[-2:] == ["pulls", "1"] else ({"check_runs": []} if parts[-1] == "check-runs" else [])))
        tp = InstallationTokenProvider(self._cfg((P_REPO, O_REPO)), transport=self._auth_tx(clock), signer=lambda _: b"sig", clock=clock); rec = Reconciler(GitHubAppClient(tp, transport=api_tx, clock=clock, sleep=lambda _: None), webhook_secret=SECRET, clock=clock, fetch_files_metadata=False)  # noqa: E702
        wh, wh_bad = json.dumps({"action": "opened", "installation": {"id": P_IID}, "repository": {"id": 1, "full_name": P_REPO}, "pull_request": {"number": 1, "head": {"sha": SHA_A}}}).encode(), json.dumps({"action": "opened", "installation": {"id": O_IID}, "repository": {"id": 1, "full_name": P_REPO}, "pull_request": {"number": 1, "head": {"sha": SHA_A}}}).encode()
        self.assertEqual((rec.handle_webhook(self._hdrs(wh, "pull_request", "d-1"), wh).status, rec.handle_webhook(self._hdrs(wh_bad, "pull_request", "d-1b"), wh_bad).status, tp.mapped_installation_id(P_REPO)), ("dispatched", "ignored_event", P_IID)); sweep = rec.poll_once(force=True)  # noqa: E702
        rem, wh_o = json.dumps({"action": "removed", "installation": {"id": O_IID}, "repositories_removed": [{"full_name": O_REPO}]}).encode(), json.dumps({"action": "opened", "installation": {"id": O_IID}, "repository": {"id": 2, "full_name": O_REPO}, "pull_request": {"number": 1, "head": {"sha": SHA_B}}}).encode()
        self.assertEqual((sweep.halted, {r.repo: r.status for r in sweep.repositories}, set(auth_headers[P_REPO]), set(auth_headers[O_REPO]), rec.handle_webhook(self._hdrs(rem, "installation_repositories", "d-2"), rem).status, rec.handle_webhook(self._hdrs(wh_o, "pull_request", "d-2b"), wh_o).status, tp.is_halted_for(repo=O_REPO), tp.is_halted_for(repo=P_REPO), O_REPO in json.dumps(tp.health_snapshot())), (False, {P_REPO: "reconciled", O_REPO: "reconciled"}, {f"Bearer ghs_{P_IID}_0"}, {f"Bearer ghs_{O_IID}_0"}, "halted", "halted", True, False, False))
        sweep_p, ps = rec.poll_once(force=True), github_app_cli.BackgroundPollStatus(clock=clock); ps.record_sweep_report(sweep_p)  # noqa: E702
        add, unk, wh_o_mis = json.dumps({"action": "added", "installation": {"id": O_IID}, "repositories_added": [{"full_name": O_REPO}]}).encode(), json.dumps({"action": "deleted", "installation": {"id": 999999}}).encode(), json.dumps({"action": "opened", "installation": {"id": P_IID}, "repository": {"id": 2, "full_name": O_REPO}, "pull_request": {"number": 1, "head": {"sha": SHA_B}}}).encode()
        self.assertEqual((sweep_p.halted, {r.repo: r.status for r in sweep_p.repositories}, ps.is_ready, ps.has_degraded_repos, rec.handle_webhook(self._hdrs(add, "installation_repositories", "d-3"), add).status, tp.mapped_installation_id(O_REPO), rec.handle_webhook(self._hdrs(wh_o_mis, "pull_request", "d-3b"), wh_o_mis).status, rec.handle_webhook(self._hdrs(unk, "installation", "d-4"), unk).status, tp.is_halted_for(installation_id=999999), tp.is_halted_for(repo=P_REPO), ReconciliationTask.from_dict(ReconciliationTask.create(repo=O_REPO, pr_number=1, head_sha=SHA_B, source="webhook", installation_id=O_IID).to_dict()).installation_id), (False, {P_REPO: "reconciled", O_REPO: "halted"}, True, True, "ignored_event", O_IID, "halted", "halted", True, False, O_IID))
        base = {github_app_cli.ENV_APP_ID: "12345", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem", github_app_cli.ENV_REPO_ALLOWLIST: f"{P_REPO},{O_REPO}"}; cfg = github_app_cli.build_config_from_env(env={**base, github_app_cli.ENV_INSTALLATION_IDS: f"{P_REPO}={P_IID},{O_REPO}={O_IID}"}); self.assertEqual((github_app_cli.build_config_from_env(env=base).installation_id, cfg.installation_ids, dict(cfg.repo_installations)), (None, (P_IID, O_IID), {P_REPO: P_IID, O_REPO: O_IID}))  # noqa: E702
        for exc_cls, extra in ((RepositoryNotAllowedError, {github_app_cli.ENV_INSTALLATION_IDS: "evil/repo=123"}), (GitHubAppAuthError, {github_app_cli.ENV_INSTALLATION_ID: "bad"})):
            with self.assertRaises(exc_cls): github_app_cli.build_config_from_env(env={**base, **extra})  # noqa: E701
        pin_rec = Reconciler(GitHubAppClient(InstallationTokenProvider(cfg, signer=lambda _: b"sig")), webhook_secret=SECRET); server = github_app_cli.create_webhook_http_server(pin_rec, host="127.0.0.1", port=0); t = threading.Thread(target=server.serve_forever, daemon=True); t.start()  # noqa: E702
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5.0); conn.request("GET", "/readyz"); resp = conn.getresponse(); body = json.loads(resp.read().decode()); conn.close()  # noqa: E702
            self.assertEqual((pin_rec.handle_webhook(self._hdrs(unk, "installation", "d-5"), unk).status, resp.status, body["schema"], body["installations"]["mode"], body["installations"]["installation_count"], P_REPO in json.dumps(body)), ("ignored_event", 200, "code_mower.githubAppHealth.v1", "multi", 2, False))
        finally: server.shutdown(); server.server_close(); t.join(timeout=5.0)  # noqa: E701, E702
