"""Offline unit tests for `code-mower app create`."""
from __future__ import annotations

import functools, html, io, json, os, re, shutil, stat, subprocess, tempfile, threading, unittest  # noqa: E401
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib import error as urlerror, parse as urlparse, request as urlrequest
from code_mower import app_create, cli
from code_mower.github_app import cli as github_app_cli
@functools.lru_cache(maxsize=1)
def _test_rsa_pem() -> str:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        return rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode("utf-8")
    except Exception:
        if os.name == "posix" and shutil.which("openssl"): return subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"], check=True, capture_output=True).stdout.decode("utf-8")  # noqa: E701
        raise unittest.SkipTest("neither cryptography nor openssl is available for RS256 test key generation") from None
_FAKE_SECRET, _FAKE_CLIENT_SECRET = "whsec-unit-test-" + "a1b2c3d4", "ghcs-unit-test-" + "z9y8x7w6"
_RW_STATUS, _RW_DOMAINS = json.dumps({"id": "proj-1234", "name": "cloud-gate"}), json.dumps({"serviceDomains": [{"domain": "gate.example.com"}], "customDomains": []})
def _rw_mock(vars_json: str = "{}", *, domains_json: str = _RW_DOMAINS, status_json: str = _RW_STATUS, set_rc: int = 0, set_stderr: str = "", sink: list[tuple[list[str], object]] | None = None):
    def _run(a: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        if a[:2] == ["railway", "status"]: return subprocess.CompletedProcess(a, 0, status_json, "")  # noqa: E701
        if a[:3] == ["railway", "domain", "list"]: return subprocess.CompletedProcess(a, 0, domains_json, "")  # noqa: E701
        if a[:3] == ["railway", "variable", "list"]: return subprocess.CompletedProcess(a, 0, vars_json, "")  # noqa: E701
        if sink is not None: sink.append((list(a), kw.get("input")))  # noqa: E701
        return subprocess.CompletedProcess(a, set_rc, "ok" if set_rc == 0 else "", set_stderr)
    return _run
_SHADOW_PERMS = {"checks": "read", "issues": "read", "metadata": "read", "pull_requests": "read", "statuses": "read"}
def _hook_get(url: str = "https://gate.example.com/webhook", insecure_ssl: object = "0", content_type: object = "json"): return lambda u, h, _t: (200, json.dumps({"url": url, **({"content_type": content_type} if content_type is not ... else {}), **({"insecure_ssl": insecure_ssl} if insecure_ssl is not ... else {})}).encode(), None) if (u.endswith("/app/hook/config") and h.get("Authorization", "").startswith("Bearer ")) else (404, b"", None)  # noqa: E704
def _conversion_payload(app_id: int = 987654, *, owner: str = "octocat", owner_type: str = "User", permissions: dict[str, str] | None = None, events: list[str] | None = None, hook_attributes: dict[str, object] | None = ..., ) -> bytes:
    body: dict[str, object] = {"id": app_id, "slug": "code-mower-cloud-gate", "name": "Code Mower Cloud Gate", "html_url": "https://github.com/apps/code-mower-cloud-gate", "owner": {"login": owner, "type": owner_type}, "pem": _test_rsa_pem(), "webhook_secret": _FAKE_SECRET, "client_secret": _FAKE_CLIENT_SECRET, "permissions": _SHADOW_PERMS if permissions is None else permissions, "events": list(app_create.MANIFEST_BASE_EVENTS) if events is None else events}
    if hook_attributes is ...: body["hook_attributes"] = {"url": "https://gate.example.com/webhook", "active": True}  # noqa: E701
    elif hook_attributes is not None: body["hook_attributes"] = hook_attributes  # noqa: E701
    return json.dumps(body).encode("utf-8")
class AppCreateTests(unittest.TestCase):
    def test_dry_run_manifest_schema_least_privilege_and_cloud_gate_env_parity(self) -> None:
        self.assertEqual(app_create.CREDENTIAL_ENV_KEYS, (github_app_cli.ENV_APP_ID, github_app_cli.ENV_APP_SLUG, github_app_cli.ENV_PRIVATE_KEY, github_app_cli.ENV_WEBHOOK_SIGNING_KEY))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", name="My Gate App", org="example-org", sync_railway=True, railway_service="cloud-gate", railway_env="production", apply=False, env={}, home=home)
            self.assertTrue(rep["ok"] and rep["dry_run"] and not rep["env_written"] and rep["github_action_url"] == "https://github.com/organizations/example-org/settings/apps/new" and not (home / app_create.DEFAULT_OUTPUT_REL).exists() and "example-org" in app_create.render_app_create_text(rep))
            m = rep["manifest"]
            self.assertEqual((m["name"], m["public"], m["hook_attributes"], m["default_permissions"], m["default_events"], ["--skip-deploys" in c for c in rep["railway_sync"]["commands"]]), ("My Gate App", False, {"url": "https://gate.example.com/webhook", "active": True}, {"checks": "read", "issues": "read", "metadata": "read", "pull_requests": "read", "statuses": "read"}, ["check_run", "check_suite", "issue_comment", "pull_request", "pull_request_review", "status"], [True, True, True, False]))
            act, act2 = app_create.run_app_create(profile="active", allow_checks_write=True, apply=False, env={}, home=home), app_create.run_app_create(profile="active", allow_checks_write=True, apply=False, env={}, home=home)
            self.assertTrue(act["manifest"]["name"].startswith("code-mower-gate-") and act["manifest"]["name"] != act2["manifest"]["name"] and len(act["manifest"]["name"]) <= 34)
            self.assertEqual((act["github_action_url"], act["manifest"]["default_permissions"]), ("https://github.com/settings/apps/new", {"checks": "write", "issues": "read", "metadata": "read", "pull_requests": "read", "statuses": "write"}))
            opt = app_create.run_app_create(profile="active_pr_ops", allow_checks_write=True, allow_actions_read=True, allow_contents_read=True, apply=False, env={}, home=home)
            self.assertEqual((opt["manifest"]["default_permissions"], "push" in opt["manifest"]["default_events"], "workflow_run" in opt["manifest"]["default_events"]), ({"actions": "read", "checks": "write", "contents": "read", "issues": "write", "metadata": "read", "pull_requests": "write", "statuses": "write"}, True, True))
            am = app_create.run_app_create(profile="active_pr_ops", allow_auto_merge=True, apply=False, env={}, home=home)
            self.assertEqual((am["manifest"]["default_permissions"]["contents"], "push" in am["manifest"]["default_events"]), ("write", True))
            for pat, kw in (("allow-checks-write", {"profile": "shadow", "allow_checks_write": True}), ("active_pr_ops", {"profile": "active", "allow_contents_read": True}), ("active_pr_ops", {"profile": "active", "allow_auto_merge": True})): self.assertRaisesRegex(app_create.AppCreateError, pat, app_create.run_app_create, env={}, home=home, **kw)  # noqa: E701
    def test_input_validation_preflight_guards_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for bad_url in ("http://gate.example.com/webhook", "http://127.0.0.1:8080/webhook", "https://[::1/webhook", "https://gate.example.com/", "https://gate.example.com/hook", "https://gate.example.com/webhook?x=1", "https://gate.example.com/webhook?", "https://gate.example.com/webhook#", "https://-bad.example.com/webhook", "https://bad..example.com/webhook", "https://bad_host.example.com/webhook", "https://gate.example.com./webhook"): self.assertRaises(app_create.AppCreateError, app_create.run_app_create, webhook_url=bad_url, env={}, home=home)  # noqa: E701
            self.assertEqual(app_create.run_app_create(webhook_url="http://127.0.0.1:8080/webhook", allow_insecure_localhost=True, env={}, home=home)["manifest"]["hook_attributes"]["url"], "http://127.0.0.1:8080/webhook")
            for pat, kw in (("--webhook-url is required", {"apply": True}), ("--railway-service and --railway-env", {"sync_railway": True}), ("--sync-railway", {"confirm_railway_overwrite": True}), ("port 443", {"webhook_url": "https://gate.example.com:8443/webhook", "sync_railway": True, "railway_service": "cloud-gate", "railway_env": "production"}), ("port 443", {"webhook_url": "http://127.0.0.1:8080/webhook", "allow_insecure_localhost": True, "sync_railway": True, "railway_service": "cloud-gate", "railway_env": "production"}), ("too long", {"webhook_url": "https://gate.example.com/webhook", "output": home / ("a" * 240)}), ("invalid --org", {"org": "bad/org"}), ("invalid --port", {"port": 70000}), ("1..34", {"name": "x" * 35})): self.assertRaisesRegex(app_create.AppCreateError, pat, app_create.run_app_create, env={}, home=home, **kw)  # noqa: E701
            (real_file := home / "real.env").write_text("OLD=1\n", encoding="utf-8"); (link_file := home / "link.env").symlink_to(real_file)  # noqa: E702
            self.assertRaisesRegex(app_create.AppCreateError, "symlink", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=link_file, apply=False, env={}, home=home)
            self.assertRaisesRegex(app_create.AppCreateError, "--force", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=real_file, apply=False, env={}, home=home)
            self.assertTrue(app_create.run_app_create(webhook_url="https://gate.example.com/webhook", output=real_file, force=True, apply=False, env={}, home=home)["dry_run"])
            for trav in (home / "sym/../real.env", f" {home}/sym/../real.env ", " ../real.env "): self.assertRaisesRegex(app_create.AppCreateError, "path traversal", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=trav, apply=False, env={}, home=home)  # noqa: E701
            with mock.patch.dict("sys.modules", {"cryptography": None, "cryptography.hazmat": None, "cryptography.hazmat.primitives": None, "cryptography.hazmat.primitives.asymmetric": None}), mock.patch.object(app_create.shutil, "which", return_value=None): self.assertRaisesRegex(app_create.AppCreateError, "RS256", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "no-crypto.env", apply=True, env={}, home=home)  # noqa: E701
            with mock.patch.object(app_create.os, "name", "nt"): self.assertRaisesRegex(app_create.AppCreateError, "POSIX", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "win.env", apply=True, env={}, home=home)  # noqa: E701
            with mock.patch.object(app_create, "_verify_rs256_prereq"):
                self.assertRaisesRegex(app_create.AppCreateError, "--force", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=real_file, apply=True, env={}, home=home)
                with tempfile.TemporaryDirectory() as outside_tmp:
                    ((out_real := Path(outside_tmp) / "realdir") / "sub").mkdir(parents=True, mode=0o700); (out_sym := Path(outside_tmp) / "symdir").symlink_to(out_real)  # noqa: E702
                    for target in (out_sym / "cloud-gate.env", out_sym / "sub" / "cloud-gate.env"): self.assertRaisesRegex(app_create.AppCreateError, "symlink", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=target, apply=True, env={}, home=home)  # noqa: E701
                self.assertRaisesRegex(app_create.AppCreateError, "--confirm-railway-overwrite", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "a.env", sync_railway=True, railway_service="cloud-gate", railway_env="production", apply=True, run=_rw_mock(), env={}, home=home)
                self.assertRaisesRegex(app_create.AppCreateError, "refusing --sync-railway", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "a.env", sync_railway=True, confirm_railway_overwrite=True, railway_service="wrong", railway_env="production", apply=True, run=_rw_mock(domains_json=json.dumps({"serviceDomains": [{"domain": "other.up.railway.app"}], "customDomains": [{"domain": "gate.example.com", "status": {"certificateStatus": "CERTIFICATE_STATUS_TYPE_ISSUING", "dnsRecords": [{"status": "DNS_RECORD_STATUS_PENDING"}]}}]})), env={}, home=home)
                self.assertRaisesRegex(app_create.AppCreateError, "railway status", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "a.env", sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, run=_rw_mock(status_json="{}"), env={}, home=home)
                for pat, rw_json in (("CODE_MOWER_GITHUB_APP_ID", {"CODE_MOWER_GITHUB_APP_ID": "123"}), ("CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE", {"CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE": "/run/secrets/k.pem"}), ("CODE_MOWER_GITHUB_APP_INSTALLATION_ID", {"CODE_MOWER_GITHUB_APP_INSTALLATION_ID": "42"}), ("CODE_MOWER_GITHUB_APP_INSTALLATION_IDS", {"CODE_MOWER_GITHUB_APP_INSTALLATION_IDS": "42,43"}), ("CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS", {"CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS": "old-app"}), ("CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS", {"CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS": "old-app[bot]"}), ("CODE_MOWER_GITHUB_APP_API_BASE_URL", {"CODE_MOWER_GITHUB_APP_API_BASE_URL": "https://ghe.example.com/api/v3"}), ("incompatible with least-privilege profile 'shadow'", {"CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ": "1"}), ("--profile active_pr_ops --allow-checks-write --allow-actions-read --allow-auto-merge", {"CODE_MOWER_GITHUB_APP_PROFILE": "active_pr_ops", "CODE_MOWER_GITHUB_APP_ALLOW_CHECKS_WRITE": "1", "CODE_MOWER_GITHUB_APP_ACTIONS_READ": "1", "CODE_MOWER_GITHUB_APP_ALLOW_AUTO_MERGE": "1"}), ("sealed/null", {"CODE_MOWER_GITHUB_APP_PROFILE": None}), ("invalid CODE_MOWER_GITHUB_APP_PROFILE", {"CODE_MOWER_GITHUB_APP_PROFILE": "   "})): self.assertRaisesRegex(app_create.AppCreateError, pat, app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "a.env", force=True, sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, run=_rw_mock(json.dumps(rw_json)), env={}, home=home)  # noqa: E701
                with self.assertRaises(app_create.AppCreateError) as bad_prof_ctx: app_create.run_app_create(webhook_url="https://gate.example.com/webhook", output=home / "a.env", force=True, sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, run=_rw_mock(json.dumps({"CODE_MOWER_GITHUB_APP_PROFILE": "LEAKED_SECRET_PROFILE_VAL"})), env={}, home=home)  # noqa: E701
                self.assertTrue("invalid CODE_MOWER_GITHUB_APP_PROFILE" in str(bad_prof_ctx.exception) and "LEAKED_SECRET_PROFILE_VAL" not in str(bad_prof_ctx.exception))
    def test_csrf_validation_non_ascii_and_conversion_errors(self) -> None:
        self.assertEqual(app_create.validate_callback_query("code=abc_123&state=tok99", expected_state="tok99"), "abc_123")
        for bad_q in ("code=abc&state=wrong", "code=abc", "code=abc&state=t%C3%B6k", "code=../bad&state=tok99", "code=&code=abc&state=tok99", "code=abc&state=&state=tok99"): self.assertRaises(app_create.AppCreateError, app_create.validate_callback_query, bad_q, expected_state="tok99")  # noqa: E701
        self.assertRaisesRegex(app_create.AppCreateError, "HTTP 404", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t: (404, b'{"message":"nope"}', None))
        bad_pem, ec_pem = "\n".join(["-----" + "BEGIN RSA PRIVATE KEY-----", "not-real-rsa-key-data", "-----" + "END RSA PRIVATE KEY-----"]) + "\n", "\n".join(["-----" + "BEGIN PRIVATE KEY-----", "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgAAAAAAAAAAAAAAAA", "-----" + "END PRIVATE KEY-----"]) + "\n"
        base_conv = {"id": 7, "slug": "s", "owner": {"login": "octocat", "type": "User"}, "pem": _test_rsa_pem(), "webhook_secret": _FAKE_SECRET, "permissions": _SHADOW_PERMS, "events": list(app_create.MANIFEST_BASE_EVENTS)}
        for bad_p in ("bad", bad_pem, ec_pem): self.assertRaisesRegex(app_create.AppCreateError, "PEM", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t, _p=bad_p: (201, json.dumps({**base_conv, "pem": _p}).encode(), None))  # noqa: E701
        for bad_slug in (None, "a" * 40, "bad slug", "my-app[bot]"): self.assertRaisesRegex(app_create.AppCreateError, "slug", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t, _s=bad_slug: (201, json.dumps({**base_conv, "slug": _s}).encode(), None))  # noqa: E701
        for bad_perms in (None, {}, {"administration": "write"}): self.assertRaisesRegex(app_create.AppCreateError, "permissions", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t, _p=bad_perms: (201, json.dumps({**base_conv, "permissions": _p}).encode(), None))  # noqa: E701
        for bad_owner in (None, {}, {"login": "", "type": "User"}, {"login": "bad/org", "type": "Organization"}, {"login": "octocat"}, {"login": "octocat", "type": "Bot"}): self.assertRaisesRegex(app_create.AppCreateError, "owner", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t, _o=bad_owner: (201, json.dumps({**base_conv, "owner": _o}).encode(), None))  # noqa: E701
        for bad_ev in (None, "pull_request", [""]): self.assertRaisesRegex(app_create.AppCreateError, "events", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t, _e=bad_ev: (201, json.dumps({**base_conv, "events": _e}).encode(), None))  # noqa: E701
        self.assertRaisesRegex(app_create.AppCreateError, "positive integer id", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t: (201, json.dumps({**base_conv, "id": True}).encode(), None))
    def test_apply_loopback_flow_one_time_token_csrf_0600_write_railway_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, out_path, ev, posted, rw_calls, ready_urls, drive_threads = Path(tmp), Path(tmp) / ".config/code-mower/cloud-gate.env", {}, [], [], [], []
            def _status_of(req: str | urlrequest.Request) -> int:
                try:
                    with urlrequest.urlopen(req, timeout=5.0) as r: return int(r.status)  # noqa: E701
                except urlerror.HTTPError as exc: exc.close(); return int(exc.code)  # noqa: E701, E702
            def on_ready_drive(start_url: str) -> None:
                ready_urls.append(start_url)
                def _drive() -> None:
                    base = start_url.split("/start?", 1)[0]
                    ev.update({"root": _status_of(f"{base}/"), "no_tok": _status_of(f"{base}/start"), "non_ascii_tok": _status_of(f"{base}/start?token=%C3%A9"), "bad_host": _status_of(urlrequest.Request(start_url, headers={"Host": "evil.example.com"}))})
                    with urlrequest.urlopen(start_url, timeout=5.0) as resp: body, ev["csp"] = resp.read().decode("utf-8"), resp.headers.get("Content-Security-Policy")  # noqa: E701
                    ev["replay"] = _status_of(start_url)
                    action_m, manifest_m = re.search(r'action="([^"]+)"', body), re.search(r'name="manifest" value="([^"]+)"', body)
                    assert action_m and manifest_m
                    action_url, manifest_obj = html.unescape(action_m.group(1)), json.loads(html.unescape(manifest_m.group(1)))
                    state, cb_base = urlparse.parse_qs(urlparse.urlsplit(action_url).query)["state"][0], manifest_obj["redirect_url"]
                    ev.update({"action_url": action_url, "bad_state": _status_of(f"{cb_base}?code=evil&state=wrong"), "non_ascii_state": _status_of(f"{cb_base}?code=evil&state=%C3%A9")})
                    with urlrequest.urlopen(f"{cb_base}?code=valid-code-42&state={state}", timeout=5.0) as ok_resp: ev["ok_status"], ev["ok_body"] = ok_resp.status, ok_resp.read().decode("utf-8")  # noqa: E701
                (t := threading.Thread(target=_drive, daemon=True)).start(); drive_threads.append(t)  # noqa: E702
            path_env = {"PATH": os.environ.get("PATH", "")}
            rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", org="acme-org", output=out_path, sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", timeout=10.0, apply=True, http_post=lambda u, h, _t: (posted.append((u, dict(h))), (201, _conversion_payload(123456, owner="acme-org", owner_type="Organization"), None))[1], http_get=_hook_get(), run=_rw_mock(sink=rw_calls), open_browser=lambda _u: False, on_ready=on_ready_drive, env=path_env, home=home)
            for t in drive_threads: t.join(timeout=5.0); self.assertFalse(t.is_alive())  # noqa: E701, E702
            self.assertEqual((rep["ok"], rep["dry_run"], rep["env_written"], len(ready_urls), ev["root"], ev["no_tok"], ev["non_ascii_tok"], ev["bad_host"], ev["replay"], ev["bad_state"], ev["non_ascii_state"], ev["ok_status"]), (True, False, True, 1, 404, 403, 403, 403, 403, 400, 400, 200))
            self.assertTrue("form-action https://github.com" in ev["csp"] and ev["action_url"].startswith("https://github.com/organizations/acme-org/settings/apps/new?state="))
            self.assertEqual((posted[0][0], stat.S_IMODE(os.lstat(out_path).st_mode), rep["railway_sync"]["project"], rep["railway_sync"]["verified_host"]), ("https://api.github.com/app-manifests/valid-code-42/conversions", 0o600, "proj-1234", "gate.example.com"))
            env_text = out_path.read_text(encoding="utf-8")
            self.assertTrue("CODE_MOWER_GITHUB_APP_ID=123456\n" in env_text and "CODE_MOWER_GITHUB_APP_SLUG=code-mower-cloud-gate\n" in env_text and 'CODE_MOWER_GITHUB_APP_PRIVATE_KEY="' in env_text and f"CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET={_FAKE_SECRET}\n" in env_text and _FAKE_CLIENT_SECRET not in env_text)
            self.assertEqual(([c[3] for c, _ in rw_calls], ["--skip-deploys" in c for c, _ in rw_calls], [("--project" in c and "proj-1234" in c) for c, _ in rw_calls], [inp for _, inp in rw_calls]), (list(app_create.CREDENTIAL_ENV_KEYS), [True, True, True, False], [True, True, True, True], ["123456", "code-mower-cloud-gate", _test_rsa_pem(), _FAKE_SECRET]))
            pem_snippet = _test_rsa_pem().splitlines()[1][:16]
            for text in (json.dumps(rep), app_create.render_app_create_text(rep), ev["ok_body"], *(" ".join(c) for c, _ in rw_calls)): self.assertTrue(_FAKE_SECRET not in text and pem_snippet not in text and _FAKE_CLIENT_SECRET not in text)  # noqa: E701
    def test_railway_sync_failure_drift_recovery_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, out_path, path_env = Path(tmp), Path(tmp) / "cloud-gate.env", {"PATH": os.environ.get("PATH", "")}
            manifest = app_create.build_manifest(name="Test", webhook_url="https://gate.example.com/webhook", redirect_url="http://127.0.0.1:9999/callback")
            with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", manifest, 9999)):
                rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", output=out_path, sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, http_post=lambda _u, _h, _t: (201, _conversion_payload(55), None), http_get=_hook_get(), run=_rw_mock(set_rc=1, set_stderr="leaked-railway-stderr-secret"), env=path_env, home=home)
            self.assertTrue(not rep["ok"] and rep["env_written"] and out_path.exists() and str(out_path) in rep["remediation"] and "CODE_MOWER_GITHUB_APP_PRIVATE_KEY" in rep["remediation"] and "leaked-railway-stderr-secret" not in json.dumps(rep) and _FAKE_SECRET not in json.dumps(rep))
            hang_ev = threading.Event()
            try: self.assertRaisesRegex(app_create.AppCreateError, "timed out", app_create._await_manifest_callback, port=0, name="Test", webhook_url="https://gate.example.com/webhook", org=None, state="st", profile="shadow", allow_checks_write=False, allow_actions_read=False, allow_contents_read=False, allow_auto_merge=False, no_browser=False, timeout=0.15, open_browser=lambda _u: hang_ev.wait(5.0), on_ready=None)  # noqa: E701
            finally: hang_ev.set()  # noqa: E701
            with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", manifest, 9999)):
                cf_rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", org="acme-org", output=home / "fail-conv.env", apply=True, http_post=lambda _u, _h, _t: (502, b"", None), env=path_env, home=home)
            self.assertTrue(not cf_rep["ok"] and not cf_rep["env_written"] and "github.com/organizations/acme-org/settings/apps" in cf_rep["remediation"])
            with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", manifest, 9999)), mock.patch.object(app_create, "write_cloud_gate_env_atomic", side_effect=app_create.AppCreateError("disk full")):
                wf_rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", output=home / "fail-write.env", apply=True, http_post=lambda _u, _h, _t: (201, _conversion_payload(77), None), http_get=_hook_get(), env=path_env, home=home)
            self.assertTrue(not wf_rep["ok"] and wf_rep["app_created"] and not wf_rep["env_written"] and wf_rep["app"]["app_id"] == 77 and "github.com/settings/apps/code-mower-cloud-gate" in wf_rep["remediation"] and _FAKE_SECRET not in json.dumps(wf_rep))
            dom_calls, drift_sets = [0], []
            def drift_run(a: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if a[:2] == ["railway", "status"]: return subprocess.CompletedProcess(a, 0, _RW_STATUS, "")  # noqa: E701
                if a[:3] == ["railway", "domain", "list"]: dom_calls[0] += 1; return subprocess.CompletedProcess(a, 0, _RW_DOMAINS if dom_calls[0] == 1 else json.dumps({"serviceDomains": [{"domain": "moved.up.railway.app"}]}), "")  # noqa: E701, E702
                if a[:3] == ["railway", "variable", "list"]: return subprocess.CompletedProcess(a, 0, "{}", "")  # noqa: E701
                drift_sets.append(list(a)); return subprocess.CompletedProcess(a, 0, "", "")  # noqa: E702
            with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", manifest, 9999)):
                drift_rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", output=home / "drift.env", sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, http_post=lambda _u, _h, _t: (201, _conversion_payload(56), None), http_get=_hook_get(), run=drift_run, env=path_env, home=home)
            self.assertTrue(not drift_rep["ok"] and drift_rep["env_written"] and not drift_sets and "do not upload" in drift_rep["remediation"] and (home / "drift.env").exists())
            (existing_env := home / "existing.env").write_text("KEEP_EXISTING_CREDS=1\n", encoding="utf-8"); os.chmod(existing_env, 0o600)  # noqa: E702
            act_manifest = app_create.build_manifest(name="Test", webhook_url="https://gate.example.com/webhook", redirect_url="http://127.0.0.1:9999/callback", profile="active")
            for extra_kw, m_obj, conv_bytes, hget, err_pat, url_pat in (
                ({"profile": "active"}, act_manifest, _conversion_payload(57, permissions=_SHADOW_PERMS), _hook_get(), "differ from requested manifest", "github.com/settings/apps/code-mower-cloud-gate"),
                ({"org": "acme-org"}, manifest, _conversion_payload(58, owner="other-org", owner_type="Organization"), _hook_get(), "does not match requested --org", "github.com/organizations/other-org/settings/apps/code-mower-cloud-gate"),
                ({}, manifest, _conversion_payload(59, owner="acme-org", owner_type="Organization"), _hook_get(), "not a personal user account", "github.com/organizations/acme-org/settings/apps/code-mower-cloud-gate"),
                ({}, manifest, _conversion_payload(60, events=["pull_request"]), _hook_get(), "missing required webhook event", "github.com/settings/apps/code-mower-cloud-gate"),
                ({}, manifest, _conversion_payload(61, hook_attributes={"url": "https://evil.example.com/webhook?tok=SECRET_HOOK_1", "active": True}), _hook_get(), "webhook configuration", "github.com/settings/apps/code-mower-cloud-gate"),
                ({}, manifest, _conversion_payload(62, hook_attributes=None), _hook_get("https://other.example.com/webhook?tok=SECRET_HOOK_2"), "webhook configuration", "github.com/settings/apps/code-mower-cloud-gate"),
                ({"webhook_url": "HTTPS://gate.example.com/webhook"}, manifest, _conversion_payload(63, hook_attributes={"url": "HTTPS://gate.example.com/webhook", "active": True}), _hook_get("HTTPS://gate.example.com/webhook", insecure_ssl="1"), "tls_verify=False", "github.com/settings/apps/code-mower-cloud-gate"),
                ({}, manifest, _conversion_payload(64), _hook_get(insecure_ssl=...), "tls_verify=False", "github.com/settings/apps/code-mower-cloud-gate"),
                ({}, manifest, _conversion_payload(65), _hook_get(content_type="form"), "content_type must be 'json'", "github.com/settings/apps/code-mower-cloud-gate"),
            ):
                rw_pushed: list[tuple[list[str], object]] = []
                with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", m_obj, 9999)):
                    m_rep = app_create.run_app_create(output=existing_env, force=True, sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, http_post=lambda _u, _h, _t, _b=conv_bytes: (201, _b, None), http_get=hget, run=_rw_mock(sink=rw_pushed), env=path_env, home=home, **{"webhook_url": "https://gate.example.com/webhook", **extra_kw})
                self.assertTrue(not m_rep["ok"] and m_rep["app_created"] and not m_rep["env_written"] and not rw_pushed and err_pat in m_rep["error"] and url_pat in m_rep["remediation"] and "rotate the webhook secret" in m_rep["remediation"] and "SECRET_HOOK_" not in json.dumps(m_rep) and existing_env.read_text(encoding="utf-8") == "KEEP_EXISTING_CREDS=1\n")
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                with redirect_stdout(out := io.StringIO()): rc = cli.main(["app", "create", "--webhook-url", "https://gate.example.com/webhook", "--json"])  # noqa: E701
                self.assertEqual((rc, (p := json.loads(out.getvalue()))["action"], p["ok"], p["dry_run"]), (0, "app.create", True, True))
                with redirect_stderr(err := io.StringIO()): rc_bad = cli.main(["app", "create", "--webhook-url", "https://[::1/bad"])  # noqa: E701
                self.assertEqual((rc_bad, "malformed" in err.getvalue()), (1, True))
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as abbrev_exc: cli.main(["app", "create", "--confirm"])  # noqa: E701
                self.assertEqual(abbrev_exc.exception.code, 2)
    def test_port80_default_host_headers_and_snake_case_railway_domains(self) -> None:
        # Port 80 accepts default Host headers without :80; non-80 ports reject portless Host; duplicate Host rejected.
        for hdrs in (["127.0.0.1"], ["localhost"], ["127.0.0.1:80"], ["localhost:80"], ["LOCALHOST"]):
            self.assertTrue(app_create._is_allowed_callback_host(hdrs, 80), hdrs)
        for hdrs, port in ((["127.0.0.1"], 8080), (["localhost"], 8080), (["127.0.0.1:81"], 80), (["evil.example.com"], 80), (["127.0.0.1", "evil.example.com"], 80), ([], 80), (None, 80)):
            self.assertFalse(app_create._is_allowed_callback_host(hdrs, port), (hdrs, port))
        # Verify live callback server rejects portless Host on non-80 ephemeral port and accepts it when bound_port == 80.
        orig_srv = app_create.ThreadingHTTPServer
        class _Port80AddrServer(orig_srv):
            def server_bind(self) -> None:
                super().server_bind()
                self._real_port = self.server_address[1]
                self.server_address = (self.server_address[0], 80)
        cb_res: dict[str, int] = {}
        p80_threads: list[threading.Thread] = []
        def _drive_port80(start_url: str) -> None:
            def _run() -> None:
                real_url = start_url.replace(":80/", f":{srv_ports[0]}/", 1)
                with urlrequest.urlopen(urlrequest.Request(real_url, headers={"Host": "127.0.0.1"}), timeout=5.0) as r:
                    cb_res["start"] = int(r.status)
                    body = r.read().decode("utf-8")
                m = re.search(r'action="([^"]+)"', body)
                assert m
                st = urlparse.parse_qs(urlparse.urlsplit(html.unescape(m.group(1))).query)["state"][0]
                with urlrequest.urlopen(urlrequest.Request(f"http://127.0.0.1:{srv_ports[0]}/callback?code=p80-code&state={st}", headers={"Host": "localhost"}), timeout=5.0) as r2:
                    cb_res["cb"] = int(r2.status)
            t = threading.Thread(target=_run, daemon=True)
            p80_threads.append(t)
            t.start()
        srv_ports: list[int] = []
        class _RecordingPort80Server(_Port80AddrServer):
            def server_bind(self) -> None:
                super().server_bind()
                srv_ports.append(self._real_port)
        with mock.patch.object(app_create, "ThreadingHTTPServer", _RecordingPort80Server):
            try:
                code, _, bport = app_create._await_manifest_callback(port=0, name="Test", webhook_url="https://gate.example.com/webhook", org=None, state="st80", profile="shadow", allow_checks_write=False, allow_actions_read=False, allow_contents_read=False, allow_auto_merge=False, no_browser=True, timeout=5.0, open_browser=None, on_ready=_drive_port80)
            finally:
                for t in p80_threads:
                    t.join(timeout=5.0)
        self.assertEqual(len(p80_threads), 1)
        self.assertFalse(p80_threads[0].is_alive())
        self.assertEqual((code, bport, cb_res.get("start"), cb_res.get("cb")), ("p80-code", 80, 200, 200))
        # Railway snake_case domain & project_id responses (service_domains, custom_domains, certificate_status, dns_records) + alias conflict checks.
        ok_pid, pid, _ = app_create._resolve_railway_project_id(project=None, run=_rw_mock(status_json=json.dumps({"id": "", "project_id": "proj-snake-1"})), env={})
        self.assertEqual((ok_pid, pid), (True, "proj-snake-1"))
        self.assertFalse(app_create._resolve_railway_project_id(project=None, run=_rw_mock(status_json=json.dumps({"projectId": "proj-a", "project_id": "proj-b"})), env={})[0])
        snake_svc = json.dumps({"service_domains": [{"domain": "gate.up.railway.app"}], "custom_domains": []})
        self.assertEqual(app_create._verify_railway_domain("https://gate.up.railway.app/webhook", project="p", service="s", environment="prod", run=_rw_mock(domains_json=snake_svc), env={}), (True, "gate.up.railway.app"))
        snake_custom_ok = json.dumps({"service_domains": [], "custom_domains": [{"domain": "gate.example.com", "status": {"certificate_status": "CERTIFICATE_STATUS_TYPE_VALID", "dns_records": [{"status": "DNS_RECORD_STATUS_PROPAGATED"}]}}]})
        self.assertEqual(app_create._verify_railway_domain("https://gate.example.com/webhook", project="p", service="s", environment="prod", run=_rw_mock(domains_json=snake_custom_ok), env={}), (True, "gate.example.com"))
        for bad_json in (
            json.dumps({"service_domains": [], "custom_domains": [{"domain": "gate.example.com", "status": {"certificate_status": "CERTIFICATE_STATUS_TYPE_ISSUING", "dns_records": [{"status": "DNS_RECORD_STATUS_PROPAGATED"}]}}]}),
            json.dumps({"service_domains": [], "custom_domains": [{"domain": "gate.example.com", "status": {"certificate_status": "CERTIFICATE_STATUS_TYPE_VALID", "dns_records": [{"status": "DNS_RECORD_STATUS_PENDING"}]}}]}),
            json.dumps({"service_domains": [], "custom_domains": [{"domain": "gate.example.com", "status": {"certificateStatus": "CERTIFICATE_STATUS_TYPE_ISSUING", "certificate_status": "CERTIFICATE_STATUS_TYPE_VALID", "dns_records": [{"status": "DNS_RECORD_STATUS_PROPAGATED"}]}}]}),
            json.dumps({"serviceDomains": [], "service_domains": [{"domain": "gate.example.com"}]}),
            json.dumps({"customDomains": [], "custom_domains": [{"domain": "gate.example.com", "status": {"certificate_status": "CERTIFICATE_STATUS_TYPE_VALID", "dns_records": [{"status": "DNS_RECORD_STATUS_PROPAGATED"}]}}]}),
            json.dumps({"service_domains": "not-a-list"}),
            json.dumps({"custom_domains": {}}),
        ):
            self.assertFalse(app_create._verify_railway_domain("https://gate.example.com/webhook", project="p", service="s", environment="prod", run=_rw_mock(domains_json=bad_json), env={})[0], bad_json)
if __name__ == "__main__": unittest.main()  # noqa: E701
