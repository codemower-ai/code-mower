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
        if os.name == "posix" and shutil.which("openssl"):
            return subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"], check=True, capture_output=True).stdout.decode("utf-8")
        raise unittest.SkipTest("neither cryptography nor openssl is available for RS256 test key generation") from None
_FAKE_SECRET, _FAKE_CLIENT_SECRET = "whsec-unit-test-" + "a1b2c3d4", "ghcs-unit-test-" + "z9y8x7w6"
_RW_DOMAINS = json.dumps({"serviceDomains": [{"domain": "gate.example.com"}], "customDomains": []})
def _conversion_payload(app_id: int = 987654) -> bytes:
    return json.dumps({"id": app_id, "slug": "code-mower-cloud-gate", "name": "Code Mower Cloud Gate", "html_url": "https://github.com/apps/code-mower-cloud-gate", "pem": _test_rsa_pem(), "webhook_secret": _FAKE_SECRET, "client_secret": _FAKE_CLIENT_SECRET}).encode("utf-8")
class AppCreateTests(unittest.TestCase):
    def test_dry_run_manifest_schema_least_privilege_and_cloud_gate_env_parity(self) -> None:
        self.assertEqual(app_create.CREDENTIAL_ENV_KEYS, (github_app_cli.ENV_APP_ID, github_app_cli.ENV_APP_SLUG, github_app_cli.ENV_PRIVATE_KEY, github_app_cli.ENV_WEBHOOK_SIGNING_KEY))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", name="My Gate App", org="example-org", sync_railway=True, railway_service="cloud-gate", railway_env="production", apply=False, env={}, home=home)
            self.assertTrue(rep["ok"] and rep["dry_run"] and not rep["env_written"])
            self.assertEqual(rep["github_action_url"], "https://github.com/organizations/example-org/settings/apps/new")
            m = rep["manifest"]
            self.assertEqual((m["name"], m["public"], m["hook_attributes"]), ("My Gate App", False, {"url": "https://gate.example.com/webhook", "active": True}))
            self.assertEqual(m["default_permissions"], {"checks": "read", "issues": "read", "metadata": "read", "pull_requests": "read", "statuses": "read"})
            self.assertEqual(m["default_events"], ["check_run", "check_suite", "issue_comment", "pull_request", "pull_request_review", "status"])
            self.assertEqual(["--skip-deploys" in c for c in rep["railway_sync"]["commands"]], [True, True, True, False])
            self.assertFalse((home / app_create.DEFAULT_OUTPUT_REL).exists())
            self.assertIn("example-org", app_create.render_app_create_text(rep))
            act = app_create.run_app_create(profile="active", allow_checks_write=True, apply=False, env={}, home=home)
            act2 = app_create.run_app_create(profile="active", allow_checks_write=True, apply=False, env={}, home=home)
            self.assertTrue(act["manifest"]["name"].startswith("code-mower-gate-") and act["manifest"]["name"] != act2["manifest"]["name"] and len(act["manifest"]["name"]) <= 34)
            self.assertEqual((act["github_action_url"], act["manifest"]["default_permissions"]), ("https://github.com/settings/apps/new", {"checks": "write", "issues": "read", "metadata": "read", "pull_requests": "read", "statuses": "write"}))
            opt = app_create.run_app_create(profile="active_pr_ops", allow_checks_write=True, allow_contents_read=True, apply=False, env={}, home=home)
            self.assertEqual((opt["manifest"]["default_permissions"], "push" in opt["manifest"]["default_events"]), ({"checks": "write", "contents": "read", "issues": "write", "metadata": "read", "pull_requests": "write", "statuses": "write"}, True))
            am = app_create.run_app_create(profile="active_pr_ops", allow_auto_merge=True, apply=False, env={}, home=home)
            self.assertEqual((am["manifest"]["default_permissions"]["contents"], "push" in am["manifest"]["default_events"]), ("write", True))
            self.assertRaisesRegex(app_create.AppCreateError, "allow-checks-write", app_create.run_app_create, profile="shadow", allow_checks_write=True, env={}, home=home)
            self.assertRaisesRegex(app_create.AppCreateError, "active_pr_ops", app_create.run_app_create, profile="active", allow_contents_read=True, env={}, home=home)
            self.assertRaisesRegex(app_create.AppCreateError, "active_pr_ops", app_create.run_app_create, profile="active", allow_auto_merge=True, env={}, home=home)

    def test_input_validation_preflight_guards_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for bad_url in ("http://gate.example.com/webhook", "http://127.0.0.1:8080/webhook", "https://[::1/webhook", "https://gate.example.com/", "https://gate.example.com/hook", "https://gate.example.com/webhook?x=1", "https://-bad.example.com/webhook", "https://bad..example.com/webhook", "https://bad_host.example.com/webhook", "https://gate.example.com./webhook"):
                self.assertRaises(app_create.AppCreateError, app_create.run_app_create, webhook_url=bad_url, env={}, home=home)
            self.assertEqual(app_create.run_app_create(webhook_url="http://127.0.0.1:8080/webhook", allow_insecure_localhost=True, env={}, home=home)["manifest"]["hook_attributes"]["url"], "http://127.0.0.1:8080/webhook")
            self.assertRaisesRegex(app_create.AppCreateError, "--webhook-url is required", app_create.run_app_create, apply=True, env={}, home=home)
            self.assertRaisesRegex(app_create.AppCreateError, "--railway-service and --railway-env", app_create.run_app_create, sync_railway=True, env={}, home=home)
            self.assertRaisesRegex(app_create.AppCreateError, "--sync-railway", app_create.run_app_create, retry_railway=True, env={}, home=home)
            self.assertRaisesRegex(app_create.AppCreateError, "invalid --org", app_create.run_app_create, org="bad/org", env={}, home=home)
            self.assertRaisesRegex(app_create.AppCreateError, "invalid --port", app_create.run_app_create, port=70000, env={}, home=home)
            self.assertRaisesRegex(app_create.AppCreateError, "1..34", app_create.run_app_create, name="x" * 35, env={}, home=home)
            (real_file := home / "real.env").write_text("OLD=1\n", encoding="utf-8")
            (link_file := home / "link.env").symlink_to(real_file)
            self.assertRaisesRegex(app_create.AppCreateError, "symlink", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=link_file, apply=False, env={}, home=home)
            for trav in (home / "sym/../real.env", f" {home}/sym/../real.env ", " ../real.env "):
                self.assertRaisesRegex(app_create.AppCreateError, "path traversal", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=trav, apply=False, env={}, home=home)
            # Missing RS256 signing backend (no cryptography and no openssl) fails closed BEFORE creating GitHub App.
            with mock.patch.dict("sys.modules", {"cryptography": None, "cryptography.hazmat": None, "cryptography.hazmat.primitives": None, "cryptography.hazmat.primitives.asymmetric": None}), mock.patch.object(app_create.shutil, "which", return_value=None):
                self.assertRaisesRegex(app_create.AppCreateError, "RS256", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "no-crypto.env", apply=True, env={}, home=home)
            with mock.patch.object(app_create.os, "name", "nt"):
                self.assertRaisesRegex(app_create.AppCreateError, "POSIX", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "win.env", apply=True, env={}, home=home)
                self.assertRaisesRegex(app_create.AppCreateError, "POSIX", app_create.load_cloud_gate_env, real_file)
            with mock.patch.object(app_create, "_verify_rs256_prereq"):
                self.assertRaisesRegex(app_create.AppCreateError, "--force", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=real_file, apply=True, env={}, home=home)
                with tempfile.TemporaryDirectory() as outside_tmp:
                    ((out_real := Path(outside_tmp) / "realdir") / "sub").mkdir(parents=True, mode=0o700)
                    (out_sym := Path(outside_tmp) / "symdir").symlink_to(out_real)
                    for target in (out_sym / "cloud-gate.env", out_sym / "sub" / "cloud-gate.env"):
                        self.assertRaisesRegex(app_create.AppCreateError, "symlink", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=target, apply=True, env={}, home=home)
                        self.assertRaisesRegex(app_create.AppCreateError, "symlink", app_create.load_cloud_gate_env, target, home=home)
                self.assertRaisesRegex(app_create.AppCreateError, "directory not found", app_create.run_app_create, output=home / "missing-dir" / "cloud-gate.env", sync_railway=True, retry_railway=True, railway_service="cloud-gate", railway_env="production", apply=False, env={}, home=home)
                self.assertRaisesRegex(app_create.AppCreateError, "--confirm-railway-overwrite", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "a.env", sync_railway=True, railway_service="cloud-gate", railway_env="production", apply=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, _RW_DOMAINS if a[:3] == ["railway", "domain", "list"] else "{}", ""), env={}, home=home)
                self.assertRaisesRegex(app_create.AppCreateError, "refusing --sync-railway", app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "a.env", sync_railway=True, confirm_railway_overwrite=True, railway_service="wrong", railway_env="production", apply=True, run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, json.dumps({"serviceDomains": [{"domain": "other.up.railway.app"}]}), ""), env={}, home=home)
                for k, v in (("CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE", "/run/secrets/k.pem"), ("CODE_MOWER_GITHUB_APP_INSTALLATION_ID", "42"), ("CODE_MOWER_GITHUB_APP_INSTALLATION_IDS", "42,43")):
                    self.assertRaisesRegex(app_create.AppCreateError, k, app_create.run_app_create, webhook_url="https://gate.example.com/webhook", output=home / "a.env", force=True, sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, run=lambda a, _k=k, _v=v, **_kw: subprocess.CompletedProcess(a, 0, _RW_DOMAINS if a[:3] == ["railway", "domain", "list"] else json.dumps({_k: _v}), ""), env={}, home=home)

    def test_csrf_validation_non_ascii_and_conversion_errors(self) -> None:
        self.assertEqual(app_create.validate_callback_query("code=abc_123&state=tok99", expected_state="tok99"), "abc_123")
        for bad_q in ("code=abc&state=wrong", "code=abc", "code=abc&state=t%C3%B6k", "code=../bad&state=tok99"):
            self.assertRaises(app_create.AppCreateError, app_create.validate_callback_query, bad_q, expected_state="tok99")
        self.assertRaisesRegex(app_create.AppCreateError, "HTTP 404", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t: (404, b'{"message":"nope"}', None))
        bad_pem = "\n".join(["-----" + "BEGIN RSA PRIVATE KEY-----", "not-real-rsa-key-data", "-----" + "END RSA PRIVATE KEY-----"]) + "\n"
        ec_pem = "\n".join(["-----" + "BEGIN PRIVATE KEY-----", "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgAAAAAAAAAAAAAAAA", "-----" + "END PRIVATE KEY-----"]) + "\n"
        for bad_p in ("bad", bad_pem, ec_pem):
            self.assertRaisesRegex(app_create.AppCreateError, "PEM", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t, _p=bad_p: (201, json.dumps({"id": 7, "slug": "s", "pem": _p, "webhook_secret": _FAKE_SECRET}).encode(), None))
        for bad_slug in (None, "a" * 40, "bad slug", "my-app[bot]"):
            self.assertRaisesRegex(app_create.AppCreateError, "slug", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t, _s=bad_slug: (201, json.dumps({"id": 7, "slug": _s, "pem": _test_rsa_pem(), "webhook_secret": _FAKE_SECRET}).encode(), None))
        self.assertRaisesRegex(app_create.AppCreateError, "positive integer id", app_create.exchange_manifest_code, "code1", http_post=lambda _u, _h, _t: (201, json.dumps({"id": True, "slug": "s", "pem": _test_rsa_pem(), "webhook_secret": _FAKE_SECRET}).encode(), None))

    def test_apply_loopback_flow_one_time_token_csrf_0600_write_railway_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, out_path, ev, posted, rw_calls, ready_urls = Path(tmp), Path(tmp) / ".config/code-mower/cloud-gate.env", {}, [], [], []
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
                threading.Thread(target=_drive, daemon=True).start()
            def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                if argv[:3] == ["railway", "domain", "list"]: return subprocess.CompletedProcess(argv, 0, _RW_DOMAINS, "")  # noqa: E701
                if argv[:3] == ["railway", "variable", "list"]: return subprocess.CompletedProcess(argv, 0, "{}", "")  # noqa: E701
                rw_calls.append((list(argv), kw.get("input")))
                return subprocess.CompletedProcess(argv, 0, "ok", "")
            path_env = {"PATH": os.environ.get("PATH", "")}
            rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", org="acme-org", output=out_path, sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", timeout=10.0, apply=True, http_post=lambda u, h, _t: (posted.append((u, dict(h))), (201, _conversion_payload(123456), None))[1], run=fake_run, open_browser=lambda _u: False, on_ready=on_ready_drive, env=path_env, home=home)
            self.assertEqual((rep["ok"], rep["dry_run"], rep["env_written"], len(ready_urls), ev["root"], ev["no_tok"], ev["non_ascii_tok"], ev["bad_host"], ev["replay"], ev["bad_state"], ev["non_ascii_state"], ev["ok_status"]), (True, False, True, 1, 404, 403, 403, 403, 403, 400, 400, 200))
            self.assertTrue("form-action https://github.com" in ev["csp"] and ev["action_url"].startswith("https://github.com/organizations/acme-org/settings/apps/new?state="))
            self.assertEqual((posted[0][0], stat.S_IMODE(os.lstat(out_path).st_mode), rep["railway_sync"]["verified_host"]), ("https://api.github.com/app-manifests/valid-code-42/conversions", 0o600, "gate.example.com"))
            env_text = out_path.read_text(encoding="utf-8")
            self.assertTrue("CODE_MOWER_GITHUB_APP_ID=123456\n" in env_text and "CODE_MOWER_GITHUB_APP_SLUG=code-mower-cloud-gate\n" in env_text and 'CODE_MOWER_GITHUB_APP_PRIVATE_KEY="' in env_text and f"CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET={_FAKE_SECRET}\n" in env_text and _FAKE_CLIENT_SECRET not in env_text)
            self.assertEqual(([c[3] for c, _ in rw_calls], ["--skip-deploys" in c for c, _ in rw_calls], [inp for _, inp in rw_calls]), (list(app_create.CREDENTIAL_ENV_KEYS), [True, True, True, False], ["123456", "code-mower-cloud-gate", _test_rsa_pem(), _FAKE_SECRET]))
            pem_snippet = _test_rsa_pem().splitlines()[1][:16]
            for text in (json.dumps(rep), app_create.render_app_create_text(rep), ev["ok_body"], *(" ".join(c) for c, _ in rw_calls)):
                self.assertTrue(_FAKE_SECRET not in text and pem_snippet not in text and _FAKE_CLIENT_SECRET not in text)

    def test_railway_sync_failure_retry_from_saved_env_drift_and_cli_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, out_path, path_env = Path(tmp), Path(tmp) / "cloud-gate.env", {"PATH": os.environ.get("PATH", "")}
            manifest = app_create.build_manifest(name="Test", webhook_url="https://gate.example.com/webhook", redirect_url="http://127.0.0.1:9999/callback")
            with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", manifest, 9999)):
                rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", output=out_path, sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, http_post=lambda _u, _h, _t: (201, _conversion_payload(55), None), run=lambda a, **_kw: subprocess.CompletedProcess(a, 0, _RW_DOMAINS, "") if a[:3] == ["railway", "domain", "list"] else (subprocess.CompletedProcess(a, 0, "{}", "") if a[:3] == ["railway", "variable", "list"] else subprocess.CompletedProcess(a, 1, "", "leaked-railway-stderr-secret")), env=path_env, home=home)
            self.assertTrue(not rep["ok"] and rep["env_written"] and out_path.exists() and "--retry-railway" in rep["remediation"] and "--force" not in rep["remediation"] and "leaked-railway-stderr-secret" not in json.dumps(rep) and _FAKE_SECRET not in json.dumps(rep))
            # Retry rejects mismatched --webhook-url (bound to saved destination), and reuses saved 0600 env file without creating a second App.
            self.assertRaisesRegex(app_create.AppCreateError, "does not match saved", app_create.run_app_create, webhook_url="https://other.example.com/webhook", output=out_path, sync_railway=True, confirm_railway_overwrite=True, retry_railway=True, railway_service="cloud-gate", railway_env="production", apply=True, env=path_env, home=home)
            retry_calls: list[tuple[list[str], object]] = []
            with mock.patch.object(app_create, "_await_manifest_callback", side_effect=AssertionError("must not create a second App")):
                retried = app_create.run_app_create(output=out_path, sync_railway=True, confirm_railway_overwrite=True, retry_railway=True, railway_service="cloud-gate", railway_env="production", apply=True, run=lambda a, **kw: subprocess.CompletedProcess(a, 0, _RW_DOMAINS, "") if a[:3] == ["railway", "domain", "list"] else (subprocess.CompletedProcess(a, 0, "{}", "") if a[:3] == ["railway", "variable", "list"] else (retry_calls.append((list(a), kw.get("input"))), subprocess.CompletedProcess(a, 0, "ok", ""))[1]), env=path_env, home=home)
            self.assertEqual((retried["ok"], retried["reused_env"], retried["env_written"], retried["manifest"], retried["profile"], [c[3] for c, _ in retry_calls], [i for _, i in retry_calls]), (True, True, False, None, None, list(app_create.CREDENTIAL_ENV_KEYS), ["55", "code-mower-cloud-gate", _test_rsa_pem(), _FAKE_SECRET]))
            self.assertNotIn(_FAKE_SECRET, json.dumps(retried))
            (bad_env := home / "bad.env").write_text("SECRET_LEAK_LINE_VAL=1\n", encoding="utf-8"); os.chmod(bad_env, 0o600)  # noqa: E702
            with self.assertRaises(app_create.AppCreateError) as bad_ctx: app_create.load_cloud_gate_env(bad_env)  # noqa: E701
            self.assertNotIn("SECRET_LEAK_LINE_VAL", str(bad_ctx.exception))
            for bad_id in ("²", "9" * 5000):
                (uni_id_env := home / "uni.env").write_text(f"CODE_MOWER_GITHUB_APP_ID={bad_id}\n", encoding="utf-8"); os.chmod(uni_id_env, 0o600)  # noqa: E702
                self.assertRaisesRegex(app_create.AppCreateError, "invalid app id", app_create.load_cloud_gate_env, uni_id_env)
            # Hanging browser opener is bounded by callback timeout and does not block past --timeout.
            hang_ev = threading.Event()
            try:
                self.assertRaisesRegex(app_create.AppCreateError, "timed out", app_create._await_manifest_callback, port=0, name="Test", webhook_url="https://gate.example.com/webhook", org=None, state="st", profile="shadow", allow_checks_write=False, allow_contents_read=False, allow_auto_merge=False, no_browser=False, timeout=0.15, open_browser=lambda _u: hang_ev.wait(5.0), on_ready=None)
            finally: hang_ev.set()  # noqa: E701
            # Conversion failure and post-conversion env write failure both return structured reports with recovery URLs and zero secrets.
            with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", manifest, 9999)):
                cf_rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", org="acme-org", output=home / "fail-conv.env", apply=True, http_post=lambda _u, _h, _t: (502, b"", None), env=path_env, home=home)
            self.assertTrue(not cf_rep["ok"] and not cf_rep["env_written"] and "github.com/organizations/acme-org/settings/apps" in cf_rep["remediation"])
            with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", manifest, 9999)), mock.patch.object(app_create, "write_cloud_gate_env_atomic", side_effect=app_create.AppCreateError("disk full")):
                wf_rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", output=home / "fail-write.env", apply=True, http_post=lambda _u, _h, _t: (201, _conversion_payload(77), None), env=path_env, home=home)
            self.assertTrue(not wf_rep["ok"] and wf_rep["app_created"] and not wf_rep["env_written"] and wf_rep["app"]["app_id"] == 77 and "github.com/apps/code-mower-cloud-gate" in wf_rep["remediation"] and _FAKE_SECRET not in json.dumps(wf_rep))
            # Post-callback Railway drift preserves 0600 env file and refuses variable push.
            dom_calls, drift_sets = [0], []
            def drift_run(a: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                if a[:3] == ["railway", "domain", "list"]:
                    dom_calls[0] += 1
                    return subprocess.CompletedProcess(a, 0, _RW_DOMAINS if dom_calls[0] == 1 else json.dumps({"serviceDomains": [{"domain": "moved.up.railway.app"}]}), "")
                if a[:3] == ["railway", "variable", "list"]: return subprocess.CompletedProcess(a, 0, "{}", "")  # noqa: E701
                drift_sets.append(list(a)); return subprocess.CompletedProcess(a, 0, "", "")  # noqa: E702
            with mock.patch.object(app_create, "_await_manifest_callback", return_value=("code9", manifest, 9999)):
                drift_rep = app_create.run_app_create(webhook_url="https://gate.example.com/webhook", output=home / "drift.env", sync_railway=True, confirm_railway_overwrite=True, railway_service="cloud-gate", railway_env="production", apply=True, http_post=lambda _u, _h, _t: (201, _conversion_payload(56), None), run=drift_run, env=path_env, home=home)
            self.assertTrue(not drift_rep["ok"] and drift_rep["env_written"] and not drift_sets and "--force" not in drift_rep["remediation"] and "--confirm-railway-overwrite" not in drift_rep["remediation"] and (home / "drift.env").exists())
            with mock.patch.dict(os.environ, {"HOME": tmp}):
                with redirect_stdout(out := io.StringIO()): rc = cli.main(["app", "create", "--webhook-url", "https://gate.example.com/webhook", "--json"])  # noqa: E701
                parsed = json.loads(out.getvalue())
                self.assertEqual((rc, parsed["action"], parsed["ok"], parsed["dry_run"]), (0, "app.create", True, True))
                with redirect_stderr(err := io.StringIO()): rc_bad = cli.main(["app", "create", "--webhook-url", "https://[::1/bad"])  # noqa: E701
                self.assertEqual(rc_bad, 1); self.assertIn("malformed", err.getvalue())  # noqa: E702
if __name__ == "__main__": unittest.main()  # noqa: E701
