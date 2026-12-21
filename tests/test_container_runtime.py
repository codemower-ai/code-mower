"""Tests for the Linux container runtime, Compose pilot, doctor --container, and Linux runner parity."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import copy
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import yaml

from code_mower import cli as code_mower_cli
from code_mower import config as code_mower_config
from code_mower import container_entrypoint
from code_mower import doctor as code_mower_doctor
from code_mower import gate_health as code_mower_gate_health
from code_mower import init as code_mower_init
from code_mower import package_manifest
from code_mower.doctor_checks import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    ContainerSecretHydrationError,
    DoctorCheck,
    DoctorReport,
    check_container_clock,
    check_container_github_cli,
    check_container_github_identity,
    check_container_hygiene,
    check_container_network,
    check_container_non_root,
    check_container_posture,
    check_container_providers,
    check_container_storage,
    check_runner_launchagent,
    check_runner_workflow_labels,
    doctor_report_payload,
    hydrate_container_secret_env,
    render_doctor_text,
    run_container_doctor,
    sanitize_container_report,
    scrub_container_secrets,
)
from code_mower.doctor_checks.container import (
    _HttpsOnlyRedirectHandler,
    _default_github_http_probe,
)
from code_mower.workflow_actionlint import (
    GeneratedWorkflow,
    actionlint_config_text,
    custom_self_hosted_runner_labels,
    self_hosted_runs_on_labels,
)


ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE_PATH = ROOT / "docker" / "runtime.Dockerfile"
COMPOSE_PATH = ROOT / "docker" / "compose.yaml"
COMPOSE_SECRETS_PATH = ROOT / "docker" / "compose.secrets.yaml"
RUNTIME_DOC_PATH = ROOT / "docs" / "linux-container-runtime.md"
EXAMPLE_CONFIG_PATH = ROOT / "src" / "code_mower" / "templates" / "code-mower.example.yml"
TEMPLATES_ROOT = ROOT / "src" / "code_mower"


def _synthetic_personal_path(leaf: str = "project") -> str:
    return "/" + "Users" + "/alice/" + leaf


def _synthetic_gh_token() -> str:
    return "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6"


def _synthetic_anthropic_key() -> str:
    return "sk-ant-" + "X9Y8Z7W6V5U4T3S2R1Q0P9O8N7M6"


def _synthetic_pem_marker() -> str:
    return "-----BEGIN " + "RSA " + "PRIVATE KEY-----"


class ContainerDoctorUnitTests(unittest.TestCase):
    def test_non_root_pass_root_fail_and_root_group_warning(self) -> None:
        non_root = check_container_non_root(geteuid=lambda: 10001, getegid=lambda: 10001)
        self.assertEqual(non_root.status, STATUS_PASS)
        self.assertTrue(non_root.detail["non_root"])

        as_root = check_container_non_root(geteuid=lambda: 0, getegid=lambda: 0)
        self.assertEqual(as_root.status, STATUS_FAIL)
        self.assertFalse(as_root.detail["non_root"])

        root_gid = check_container_non_root(geteuid=lambda: 10001, getegid=lambda: 0)
        self.assertEqual(root_gid.status, STATUS_WARN)
        self.assertTrue(root_gid.detail["non_root"])

    def test_storage_volume_permissions_ownership_and_symlink_rejection(self) -> None:
        current_uid = os.geteuid()
        current_gid = os.getegid()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            missing = check_container_storage(
                base / "does-not-exist",
                geteuid=lambda: current_uid,
                getegid=lambda: current_gid,
            )
            self.assertEqual(missing.status, STATUS_FAIL)

            good_dir = base / "data"
            good_dir.mkdir(mode=0o750)
            good_dir.chmod(0o750)
            good_stat = good_dir.lstat()
            passed = check_container_storage(
                good_dir,
                geteuid=lambda: good_stat.st_uid,
                getegid=lambda: good_stat.st_gid,
            )
            self.assertEqual(passed.status, STATUS_PASS)
            self.assertTrue(passed.detail["writable"])
            self.assertTrue(passed.detail["owner_matches"])
            self.assertTrue(passed.detail["uid_matches"])
            self.assertTrue(passed.detail["gid_matches"])

            strict_dir = base / "data-700"
            strict_dir.mkdir(mode=0o700)
            strict_dir.chmod(0o700)
            strict_stat = strict_dir.lstat()
            strict_passed = check_container_storage(
                strict_dir,
                geteuid=lambda: strict_stat.st_uid,
                getegid=lambda: strict_stat.st_gid,
            )
            self.assertEqual(strict_passed.status, STATUS_PASS)

            uid_mismatch = check_container_storage(
                good_dir,
                geteuid=lambda: good_stat.st_uid + 999,
                getegid=lambda: good_stat.st_gid,
            )
            self.assertEqual(uid_mismatch.status, STATUS_FAIL)
            self.assertFalse(uid_mismatch.detail["owner_matches"])
            self.assertFalse(uid_mismatch.detail["uid_matches"])
            self.assertTrue(uid_mismatch.detail["gid_matches"])

            gid_mismatch = check_container_storage(
                good_dir,
                geteuid=lambda: good_stat.st_uid,
                getegid=lambda: good_stat.st_gid + 999,
            )
            self.assertEqual(gid_mismatch.status, STATUS_FAIL)
            self.assertFalse(gid_mismatch.detail["owner_matches"])
            self.assertTrue(gid_mismatch.detail["uid_matches"])
            self.assertFalse(gid_mismatch.detail["gid_matches"])
            self.assertIn("GID", gid_mismatch.message)

            for broad_mode in (0o755, 0o770, 0o777):
                broad_dir = base / f"broad-{oct(broad_mode)}"
                broad_dir.mkdir()
                broad_dir.chmod(broad_mode)
                broad_result = check_container_storage(
                    broad_dir,
                    geteuid=lambda: current_uid,
                    getegid=lambda: current_gid,
                )
                self.assertEqual(
                    broad_result.status,
                    STATUS_FAIL,
                    msg=f"expected mode {oct(broad_mode)} to fail closed",
                )
                self.assertIn("too broad", broad_result.message)

            link_dir = base / "symlink-data"
            link_dir.symlink_to(good_dir)
            symlink_result = check_container_storage(
                link_dir,
                geteuid=lambda: current_uid,
                getegid=lambda: current_gid,
            )
            self.assertEqual(symlink_result.status, STATUS_FAIL)
            self.assertIn("symlink", symlink_result.message)

            readonly_dir = base / "readonly"
            readonly_dir.mkdir(mode=0o500)
            readonly_dir.chmod(0o500)
            try:
                if current_uid != 0:
                    ro_result = check_container_storage(
                        readonly_dir,
                        geteuid=lambda: current_uid,
                        getegid=lambda: current_gid,
                    )
                    self.assertEqual(ro_result.status, STATUS_FAIL)
            finally:
                readonly_dir.chmod(0o700)

    def test_clock_bounds_and_skew_thresholds(self) -> None:
        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)

        ok = check_container_clock(now_utc=now)
        self.assertEqual(ok.status, STATUS_PASS)

        ancient = check_container_clock(now_utc=datetime(1999, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(ancient.status, STATUS_FAIL)

        small_skew = check_container_clock(
            now_utc=now,
            reference_utc=now + timedelta(seconds=5),
            max_skew_seconds=30,
        )
        self.assertEqual(small_skew.status, STATUS_PASS)

        warn_skew = check_container_clock(
            now_utc=now,
            reference_utc=now + timedelta(seconds=45),
            max_skew_seconds=30,
        )
        self.assertEqual(warn_skew.status, STATUS_WARN)

        hard_skew = check_container_clock(
            now_utc=now,
            reference_utc=now + timedelta(seconds=600),
            max_skew_seconds=30,
        )
        self.assertEqual(hard_skew.status, STATUS_FAIL)

    def test_network_probe_offline_https_and_date_header_hook(self) -> None:
        skipped, ref = check_container_network(offline=True)
        self.assertEqual(skipped.status, STATUS_SKIP)
        self.assertIsNone(ref)

        hc_skipped, hc_ref = check_container_network(healthcheck=True)
        self.assertEqual(hc_skipped.status, STATUS_SKIP)
        self.assertIsNone(hc_ref)

        # Invalid/non-HTTPS/credential-bearing/whitespace/bad-host URLs must fail closed
        # even in offline/healthcheck mode without invoking the HTTP probe.
        for bad_url in (
            "http://api.github.com",
            "https://[::1",
            "https://bot:secret@api.github.com",
            "https://invalid host",
            "https://api.github.com\r\nX-Inject: 1",
            "https://api.github.com:99999",
            "https://api.github.com:abc",
            "https://api.github.com:0",
            "https://api.github.com:",
            "https://[::1%25eth0]:8443",
            "https://[127.0.0.1]",
            "https://bad$host.example",
            "https://-bad.example",
            "https://api..github.com",
            "https://127.0.0.999",
            "https://api.github.com?foo=bar",
            "https://api.github.com#frag",
        ):
            for mode_kwargs in ({"offline": True}, {"healthcheck": True}, {}):
                bad_check, _ = check_container_network(
                    api_url=bad_url,
                    http_probe=lambda _u, _t: (_ for _ in ()).throw(
                        AssertionError("probe must not be called")
                    ),
                    **mode_kwargs,
                )
                self.assertEqual(
                    bad_check.status,
                    STATUS_FAIL,
                    msg=f"expected STATUS_FAIL for {bad_url!r} with {mode_kwargs!r}",
                )
                self.assertNotIn(bad_url, json.dumps(bad_check.as_dict()))

        # Embedded credentials in URL must be rejected and never echoed.
        secret_pw = "super" + "SecretPass99"
        cred_url = f"https://botuser:{secret_pw}@api.github.com"
        cred_check, _ = check_container_network(api_url=cred_url)
        self.assertEqual(cred_check.status, STATUS_FAIL)
        self.assertIn("credentials", cred_check.message)
        cred_json = json.dumps(cred_check.as_dict())
        self.assertNotIn(secret_pw, cred_json)
        self.assertNotIn("botuser", cred_json)

        # Valid IPv6 literals with ports report sanitized [host]:port endpoints.
        for ipv6_url, expected_endpoint in (
            ("https://[::1]:8443", "https://[::1]:8443"),
            ("https://[2001:db8::1]:8443/api", "https://[2001:db8::1]:8443"),
        ):
            ipv6_check, _ = check_container_network(
                api_url=ipv6_url,
                http_probe=lambda _url, _timeout: (200, None),
            )
            self.assertEqual(ipv6_check.status, STATUS_PASS)
            self.assertEqual(ipv6_check.detail["endpoint"], expected_endpoint)
            ipv6_hc, _ = check_container_network(api_url=ipv6_url, healthcheck=True)
            self.assertEqual(ipv6_hc.status, STATUS_SKIP)
            self.assertEqual(ipv6_hc.detail["endpoint"], expected_endpoint)

        ok_check, ok_ref = check_container_network(
            http_probe=lambda _url, _timeout: (200, "Mon, 01 Jun 2026 12:00:00 GMT"),
        )
        self.assertEqual(ok_check.status, STATUS_PASS)
        self.assertEqual(ok_ref, datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc))

        # Mismatched CODE_MOWER_GITHUB_API_URL must fail closed (even in offline/healthcheck mode),
        # while canonical CODE_MOWER_GITHUB_APP_API_BASE_URL aligns with github_app.cli.
        from code_mower.github_app import cli as github_app_cli

        for mode_kwargs in ({"offline": True}, {"healthcheck": True}, {}):
            mismatch_net, _ = check_container_network(
                environ={"CODE_MOWER_GITHUB_API_URL": "https://ghe.example.com/api/v3"},
                http_probe=lambda _u, _t: (_ for _ in ()).throw(
                    AssertionError("probe must not be called")
                ),
                **mode_kwargs,
            )
            self.assertEqual(mismatch_net.status, STATUS_FAIL)
            self.assertEqual(mismatch_net.detail["mismatched_var"], "CODE_MOWER_GITHUB_API_URL")

        probed_urls: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(mode=0o750)
            data_dir.chmod(0o750)
            data_stat = data_dir.lstat()
            clean_home = Path(tmp) / "home"
            clean_home.mkdir()

            def _capture_probe(url: str, _timeout: int) -> tuple[int, str | None]:
                probed_urls.append(url)
                return 200, None

            ghe_report = run_container_doctor(
                data_dir=data_dir,
                profile="metadata-only",
                posture="shadow",
                environ={
                    "HOME": "/home/codemower",
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                    github_app_cli.ENV_API_BASE_URL: "https://ghe.example.com/api/v3",
                },
                home_dir=clean_home,
                geteuid=lambda: data_stat.st_uid if data_stat.st_uid != 0 else 10001,
                getegid=lambda: data_stat.st_gid if data_stat.st_gid != 0 else 10001,
                http_probe=_capture_probe,
                which=lambda cmd: "/usr/bin/gh" if cmd == "gh" else None,
            )
            ghe_net = next(c for c in ghe_report.checks if c.name == "container.network")
            self.assertEqual(ghe_net.status, STATUS_PASS)
            self.assertEqual(probed_urls, ["https://ghe.example.com/api/v3"])

        def _raise_net(_url: str, _timeout: int) -> tuple[int, str | None]:
            raise OSError("network unreachable")

        demo_down, _ = check_container_network(posture="demonstrator", http_probe=_raise_net)
        self.assertEqual(demo_down.status, STATUS_WARN)

        shadow_down, _ = check_container_network(posture="shadow", http_probe=_raise_net)
        self.assertEqual(shadow_down.status, STATUS_FAIL)

        # HTTP protocol exceptions (InvalidURL, BadStatusLine, HTTPException) must produce
        # structured diagnostics instead of escaping unhandled.
        import http.client

        def _raise_invalid_url(_url: str, _timeout: int) -> tuple[int, str | None]:
            raise http.client.InvalidURL("URL can't contain control characters")

        invalid_url_demo, _ = check_container_network(
            posture="demonstrator",
            http_probe=_raise_invalid_url,
        )
        self.assertEqual(invalid_url_demo.status, STATUS_FAIL)
        self.assertEqual(invalid_url_demo.detail["error_type"], "InvalidURL")

        def _raise_http_proto(_url: str, _timeout: int) -> tuple[int, str | None]:
            raise http.client.BadStatusLine("corrupted status line")

        proto_shadow, _ = check_container_network(
            posture="shadow",
            http_probe=_raise_http_proto,
        )
        self.assertEqual(proto_shadow.status, STATUS_FAIL)
        self.assertEqual(proto_shadow.detail["error_type"], "BadStatusLine")

        proto_demo, _ = check_container_network(
            posture="demonstrator",
            http_probe=_raise_http_proto,
        )
        self.assertEqual(proto_demo.status, STATUS_WARN)
        self.assertEqual(proto_demo.detail["error_type"], "BadStatusLine")

        # HTTPS-only redirect handler must reject https:// -> http:// downgrade redirects
        # and permit valid https:// -> https:// redirects.
        import urllib.error
        import urllib.request

        handler = _HttpsOnlyRedirectHandler()
        req = urllib.request.Request("https://api.github.com/", method="HEAD")
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(req, None, 301, "Moved", {}, "http://api.github.com/")
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(
                req,
                None,
                302,
                "Found",
                {},
                "https://user:pass@api.github.com/",
            )
        allowed = handler.redirect_request(
            req,
            None,
            301,
            "Moved",
            {},
            "https://api.github.com/v2/",
        )
        self.assertIsNotNone(allowed)
        assert allowed is not None
        self.assertEqual(allowed.full_url, "https://api.github.com/v2/")

        # Default probe also verifies final response URL scheme is HTTPS.
        class _FakeResponse:
            def __init__(self, url: str, status: int = 200) -> None:
                self._url = url
                self.status = status
                self.headers = {"Date": "Mon, 01 Jun 2026 12:00:00 GMT"}

            def geturl(self) -> str:
                return self._url

            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        class _FakeOpener:
            def __init__(self, url: str) -> None:
                self._url = url

            def open(self, _req: object, timeout: int = 5) -> _FakeResponse:
                return _FakeResponse(self._url)

        with mock.patch(
            "urllib.request.build_opener",
            return_value=_FakeOpener("http://downgraded.example.com/"),
        ):
            downgraded, _ = check_container_network(
                posture="shadow",
                http_probe=_default_github_http_probe,
            )
        self.assertEqual(downgraded.status, STATUS_FAIL)

        with mock.patch(
            "urllib.request.build_opener",
            return_value=_FakeOpener("https://api.github.com/"),
        ):
            still_https, _ = check_container_network(
                posture="shadow",
                http_probe=_default_github_http_probe,
            )
        self.assertEqual(still_https.status, STATUS_PASS)

    def test_github_identity_postures_secret_files_and_no_secret_echo(self) -> None:
        demo_none = check_container_github_identity(environ={}, posture="demonstrator")
        self.assertEqual(demo_none.status, STATUS_SKIP)

        shadow_none = check_container_github_identity(environ={}, posture="shadow")
        self.assertEqual(shadow_none.status, STATUS_WARN)

        active_none = check_container_github_identity(environ={}, posture="active-supervised")
        self.assertEqual(active_none.status, STATUS_FAIL)

        fake_token = _synthetic_gh_token()
        with_token = check_container_github_identity(
            environ={"GITHUB_TOKEN": fake_token},
            posture="active-supervised",
        )
        self.assertEqual(with_token.status, STATUS_PASS)
        self.assertNotIn(fake_token, json.dumps(with_token.as_dict()))

        incomplete_app = check_container_github_identity(
            environ={"CODE_MOWER_GITHUB_APP_ID": "12345"},
            posture="shadow",
        )
        self.assertEqual(incomplete_app.status, STATUS_FAIL)

        # Canonical GitHub App env var names must stay aligned with github_app.cli.
        from code_mower.github_app import cli as github_app_cli

        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "app.pem"
            key_file.write_text(_synthetic_pem_marker() + "\nbody\n", encoding="utf-8")
            key_file.chmod(0o600)

            # Unprefixed GITHUB_APP_* or *_PRIVATE_KEY_PATH variables must fail closed.
            for legacy_env in (
                {
                    "GITHUB_APP_ID": "12345",
                    "GITHUB_APP_INSTALLATION_ID": "67890",
                    "GITHUB_APP_PRIVATE_KEY_FILE": str(key_file),
                },
                {
                    "GITHUB_APP_ID": "12345",
                    "GITHUB_APP_PRIVATE_KEY_PATH": str(key_file),
                },
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_INSTALLATION_ID: "67890",
                    "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_PATH": str(key_file),
                },
            ):
                mismatched = check_container_github_identity(
                    environ=legacy_env,
                    posture="active-supervised",
                )
                self.assertEqual(mismatched.status, STATUS_FAIL)
                self.assertEqual(mismatched.detail["auth_mode"], "github_app_env_mismatch")

            # Missing or non-positive-integer CODE_MOWER_GITHUB_APP_INSTALLATION_ID must fail closed.
            for bad_install_env in (
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_INSTALLATION_ID: "not-a-number",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_INSTALLATION_ID: "0",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_INSTALLATION_ID: "-42",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
                {
                    github_app_cli.ENV_APP_ID: "invalid app id",
                    github_app_cli.ENV_INSTALLATION_ID: "67890",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
            ):
                bad_install = check_container_github_identity(
                    environ=bad_install_env,
                    posture="active-supervised",
                )
                self.assertEqual(bad_install.status, STATUS_FAIL)
                self.assertEqual(bad_install.detail["auth_mode"], "github_app_incomplete")

            canonical_app_env = {
                github_app_cli.ENV_APP_ID: "12345",
                github_app_cli.ENV_INSTALLATION_ID: "67890",
                github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
            }
            app_ok = check_container_github_identity(
                environ=canonical_app_env,
                posture="active-supervised",
            )
            self.assertEqual(app_ok.status, STATUS_PASS)
            self.assertEqual(app_ok.detail["auth_mode"], "github_app")
            self.assertNotIn("PRIVATE KEY", json.dumps(app_ok.as_dict()))

            # Multi-installation Cloud Gate env (CODE_MOWER_GITHUB_APP_INSTALLATION_IDS) must pass
            # without a single INSTALLATION_ID, while malformed tokens fail closed.
            for good_multi in (
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_INSTALLATION_IDS: "192491933,191490635",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_INSTALLATION_IDS: " 192491933 , 191490635 , 192491933 ",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_INSTALLATION_IDS: "acme/widget=192491933,org/other=191490635",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
                {
                    github_app_cli.ENV_APP_ID: "12345",
                    github_app_cli.ENV_INSTALLATION_ID: "67890",
                    github_app_cli.ENV_INSTALLATION_IDS: "192491933,acme/widget=191490635",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
            ):
                multi_ok = check_container_github_identity(
                    environ=good_multi,
                    posture="active-supervised",
                )
                self.assertEqual(multi_ok.status, STATUS_PASS)
                self.assertEqual(multi_ok.detail["auth_mode"], "github_app")
                self.assertIn(github_app_cli.ENV_INSTALLATION_IDS, multi_ok.detail["configured_sources"])

            for bad_multi in ("abc", "0", "-42", ",123", "123,", "123,,456", "123,0", ",", "badslug=123", "=123", "acme/widget=0", "acme/widget=1,acme/widget=2"):
                for extra in ({}, {github_app_cli.ENV_INSTALLATION_ID: "67890"}):
                    bad_multi_check = check_container_github_identity(
                        environ={
                            github_app_cli.ENV_APP_ID: "12345",
                            github_app_cli.ENV_INSTALLATION_IDS: bad_multi,
                            github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                            **extra,
                        },
                        posture="active-supervised",
                    )
                    self.assertEqual(bad_multi_check.status, STATUS_FAIL, msg=f"bad_multi={bad_multi!r}")
                    self.assertEqual(bad_multi_check.detail["auth_mode"], "github_app_incomplete")

            unprefixed_multi = check_container_github_identity(
                environ={
                    github_app_cli.ENV_APP_ID: "12345",
                    "GITHUB_APP_INSTALLATION_IDS": "192491933,191490635",
                    github_app_cli.ENV_PRIVATE_KEY_FILE: str(key_file),
                },
                posture="active-supervised",
            )
            self.assertEqual(unprefixed_multi.status, STATUS_FAIL)
            self.assertEqual(unprefixed_multi.detail["auth_mode"], "github_app_env_mismatch")

            key_file.chmod(0o440)
            group_ro = check_container_github_identity(
                environ=canonical_app_env,
                posture="active-supervised",
            )
            self.assertEqual(group_ro.status, STATUS_PASS)

            key_file.chmod(0o660)
            group_rw = check_container_github_identity(
                environ=canonical_app_env,
                posture="active-supervised",
            )
            self.assertEqual(group_rw.status, STATUS_FAIL)
            self.assertIn("group-writable or world-accessible", group_rw.message)

            key_file.chmod(0o644)
            world_readable = check_container_github_identity(
                environ=canonical_app_env,
                posture="active-supervised",
            )
            self.assertEqual(world_readable.status, STATUS_FAIL)
            self.assertIn("group-writable or world-accessible", world_readable.message)

    def test_profile_scoped_provider_degradation_emits_no_unrelated_warnings(self) -> None:
        meta_checks = check_container_providers(
            profile="metadata-only",
            posture="demonstrator",
            environ={},
            which=lambda _cmd: None,
        )
        self.assertEqual(len(meta_checks), 1)
        self.assertEqual(meta_checks[0].status, STATUS_PASS)
        self.assertNotIn("codex", meta_checks[0].message.lower())
        self.assertNotIn("claude", meta_checks[0].message.lower())

        codex_only = check_container_providers(
            profile="codex",
            posture="shadow",
            environ={},
            which=lambda _cmd: None,
        )
        self.assertEqual([c.name for c in codex_only], ["container.provider.codex"])
        self.assertEqual(codex_only[0].status, STATUS_WARN)
        self.assertNotIn("claude", json.dumps([c.as_dict() for c in codex_only]).lower())

        # Unselected providers with stale/invalid/permissive/ambiguous *_FILE settings must still
        # fail closed in doctor checks so readiness matches hydrate_container_secret_env() 1:1.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid_claude_file = root / "anthropic_ok"
            valid_claude_file.write_text(_synthetic_anthropic_key() + "\n", encoding="utf-8")
            valid_claude_file.chmod(0o600)

            bad_claude_file = root / "anthropic_bad"
            bad_claude_file.write_text(_synthetic_anthropic_key() + "\n", encoding="utf-8")
            bad_claude_file.chmod(0o644)

            missing_openai_file = root / "missing_openai"

            # Valid unselected *_FILE produces zero extra checks or warnings.
            codex_with_valid_unselected = check_container_providers(
                profile="codex",
                posture="shadow",
                environ={
                    "OPENAI_API_KEY": "sk-proj-" + "validCodex1234567890abcd",
                    "ANTHROPIC_API_KEY_FILE": str(valid_claude_file),
                },
                which=lambda cmd: "/opt/code-mower/providers/bin/codex" if cmd == "codex" else None,
            )
            self.assertEqual(
                [(c.name, c.status) for c in codex_with_valid_unselected],
                [("container.provider.codex", STATUS_PASS)],
            )

            # Invalid/ambiguous unselected *_FILE fails closed across metadata-only and codex profiles.
            for profile_name, bad_env in (
                ("metadata-only", {"OPENAI_API_KEY_FILE": str(missing_openai_file)}),
                ("metadata-only", {"ANTHROPIC_API_KEY_FILE": str(bad_claude_file)}),
                (
                    "metadata-only",
                    {
                        "CODEX_API_KEY": "sk-proj-" + "ambigCodex1234567890abcd",
                        "CODEX_API_KEY_FILE": str(valid_claude_file),
                    },
                ),
                (
                    "codex",
                    {
                        "OPENAI_API_KEY": "sk-proj-" + "validCodex1234567890abcd",
                        "ANTHROPIC_API_KEY_FILE": str(bad_claude_file),
                    },
                ),
                (
                    "codex",
                    {
                        "OPENAI_API_KEY": "sk-proj-" + "validCodex1234567890abcd",
                        "ANTHROPIC_API_KEY": _synthetic_anthropic_key(),
                        "ANTHROPIC_API_KEY_FILE": str(valid_claude_file),
                    },
                ),
            ):
                with self.assertRaises(ContainerSecretHydrationError):
                    hydrate_container_secret_env(bad_env)
                checks_out = check_container_providers(
                    profile=profile_name,
                    posture="demonstrator",
                    environ=bad_env,
                    which=lambda cmd: "/opt/code-mower/providers/bin/codex"
                    if cmd == "codex"
                    else None,
                )
                self.assertTrue(
                    any(c.status == STATUS_FAIL for c in checks_out),
                    msg=f"expected STATUS_FAIL for profile={profile_name} env={bad_env!r}",
                )

            # Also verify run_container_doctor() fails closed for stale *_FILE under metadata-only.
            data_dir = root / "data"
            data_dir.mkdir(mode=0o750)
            data_dir.chmod(0o750)
            data_stat = data_dir.lstat()
            clean_home = root / "home"
            clean_home.mkdir()
            stale_report = run_container_doctor(
                data_dir=data_dir,
                profile="metadata-only",
                posture="demonstrator",
                environ={
                    "HOME": "/home/codemower",
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                    "OPENAI_API_KEY_FILE": str(missing_openai_file),
                },
                home_dir=clean_home,
                geteuid=lambda: data_stat.st_uid if data_stat.st_uid != 0 else 10001,
                getegid=lambda: data_stat.st_gid if data_stat.st_gid != 0 else 10001,
            )
            self.assertEqual(stale_report.status, STATUS_FAIL)

        claude_only_ready = check_container_providers(
            profile="claude",
            posture="active-supervised",
            environ={"ANTHROPIC_API_KEY": _synthetic_anthropic_key()},
            which=lambda cmd: "/opt/code-mower/providers/bin/claude" if cmd == "claude" else None,
        )
        self.assertEqual([c.name for c in claude_only_ready], ["container.provider.claude"])
        self.assertEqual(claude_only_ready[0].status, STATUS_PASS)
        serialized = json.dumps([c.as_dict() for c in claude_only_ready])
        self.assertNotIn("codex", serialized.lower())
        self.assertNotIn(_synthetic_anthropic_key(), serialized)

        both_active_missing = check_container_providers(
            profile="both",
            posture="active-supervised",
            environ={},
            which=lambda _cmd: None,
        )
        self.assertEqual(
            [c.name for c in both_active_missing],
            ["container.provider.codex", "container.provider.claude"],
        )
        self.assertTrue(all(c.status == STATUS_FAIL for c in both_active_missing))

    def test_posture_validation_and_write_conflict_detection(self) -> None:
        for posture in ("demonstrator", "shadow", "active-supervised"):
            ok = check_container_posture(posture=posture, environ={"CODE_MOWER_WRITES_ENABLED": "false"})
            self.assertEqual(ok.status, STATUS_PASS)
            self.assertTrue(ok.detail["human_merge_required"])
            self.assertFalse(ok.detail["active_mutation_loop_included"])

        demo_write = check_container_posture(
            posture="demonstrator",
            environ={"CODE_MOWER_WRITES_ENABLED": "true"},
        )
        self.assertEqual(demo_write.status, STATUS_FAIL)

        shadow_write = check_container_posture(
            posture="shadow",
            environ={"CODE_MOWER_ALLOW_MUTATIONS": "1"},
        )
        self.assertEqual(shadow_write.status, STATUS_FAIL)

        active_write = check_container_posture(
            posture="active-supervised",
            environ={"CODE_MOWER_WRITES_ENABLED": "true"},
        )
        self.assertEqual(active_write.status, STATUS_WARN)

        bad_posture = check_container_posture(posture="autonomous-merge", environ={})
        self.assertEqual(bad_posture.status, STATUS_FAIL)

    def test_hygiene_rejects_baked_oauth_and_personal_host_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clean_home = Path(tmp) / "home"
            clean_home.mkdir()
            clean = check_container_hygiene(
                environ={"HOME": "/home/codemower", "PATH": "/usr/local/bin:/usr/bin:/bin"},
                home_dir=clean_home,
            )
            self.assertEqual(clean.status, STATUS_PASS)

            codex_dir = clean_home / ".codex"
            codex_dir.mkdir()
            (codex_dir / "auth.json").write_text('{"token":"should-never-bake"}', encoding="utf-8")
            gh_dir = clean_home / ".config" / "gh"
            gh_dir.mkdir(parents=True)
            (gh_dir / "hosts.yml").write_text("github.com:\n  oauth_token: secret\n", encoding="utf-8")

            personal_env_path = _synthetic_personal_path("workspace")
            dirty = check_container_hygiene(
                environ={"HOME": personal_env_path, "PATH": "/usr/bin:/bin"},
                home_dir=clean_home,
            )
            self.assertEqual(dirty.status, STATUS_FAIL)
            self.assertIn("codex-oauth-state", dirty.detail["baked_artifacts"])
            self.assertIn("gh-oauth-hosts", dirty.detail["baked_artifacts"])
            self.assertIn("HOME", dirty.detail["personal_path_env_vars"])
            serialized = json.dumps(dirty.as_dict())
            self.assertNotIn(personal_env_path, serialized)
            self.assertNotIn("should-never-bake", serialized)

    def test_privacy_safe_secret_and_path_redaction(self) -> None:
        fake_gh = _synthetic_gh_token()
        fake_ant = _synthetic_anthropic_key()
        fake_pem = _synthetic_pem_marker()
        fake_personal = _synthetic_personal_path("secret-repo")
        sample = (
            f"token={fake_gh} key={fake_ant} header=Bearer abcdef1234567890 "
            f"{fake_pem} path={fake_personal}"
        )
        scrubbed = scrub_container_secrets(sample)
        for leaked in (fake_gh, fake_ant, fake_pem, fake_personal, "abcdef1234567890"):
            self.assertNotIn(leaked, scrubbed)

        raw_report = DoctorReport(
            config_path=fake_personal,
            provider_templates_path="container-runtime",
            profile="codex",
            checks=(
                DoctorCheck(
                    name="container.test",
                    status=STATUS_WARN,
                    message=f"saw {fake_gh} at {fake_personal}",
                    detail={"note": f"{fake_ant} and {fake_pem}"},
                    remediation=f"clean {fake_personal}",
                ),
            ),
        )
        sanitized = sanitize_container_report(raw_report, include_local_paths=False)
        payload_text = json.dumps(doctor_report_payload(sanitized, include_local_paths=False))
        rendered_text = render_doctor_text(sanitized)
        for surface in (payload_text, rendered_text):
            for leaked in (fake_gh, fake_ant, fake_pem, fake_personal):
                self.assertNotIn(leaked, surface)

        # Unrecognized top-level profile containing a secret or personal path must be sanitized.
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(mode=0o750)
            data_dir.chmod(0o750)
            clean_home = Path(tmp) / "home"
            clean_home.mkdir()
            for tainted_profile in (fake_gh, fake_personal):
                for include_paths in (False, True):
                    tainted_report = run_container_doctor(
                        data_dir=data_dir,
                        profile=tainted_profile,
                        posture="demonstrator",
                        environ={"HOME": "/home/codemower", "PATH": "/usr/bin:/bin"},
                        home_dir=clean_home,
                        geteuid=lambda: os.geteuid() if os.geteuid() != 0 else 10001,
                        getegid=lambda: 10001,
                        include_local_paths=include_paths,
                    )
                    json_out = json.dumps(
                        doctor_report_payload(tainted_report, include_local_paths=include_paths)
                    )
                    text_out = render_doctor_text(tainted_report)
                    for surface in (json_out, text_out):
                        self.assertNotIn(tainted_profile.lower(), surface.lower())
                        self.assertNotIn(tainted_profile, surface)

    def test_cli_container_doctor_and_healthcheck_without_repo_config(self) -> None:
        current_uid = os.geteuid()
        current_gid = os.getegid()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "var-lib-code-mower"
            data_dir.mkdir(mode=0o750)
            data_dir.chmod(0o750)
            clean_home = Path(tmp) / "home"
            clean_home.mkdir()
            empty_cwd = Path(tmp) / "no-config-cwd"
            empty_cwd.mkdir()

            env = {
                "HOME": str(clean_home),
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "CODE_MOWER_DATA_DIR": str(data_dir),
                "CODE_MOWER_POSTURE": "demonstrator",
                "CODE_MOWER_CONTAINER_PROFILE": "metadata-only",
                "CODE_MOWER_WRITES_ENABLED": "false",
                "CODE_MOWER_CONTAINER_OFFLINE": "true",
                "GITHUB_TOKEN": _synthetic_gh_token(),
            }

            prev_cwd = Path.cwd()
            try:
                os.chdir(empty_cwd)
                with mock.patch.dict(os.environ, env, clear=True):
                    hc_out = StringIO()
                    with redirect_stdout(hc_out):
                        hc_rc = code_mower_cli.main(
                            ["doctor", "--container", "--healthcheck"]
                        )
                    self.assertEqual(hc_rc, 0 if current_uid != 0 else 1)
                    self.assertIn("container healthcheck:", hc_out.getvalue())

                    json_out = StringIO()
                    with redirect_stdout(json_out):
                        json_rc = code_mower_doctor.main(
                            ["--container", "--offline", "--json"]
                        )
                    self.assertEqual(
                        json_rc,
                        0 if (current_uid != 0 and current_gid != 0) else json_rc,
                    )
                    payload = json.loads(json_out.getvalue())
                    self.assertEqual(payload["profile"], "metadata-only")
                    self.assertNotIn(_synthetic_gh_token(), json_out.getvalue())
                    check_names = {item["name"] for item in payload["checks"]}
                    self.assertTrue(
                        {
                            "container.non_root",
                            "container.storage",
                            "container.clock",
                            "container.network",
                            "container.github_identity",
                            "container.providers",
                            "container.posture",
                            "container.hygiene",
                        }.issubset(check_names)
                    )
            finally:
                os.chdir(prev_cwd)

    def test_cli_online_flag_overrides_container_offline_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(mode=0o750)
            data_dir.chmod(0o750)
            clean_home = Path(tmp) / "home"
            clean_home.mkdir()

            env = {
                "HOME": str(clean_home),
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "CODE_MOWER_DATA_DIR": str(data_dir),
                "CODE_MOWER_POSTURE": "demonstrator",
                "CODE_MOWER_CONTAINER_PROFILE": "metadata-only",
                "CODE_MOWER_WRITES_ENABLED": "false",
                "CODE_MOWER_CONTAINER_OFFLINE": "true",
            }
            probe_calls: list[str] = []

            def _fake_probe(url: str, timeout: int) -> tuple[int, str | None]:
                probe_calls.append(url)
                return 200, "Mon, 01 Jun 2026 12:00:00 GMT"

            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch(
                    "code_mower.doctor_checks.container._default_github_http_probe",
                    side_effect=_fake_probe,
                ),
            ):
                # Default omits --online -> honors CODE_MOWER_CONTAINER_OFFLINE=true.
                out_default = StringIO()
                with redirect_stdout(out_default):
                    code_mower_doctor.main(["--container", "--json"])
                default_checks = {
                    item["name"]: item for item in json.loads(out_default.getvalue())["checks"]
                }
                self.assertEqual(default_checks["container.network"]["status"], STATUS_SKIP)
                self.assertEqual(probe_calls, [])

                # Explicit --online overrides CODE_MOWER_CONTAINER_OFFLINE=true.
                out_online = StringIO()
                with redirect_stdout(out_online):
                    code_mower_doctor.main(["--container", "--online", "--json"])
                online_checks = {
                    item["name"]: item for item in json.loads(out_online.getvalue())["checks"]
                }
                self.assertEqual(online_checks["container.network"]["status"], STATUS_PASS)
                self.assertEqual(len(probe_calls), 1)

                # Explicit --healthcheck --online also overrides CODE_MOWER_CONTAINER_OFFLINE=true.
                out_hc_online = StringIO()
                with redirect_stdout(out_hc_online):
                    code_mower_doctor.main(["--container", "--healthcheck", "--online", "--json"])
                hc_online_checks = {
                    item["name"]: item for item in json.loads(out_hc_online.getvalue())["checks"]
                }
                self.assertEqual(hc_online_checks["container.network"]["status"], STATUS_PASS)
                self.assertEqual(len(probe_calls), 2)

            # Demonstrator with CODE_MOWER_CONTAINER_OFFLINE unset defaults to offline,
            # while explicit --online or CODE_MOWER_CONTAINER_OFFLINE=false still probes.
            env_unset = {k: v for k, v in env.items() if k != "CODE_MOWER_CONTAINER_OFFLINE"}
            probe_calls.clear()
            with (
                mock.patch.dict(os.environ, env_unset, clear=True),
                mock.patch(
                    "code_mower.doctor_checks.container._default_github_http_probe",
                    side_effect=_fake_probe,
                ),
            ):
                out_demo_default = StringIO()
                with redirect_stdout(out_demo_default):
                    code_mower_doctor.main(["--container", "--json"])
                demo_default_checks = {
                    item["name"]: item
                    for item in json.loads(out_demo_default.getvalue())["checks"]
                }
                self.assertEqual(demo_default_checks["container.network"]["status"], STATUS_SKIP)
                self.assertEqual(probe_calls, [])

                out_demo_online = StringIO()
                with redirect_stdout(out_demo_online):
                    code_mower_doctor.main(["--container", "--online", "--json"])
                demo_online_checks = {
                    item["name"]: item
                    for item in json.loads(out_demo_online.getvalue())["checks"]
                }
                self.assertEqual(demo_online_checks["container.network"]["status"], STATUS_PASS)
                self.assertEqual(len(probe_calls), 1)

            env_explicit_false = {**env_unset, "CODE_MOWER_CONTAINER_OFFLINE": "false"}
            with (
                mock.patch.dict(os.environ, env_explicit_false, clear=True),
                mock.patch(
                    "code_mower.doctor_checks.container._default_github_http_probe",
                    side_effect=_fake_probe,
                ),
            ):
                out_demo_env_online = StringIO()
                with redirect_stdout(out_demo_env_online):
                    code_mower_doctor.main(["--container", "--json"])
                demo_env_checks = {
                    item["name"]: item
                    for item in json.loads(out_demo_env_online.getvalue())["checks"]
                }
                self.assertEqual(demo_env_checks["container.network"]["status"], STATUS_PASS)
                self.assertEqual(len(probe_calls), 2)

    def test_run_container_doctor_end_to_end_offline_and_online_date_skew(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(mode=0o750)
            data_dir.chmod(0o750)
            data_stat = data_dir.lstat()
            clean_home = Path(tmp) / "home"
            clean_home.mkdir()

            now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
            report = run_container_doctor(
                data_dir=data_dir,
                profile="codex",
                posture="shadow",
                environ={
                    "HOME": "/home/codemower",
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                    "GITHUB_TOKEN": _synthetic_gh_token(),
                    "OPENAI_API_KEY": "sk-proj-" + "1234567890abcdef1234567890",
                    "CODE_MOWER_WRITES_ENABLED": "false",
                },
                home_dir=clean_home,
                geteuid=lambda: data_stat.st_uid if data_stat.st_uid != 0 else 10001,
                getegid=lambda: data_stat.st_gid if data_stat.st_gid != 0 else 10001,
                now_utc=now,
                http_probe=lambda _url, _timeout: (200, "Mon, 01 Jun 2026 12:01:00 GMT"),
                which=lambda cmd: f"/opt/code-mower/providers/bin/{cmd}"
                if cmd in {"codex", "gh"}
                else None,
            )
            checks_by_name = {check.name: check for check in report.checks}
            self.assertEqual(checks_by_name["container.storage"].status, STATUS_PASS)
            self.assertEqual(checks_by_name["container.network"].status, STATUS_PASS)
            self.assertEqual(checks_by_name["container.clock"].status, STATUS_WARN)
            self.assertEqual(checks_by_name["container.github_cli"].status, STATUS_PASS)
            self.assertEqual(checks_by_name["container.provider.codex"].status, STATUS_PASS)
            self.assertNotIn("container.provider.claude", checks_by_name)

    def test_github_cli_check_and_state_dir_storage_parity(self) -> None:
        # GitHub CLI (gh) is optional in demonstrator, required in shadow and active-supervised.
        self.assertEqual(
            check_container_github_cli(posture="demonstrator", which=lambda _c: None).status,
            STATUS_SKIP,
        )
        for strict_posture in ("shadow", "active-supervised"):
            missing_gh = check_container_github_cli(
                posture=strict_posture,
                which=lambda _c: None,
            )
            self.assertEqual(missing_gh.status, STATUS_FAIL)
            present_gh = check_container_github_cli(
                posture=strict_posture,
                which=lambda cmd: "/usr/bin/gh" if cmd == "gh" else None,
            )
            self.assertEqual(present_gh.status, STATUS_PASS)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(mode=0o750)
            data_dir.chmod(0o750)
            data_stat = data_dir.lstat()
            uid = data_stat.st_uid if data_stat.st_uid != 0 else 10001
            gid = data_stat.st_gid if data_stat.st_gid != 0 else 10001
            clean_home = root / "home"
            clean_home.mkdir()

            # Missing gh fails run_container_doctor() closed in shadow and active-supervised.
            for strict_posture in ("shadow", "active-supervised"):
                no_gh_report = run_container_doctor(
                    data_dir=data_dir,
                    profile="metadata-only",
                    posture=strict_posture,
                    offline=True,
                    environ={
                        "HOME": "/home/codemower",
                        "PATH": "/usr/local/bin:/usr/bin:/bin",
                        "GITHUB_TOKEN": _synthetic_gh_token(),
                        "CODE_MOWER_STATE_DIR": str(data_dir),
                    },
                    home_dir=clean_home,
                    geteuid=lambda: uid,
                    getegid=lambda: gid,
                    which=lambda _c: None,
                )
                checks_by_name = {c.name: c for c in no_gh_report.checks}
                self.assertEqual(checks_by_name["container.github_cli"].status, STATUS_FAIL)
                self.assertEqual(no_gh_report.status, STATUS_FAIL)
                # Identical CODE_MOWER_STATE_DIR does not duplicate container.state_storage.
                self.assertNotIn("container.state_storage", checks_by_name)

            # Distinct valid CODE_MOWER_STATE_DIR passes both storage checks.
            good_state_dir = root / "state_ok"
            good_state_dir.mkdir(mode=0o750)
            good_state_dir.chmod(0o750)
            good_state_report = run_container_doctor(
                data_dir=data_dir,
                profile="metadata-only",
                posture="shadow",
                offline=True,
                environ={
                    "HOME": "/home/codemower",
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                    "GITHUB_TOKEN": _synthetic_gh_token(),
                    "CODE_MOWER_STATE_DIR": str(good_state_dir),
                },
                home_dir=clean_home,
                geteuid=lambda: uid,
                getegid=lambda: gid,
                which=lambda cmd: "/usr/bin/gh" if cmd == "gh" else None,
            )
            good_checks = {c.name: c for c in good_state_report.checks}
            self.assertEqual(good_checks["container.storage"].status, STATUS_PASS)
            self.assertEqual(good_checks["container.state_storage"].status, STATUS_PASS)
            self.assertEqual(good_state_report.status, STATUS_PASS)

            # Missing, symlink, nonexistent-parent traversal, or overly permissive
            # CODE_MOWER_STATE_DIR fails closed even when CODE_MOWER_DATA_DIR is healthy.
            missing_state_dir = root / "missing_state"
            traversal_state_dir = f"{data_dir}/nonexistent/.."
            symlink_state_dir = root / "symlink_state"
            symlink_state_dir.symlink_to(data_dir)
            broad_state_dir = root / "broad_state"
            broad_state_dir.mkdir(mode=0o777)
            broad_state_dir.chmod(0o777)

            for bad_state_dir in (
                missing_state_dir,
                traversal_state_dir,
                symlink_state_dir,
                broad_state_dir,
            ):
                bad_state_report = run_container_doctor(
                    data_dir=data_dir,
                    profile="metadata-only",
                    posture="demonstrator",
                    environ={
                        "HOME": "/home/codemower",
                        "PATH": "/usr/local/bin:/usr/bin:/bin",
                        "CODE_MOWER_STATE_DIR": str(bad_state_dir),
                    },
                    home_dir=clean_home,
                    geteuid=lambda: uid,
                    getegid=lambda: gid,
                )
                bad_checks = {c.name: c for c in bad_state_report.checks}
                self.assertEqual(bad_checks["container.storage"].status, STATUS_PASS)
                self.assertEqual(bad_checks["container.state_storage"].status, STATUS_FAIL)
                self.assertEqual(bad_state_report.status, STATUS_FAIL)

    def test_container_entrypoint_hydrates_secret_files_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gh_secret = _synthetic_gh_token()
            openai_secret = "sk-proj-" + "hydratedOpenAI9876543210"
            codex_secret = "sk-proj-" + "hydratedCodex1234567890"
            anthropic_secret = "sk-ant-" + "hydratedAnthropic55555555"

            gh_file = root / "github_token"
            gh_file.write_text(f"{gh_secret}\r\n", encoding="utf-8")
            gh_file.chmod(0o400)

            openai_file = root / "openai_key"
            openai_file.write_text(f"{openai_secret}\n", encoding="utf-8")
            openai_file.chmod(0o600)

            codex_file = root / "codex_key"
            codex_file.write_text(f"{codex_secret}\n", encoding="utf-8")
            codex_file.chmod(0o440)

            anthropic_file = root / "anthropic_key"
            anthropic_file.write_text(f"{anthropic_secret}\n", encoding="utf-8")
            anthropic_file.chmod(0o600)

            app_pem = root / "github_app.pem"
            app_pem.write_text(_synthetic_pem_marker() + "\nbody\n", encoding="utf-8")
            app_pem.chmod(0o600)

            base_env = {
                "GITHUB_TOKEN_FILE": str(gh_file),
                "OPENAI_API_KEY_FILE": str(openai_file),
                "CODEX_API_KEY_FILE": str(codex_file),
                "ANTHROPIC_API_KEY_FILE": str(anthropic_file),
                "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE": str(app_pem),
            }
            hydrated, targets = hydrate_container_secret_env(base_env)
            self.assertEqual(
                targets,
                ("GITHUB_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY"),
            )
            self.assertEqual(hydrated["GITHUB_TOKEN"], gh_secret)
            self.assertEqual(hydrated["OPENAI_API_KEY"], openai_secret)
            self.assertEqual(hydrated["CODEX_API_KEY"], codex_secret)
            self.assertEqual(hydrated["ANTHROPIC_API_KEY"], anthropic_secret)
            for consumed in (
                "GITHUB_TOKEN_FILE",
                "OPENAI_API_KEY_FILE",
                "CODEX_API_KEY_FILE",
                "ANTHROPIC_API_KEY_FILE",
            ):
                self.assertNotIn(consumed, hydrated)
            # GitHub App private key file is natively read by code_mower.github_app.
            self.assertEqual(
                hydrated["CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE"],
                str(app_pem),
            )

            # Ambiguous VAR + VAR_FILE fails closed in both entrypoint and doctor checks.
            with self.assertRaisesRegex(ContainerSecretHydrationError, "ambiguous"):
                hydrate_container_secret_env(
                    {
                        "GITHUB_TOKEN": gh_secret,
                        "GITHUB_TOKEN_FILE": str(gh_file),
                    }
                )
            ambig_id = check_container_github_identity(
                environ={"GITHUB_TOKEN": gh_secret, "GITHUB_TOKEN_FILE": str(gh_file)},
                posture="active-supervised",
            )
            self.assertEqual(ambig_id.status, STATUS_FAIL)
            self.assertIn("ambiguous", ambig_id.message)

            # Simultaneous CODE_MOWER_GITHUB_APP_PRIVATE_KEY and *_FILE must also fail closed
            # in both hydrate_container_secret_env() and check_container_github_identity().
            ambig_app_env = {
                "CODE_MOWER_GITHUB_APP_ID": "12345",
                "CODE_MOWER_GITHUB_APP_INSTALLATION_ID": "67890",
                "CODE_MOWER_GITHUB_APP_PRIVATE_KEY": _synthetic_pem_marker() + "\ninline\n",
                "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE": str(app_pem),
            }
            with self.assertRaisesRegex(ContainerSecretHydrationError, "ambiguous"):
                hydrate_container_secret_env(ambig_app_env)
            ambig_app_check = check_container_github_identity(
                environ=ambig_app_env,
                posture="active-supervised",
            )
            self.assertEqual(ambig_app_check.status, STATUS_FAIL)
            self.assertIn("ambiguous", ambig_app_check.message)
            self.assertNotIn("PRIVATE KEY", json.dumps(ambig_app_check.as_dict()))

            ambig_provider = check_container_providers(
                profile="codex",
                posture="shadow",
                environ={
                    "OPENAI_API_KEY": openai_secret,
                    "OPENAI_API_KEY_FILE": str(openai_file),
                },
                which=lambda cmd: "/opt/code-mower/providers/bin/codex" if cmd == "codex" else None,
            )
            self.assertEqual(ambig_provider[0].status, STATUS_FAIL)
            self.assertIn("ambiguous", ambig_provider[0].message)

            # Invalid secret files fail closed without leaking values or paths.
            bad_mode = root / "world_readable"
            bad_mode.write_text(gh_secret, encoding="utf-8")
            bad_mode.chmod(0o644)

            empty_file = root / "empty"
            empty_file.write_text("", encoding="utf-8")
            empty_file.chmod(0o600)

            ws_file = root / "whitespace"
            ws_file.write_text("  \n\t\r\n", encoding="utf-8")
            ws_file.chmod(0o600)

            nul_file = root / "nul_secret"
            nul_file.write_bytes(f"{gh_secret}\x00extra".encode("utf-8"))
            nul_file.chmod(0o600)

            symlink_file = root / "symlink_token"
            symlink_file.symlink_to(gh_file)

            missing_file = root / "does_not_exist"

            bad_paths: list[Path] = [
                bad_mode,
                empty_file,
                ws_file,
                nul_file,
                symlink_file,
                missing_file,
            ]
            if hasattr(os, "mkfifo"):
                fifo_path = root / "secret_fifo"
                os.mkfifo(fifo_path, 0o600)
                bad_paths.append(fifo_path)

            for bad_path in bad_paths:
                with self.assertRaises(ContainerSecretHydrationError) as ctx:
                    hydrate_container_secret_env({"GITHUB_TOKEN_FILE": str(bad_path)})
                self.assertNotIn(gh_secret, str(ctx.exception))
                self.assertNotIn(str(bad_path), str(ctx.exception))

            # Entrypoint main() execs code_mower.cli with hydrated env.
            exec_calls: list[tuple[str, list[str], dict[str, str]]] = []

            def _fake_execvpe(file: str, args: list[str], env: dict[str, str]) -> None:
                exec_calls.append((file, list(args), dict(env)))

            rc = container_entrypoint.main(
                ["doctor", "--container", "--healthcheck"],
                environ=base_env,
                execvpe=_fake_execvpe,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(exec_calls), 1)
            self.assertEqual(exec_calls[0][0], sys.executable)
            self.assertEqual(
                exec_calls[0][1],
                [sys.executable, "-m", "code_mower.cli", "doctor", "--container", "--healthcheck"],
            )
            self.assertEqual(exec_calls[0][2]["GITHUB_TOKEN"], gh_secret)
            self.assertNotIn("GITHUB_TOKEN_FILE", exec_calls[0][2])

            # Entrypoint -- <cmd> passes hydrated env to arbitrary commands.
            exec_calls.clear()
            rc_cmd = container_entrypoint.main(
                ["--", "env"],
                environ={"GITHUB_TOKEN_FILE": str(gh_file)},
                execvpe=_fake_execvpe,
            )
            self.assertEqual(rc_cmd, 0)
            self.assertEqual(exec_calls[0][0], "env")
            self.assertEqual(exec_calls[0][1], ["env"])
            self.assertEqual(exec_calls[0][2]["GITHUB_TOKEN"], gh_secret)

            # Entrypoint --standby runs detailed offline readiness check with hydrated env
            # and exits cleanly on stop.
            standby_calls: list[tuple[list[str], dict[str, str]]] = []

            def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                standby_calls.append((list(cmd), dict(kwargs["env"])))  # type: ignore[arg-type]
                return subprocess.CompletedProcess(cmd, 0, stdout="doctor ok\n", stderr="")

            done_event = threading.Event()
            done_event.set()
            standby_out = StringIO()
            with redirect_stdout(standby_out):
                rc_standby = container_entrypoint.main(
                    ["--standby"],
                    environ={"GITHUB_TOKEN_FILE": str(gh_file)},
                    run=_fake_run,
                    wait_event=done_event,
                    install_signals=False,
                )
            self.assertEqual(rc_standby, 0)
            self.assertEqual(len(standby_calls), 1)
            self.assertEqual(
                standby_calls[0][0],
                [sys.executable, "-m", "code_mower.cli", "doctor", "--container", "--offline"],
            )
            self.assertEqual(standby_calls[0][1]["GITHUB_TOKEN"], gh_secret)
            self.assertNotIn("GITHUB_TOKEN_FILE", standby_calls[0][1])

            # Real --standby startup failure must emit failing check IDs on stderr (never secrets).
            standby_fail_err = StringIO()
            with redirect_stderr(standby_fail_err):
                rc_standby_fail = container_entrypoint.main(
                    ["--standby"],
                    environ={
                        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                        "PYTHONPATH": str(ROOT / "src"),
                        "HOME": str(root / "empty_home"),
                        "CODE_MOWER_DATA_DIR": str(root / "missing_data_dir"),
                        "CODE_MOWER_POSTURE": "demonstrator",
                        "CODE_MOWER_CONTAINER_PROFILE": "metadata-only",
                        "GITHUB_TOKEN_FILE": str(gh_file),
                    },
                    install_signals=False,
                )
            self.assertEqual(rc_standby_fail, 1)
            self.assertIn("container.storage", standby_fail_err.getvalue())
            self.assertNotIn(gh_secret, standby_fail_err.getvalue())

            # Entrypoint returns 2 without calling execvpe on hydration failure and never leaks secret.
            exec_calls.clear()
            err_buf = StringIO()
            with redirect_stderr(err_buf):
                rc_fail = container_entrypoint.main(
                    ["doctor", "--container"],
                    environ={"GITHUB_TOKEN_FILE": str(bad_mode)},
                    execvpe=_fake_execvpe,
                )
            self.assertEqual(rc_fail, 2)
            self.assertEqual(exec_calls, [])
            self.assertIn("GITHUB_TOKEN_FILE", err_buf.getvalue())
            self.assertNotIn(gh_secret, err_buf.getvalue())


class ContainerPackagingStaticSecurityTests(unittest.TestCase):
    def test_runtime_dockerfile_security_non_root_healthcheck_and_graceful_shutdown(self) -> None:
        self.assertTrue(DOCKERFILE_PATH.is_file())
        text = DOCKERFILE_PATH.read_text(encoding="utf-8")

        self.assertRegex(text, r"ARG PYTHON_IMAGE=python:3\.12\.\d+-slim-bookworm")
        self.assertRegex(text, r"ARG SETUPTOOLS_VERSION=\d+\.\d+\.\d+")
        self.assertRegex(text, r"ARG PYYAML_VERSION=\d+\.\d+\.\d+")
        self.assertRegex(text, r"ARG PACKAGING_VERSION=\d+\.\d+")
        self.assertIn("--no-build-isolation --no-deps .", text)
        self.assertIn("COPY docs ./docs", text)
        self.assertIn("python -m venv /opt/venv", text)
        self.assertIn("ARG CODE_MOWER_UID=10001", text)
        self.assertIn("ARG CODE_MOWER_GID=10001", text)
        self.assertIn("USER ${CODE_MOWER_UID}:${CODE_MOWER_GID}", text)
        self.assertIn("groupadd --gid", text)
        self.assertIn("codemower", text)
        self.assertIn("/var/lib/code-mower", text)
        self.assertIn('VOLUME ["/var/lib/code-mower"]', text)
        self.assertIn("STOPSIGNAL SIGTERM", text)
        self.assertIn("HEALTHCHECK", text)
        self.assertIn(
            '["python", "-m", "code_mower.container_entrypoint", "doctor", "--container", "--healthcheck"]',
            text,
        )
        self.assertIn('ENTRYPOINT ["python", "-m", "code_mower.container_entrypoint"]', text)
        self.assertIn("CODE_MOWER_DATA_DIR=/var/lib/code-mower", text)
        self.assertIn("CODE_MOWER_STATE_DIR=/var/lib/code-mower", text)
        self.assertIn("CODE_MOWER_WRITES_ENABLED=false", text)
        self.assertIn("/opt/code-mower/providers/bin", text)
        self.assertRegex(text, r"apt-get install[^\n]*[\s\S]*?\bgh\b")

        # Must coexist with docker/gate.Dockerfile without overlap.
        self.assertTrue((ROOT / "docker" / "gate.Dockerfile").is_file())
        self.assertNotEqual(DOCKERFILE_PATH.name, "gate.Dockerfile")

        # Must never copy secrets, git history, or personal home state.
        self.assertNotIn("COPY . .", text)
        self.assertNotIn(".env", text)
        self.assertNotIn(".codex", text)
        self.assertNotIn(".claude", text)

    def test_compose_yaml_profiles_hardening_volume_and_no_active_mutation_loop(self) -> None:
        self.assertTrue(COMPOSE_PATH.is_file())
        raw_text = COMPOSE_PATH.read_text(encoding="utf-8")
        data = yaml.safe_load(raw_text)
        self.assertIsInstance(data, dict)

        services = data["services"]
        expected_services = {
            "operator-demonstrator": "demonstrator",
            "operator-shadow": "shadow",
            "operator-active-supervised": "active-supervised",
        }
        self.assertEqual(set(services), set(expected_services))

        expected_cred_envs = {
            "CODE_MOWER_GITHUB_APP_API_BASE_URL",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "GITHUB_TOKEN_FILE",
            "CODE_MOWER_GITHUB_APP_ID",
            "CODE_MOWER_GITHUB_APP_INSTALLATION_ID",
            "CODE_MOWER_GITHUB_APP_PRIVATE_KEY",
            "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE",
            "OPENAI_API_KEY",
            "OPENAI_API_KEY_FILE",
            "CODEX_API_KEY",
            "CODEX_API_KEY_FILE",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_API_KEY_FILE",
            "CLAUDE_CODE_OAUTH_TOKEN",
        }
        forbidden_unprefixed_app_envs = {
            "CODE_MOWER_GITHUB_API_URL",
            "GITHUB_APP_ID",
            "GITHUB_APP_INSTALLATION_ID",
            "GITHUB_APP_PRIVATE_KEY",
            "GITHUB_APP_PRIVATE_KEY_FILE",
        }
        for service_name, expected_posture in expected_services.items():
            svc = services[service_name]
            self.assertEqual(svc["profiles"], [expected_posture])
            self.assertEqual(svc["user"], "${CODE_MOWER_UID:-10001}:${CODE_MOWER_GID:-10001}")
            self.assertTrue(svc["read_only"])
            self.assertIn("no-new-privileges:true", svc["security_opt"])
            self.assertIn("ALL", svc["cap_drop"])
            self.assertEqual(svc["stop_signal"], "SIGTERM")
            self.assertEqual(svc["restart"], "unless-stopped")
            self.assertEqual(
                svc["entrypoint"],
                ["python", "-m", "code_mower.container_entrypoint"],
            )
            self.assertEqual(svc["command"], ["--standby"])
            self.assertEqual(
                svc["healthcheck"]["test"],
                [
                    "CMD",
                    "python",
                    "-m",
                    "code_mower.container_entrypoint",
                    "doctor",
                    "--container",
                    "--healthcheck",
                ],
            )
            # Base compose must remain env-only friendly (no mandatory host ./secrets bind mount).
            self.assertEqual(svc["volumes"], ["code_mower_data:/var/lib/code-mower"])
            env = svc["environment"]
            self.assertEqual(env["CODE_MOWER_DATA_DIR"], "/var/lib/code-mower")
            self.assertEqual(env["CODE_MOWER_STATE_DIR"], "/var/lib/code-mower")
            self.assertEqual(env["CODE_MOWER_POSTURE"], expected_posture)
            self.assertEqual(str(env["CODE_MOWER_WRITES_ENABLED"]).lower(), "false")
            if expected_posture in {"shadow", "active-supervised"}:
                self.assertTrue(expected_cred_envs.issubset(set(env)))
                self.assertTrue(forbidden_unprefixed_app_envs.isdisjoint(set(env)))

        # Optional compose.secrets.yaml override provides read-only /run/secrets mount.
        self.assertTrue(COMPOSE_SECRETS_PATH.is_file())
        secrets_data = yaml.safe_load(COMPOSE_SECRETS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(
            set(secrets_data["services"]),
            {"operator-shadow", "operator-active-supervised"},
        )
        for svc_name in ("operator-shadow", "operator-active-supervised"):
            mounts = [
                v
                for v in secrets_data["services"][svc_name]["volumes"]
                if isinstance(v, dict) and v.get("target") == "/run/secrets"
            ]
            self.assertEqual(len(mounts), 1)
            self.assertEqual(mounts[0]["type"], "bind")
            self.assertTrue(mounts[0]["read_only"])
            self.assertEqual(mounts[0]["source"], "${CODE_MOWER_SECRETS_DIR:-./secrets}")
            self.assertFalse(mounts[0]["bind"]["create_host_path"])

        self.assertIn("code_mower_data", data["volumes"])
        # Rehearsal commands documented in Compose header.
        for verb in ("Build:", "Start:", "Health:", "Restart:", "Upgrade:", "Rollback:", "Destroy:"):
            self.assertIn(verb, raw_text)


class LinuxRunnerLabelParityTests(unittest.TestCase):
    def _materialize_local_audit_workflow(self, cfg: dict[str, object]) -> str:
        plan = code_mower_init.render_init_plan(
            cfg,
            profile_id="recommended",
            config_path="code-mower.yml",
        )
        workflow_path = code_mower_init.LOCAL_AUDIT_WORKFLOW_PATH
        entry = next(
            item
            for item in plan.data["generated_files"]
            if item.get("path") == workflow_path
        )
        materialized = code_mower_init._materialize_generated_file(
            entry,
            workflow_path,
            Path(workflow_path),
            source_root=TEMPLATES_ROOT,
        )
        return materialized.text

    def test_default_macos_workflow_rendering_unchanged_and_linux_labels_configurable(self) -> None:
        base_cfg = code_mower_config.load_config(EXAMPLE_CONFIG_PATH)
        self.assertEqual(code_mower_config.validate_config(base_cfg), [])

        default_workflow = self._materialize_local_audit_workflow(base_cfg)
        self.assertIn("runs-on: [self-hosted, macOS, code-mower-audit]", default_workflow)
        self.assertEqual(
            custom_self_hosted_runner_labels(
                (GeneratedWorkflow(path=".github/workflows/self-hosted-local-audit.yml", text=default_workflow),)
            ),
            ("code-mower-audit",),
        )

        linux_cfg = copy.deepcopy(base_cfg)
        linux_cfg["owner_surface"]["local_audit_runner_labels"] = [
            "self-hosted",
            "linux",
            "x64",
            "code-mower-linux-audit",
        ]
        linux_cfg["owner_surface"].pop("local_audit_runner_label", None)
        linux_cfg["owner_surface"]["lane_runner_labels"] = [
            "self-hosted",
            "linux",
            "x64",
            "code-mower-linux-lane",
        ]
        self.assertEqual(code_mower_config.validate_config(linux_cfg), [])

        linux_workflow = self._materialize_local_audit_workflow(linux_cfg)
        self.assertIn(
            "runs-on: [self-hosted, linux, x64, code-mower-linux-audit]",
            linux_workflow,
        )
        self.assertNotIn("runs-on: [self-hosted, macOS", linux_workflow)
        self.assertIn(
            'CODE_MOWER_LOCAL_AUDIT_RUNNER_LABEL: "code-mower-linux-audit"',
            linux_workflow,
        )
        self.assertIn(
            'echo "Using Code Mower runner label ${CODE_MOWER_LOCAL_AUDIT_RUNNER_LABEL}"',
            linux_workflow,
        )

        # Runner labels ending in a backslash must not break shell quoting in the rendered step.
        bs_cfg = copy.deepcopy(base_cfg)
        bs_label = "team\\linux\\"
        bs_cfg["owner_surface"].pop("local_audit_runner_label", None)
        bs_cfg["owner_surface"]["local_audit_runner_labels"] = [
            "self-hosted",
            "Linux",
            bs_label,
        ]
        self.assertEqual(code_mower_config.validate_config(bs_cfg), [])
        bs_workflow = self._materialize_local_audit_workflow(bs_cfg)
        bs_parsed = yaml.safe_load(bs_workflow)
        verify_step = next(
            step
            for step in bs_parsed["jobs"]["audit"]["steps"]
            if step.get("name") == "Verify local runner environment"
        )
        self.assertEqual(verify_step["env"]["CODE_MOWER_LOCAL_AUDIT_RUNNER_LABEL"], bs_label)
        bash_check = subprocess.run(
            ["bash", "-n"],
            input=verify_step["run"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(bash_check.returncode, 0, msg=bash_check.stderr)

        label_check = check_runner_workflow_labels(
            config=linux_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,linux,x64,code-mower-linux-audit"},
        )
        self.assertEqual(label_check.status, STATUS_PASS)

        # A macOS runner carrying the custom label must FAIL when workflow requires linux/x64.
        macos_mismatch = check_runner_workflow_labels(
            config=linux_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,macOS,ARM64,code-mower-linux-audit"},
        )
        self.assertEqual(macos_mismatch.status, STATUS_FAIL)
        self.assertEqual(macos_mismatch.detail["missing_labels"], ["linux", "x64"])

        # Mixed Linux-audit + macOS-lane workflows must be evaluated per workflow, not unioned.
        mixed_cfg = copy.deepcopy(linux_cfg)
        mixed_cfg["owner_surface"]["lane_runner_builders"] = ["codex"]
        mixed_cfg["owner_surface"]["lane_runner_labels"] = [
            "self-hosted",
            "macOS",
            "code-mower-lane",
        ]
        self.assertEqual(code_mower_config.validate_config(mixed_cfg), [])

        linux_audit_runner_ok = check_runner_workflow_labels(
            config=mixed_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,linux,x64,code-mower-linux-audit"},
        )
        self.assertEqual(linux_audit_runner_ok.status, STATUS_PASS)

        macos_lane_runner_ok = check_runner_workflow_labels(
            config=mixed_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,macOS,code-mower-lane"},
        )
        self.assertEqual(macos_lane_runner_ok.status, STATUS_PASS)

        macos_claiming_linux_audit = check_runner_workflow_labels(
            config=mixed_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,macOS,code-mower-linux-audit"},
        )
        self.assertEqual(macos_claiming_linux_audit.status, STATUS_FAIL)
        self.assertEqual(macos_claiming_linux_audit.detail["missing_labels"], ["linux", "x64"])

        # Dual-role runner advertising BOTH distinct custom labels must satisfy BOTH roles
        # (Linux runner advertising code-mower-lane too must FAIL reporting missing macOS).
        dual_role_linux_missing_macos = check_runner_workflow_labels(
            config=mixed_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={
                "CODE_MOWER_RUNNER_LABELS": (
                    "self-hosted,linux,x64,code-mower-linux-audit,code-mower-lane"
                )
            },
        )
        self.assertEqual(dual_role_linux_missing_macos.status, STATUS_FAIL)
        self.assertEqual(dual_role_linux_missing_macos.detail["missing_labels"], ["macOS"])

        # Runner with no matching custom labels must FAIL reporting missing labels from closest set.
        no_custom_runner = check_runner_workflow_labels(
            config=mixed_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,linux"},
        )
        self.assertEqual(no_custom_runner.status, STATUS_FAIL)
        self.assertEqual(
            no_custom_runner.detail["missing_labels"],
            ["code-mower-linux-audit", "x64"],
        )

        # Shared custom label across Linux audit and macOS lane workflows must pass on each OS runner.
        shared_cfg = copy.deepcopy(mixed_cfg)
        shared_cfg["owner_surface"]["local_audit_runner_labels"] = [
            "self-hosted",
            "Linux",
            "code-mower",
        ]
        shared_cfg["owner_surface"]["lane_runner_labels"] = [
            "self-hosted",
            "macOS",
            "code-mower",
        ]
        self.assertEqual(code_mower_config.validate_config(shared_cfg), [])

        shared_linux_ok = check_runner_workflow_labels(
            config=shared_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,Linux,code-mower"},
        )
        self.assertEqual(shared_linux_ok.status, STATUS_PASS)

        shared_macos_ok = check_runner_workflow_labels(
            config=shared_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,macOS,code-mower"},
        )
        self.assertEqual(shared_macos_ok.status, STATUS_PASS)

        shared_wrong_os = check_runner_workflow_labels(
            config=shared_cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={"CODE_MOWER_RUNNER_LABELS": "self-hosted,Windows,code-mower"},
        )
        self.assertEqual(shared_wrong_os.status, STATUS_FAIL)
        self.assertEqual(len(shared_wrong_os.detail["missing_labels"]), 1)

        launchagent_linux = check_runner_launchagent(platform="linux")
        self.assertEqual(launchagent_linux.status, STATUS_SKIP)

    def test_numeric_and_boolean_runner_labels_preserve_yaml_string_types(self) -> None:
        cfg = code_mower_config.load_config(EXAMPLE_CONFIG_PATH)
        cfg["owner_surface"].pop("local_audit_runner_label", None)
        cfg["owner_surface"]["local_audit_runner_labels"] = [
            "self-hosted",
            "Linux",
            "code-mower-audit",
            "123",
            "1.0",
            "1e3",
            "08",
            "0o10",
            ".inf",
            ".nan",
            "true",
            "yes",
            "null",
            "2026-01-01",
        ]
        self.assertEqual(code_mower_config.validate_config(cfg), [])

        rendered = self._materialize_local_audit_workflow(cfg)
        self.assertIn(
            'runs-on: [self-hosted, Linux, code-mower-audit, "123", "1.0", "1e3", "08", '
            '"0o10", ".inf", ".nan", "true", "yes", "null", "2026-01-01"]',
            rendered,
        )
        runs_on_line = next(
            line.strip()
            for line in rendered.splitlines()
            if line.strip().startswith("runs-on: [")
        )
        parsed = yaml.safe_load(runs_on_line)["runs-on"]
        self.assertEqual(
            parsed,
            [
                "self-hosted",
                "Linux",
                "code-mower-audit",
                "123",
                "1.0",
                "1e3",
                "08",
                "0o10",
                ".inf",
                ".nan",
                "true",
                "yes",
                "null",
                "2026-01-01",
            ],
        )
        self.assertTrue(all(type(item) is str for item in parsed))

    def test_unicode_and_escaped_yaml_runner_labels_round_trip_with_doctor(self) -> None:
        cfg = code_mower_config.load_config(EXAMPLE_CONFIG_PATH)
        cfg["owner_surface"].pop("local_audit_runner_label", None)
        rocket_label = "linux-\U0001f680"
        cfg["owner_surface"]["local_audit_runner_labels"] = [
            "self-hosted",
            "Linux",
            "équipe-linux",
            "team[linux]",
            rocket_label,
            "1e3",
            "08",
        ]
        self.assertEqual(code_mower_config.validate_config(cfg), [])

        rendered = self._materialize_local_audit_workflow(cfg)
        self.assertIn(f'"{rocket_label}"', rendered)
        self.assertIn('"team[linux]"', rendered)
        extracted = self_hosted_runs_on_labels(rendered)
        self.assertIn(
            ("self-hosted", "Linux", "équipe-linux", "team[linux]", rocket_label, "1e3", "08"),
            extracted,
        )
        self.assertEqual(
            custom_self_hosted_runner_labels(
                (GeneratedWorkflow(path=".github/workflows/local-cli-audits.yml", text=rendered),)
            ),
            ("08", "1e3", rocket_label, "team[linux]", "équipe-linux"),
        )

        # Doctor runner check must match decoded Unicode, supplementary plane, and bracketed labels.
        unicode_check = check_runner_workflow_labels(
            config=cfg,
            profile="recommended",
            config_path=EXAMPLE_CONFIG_PATH,
            repo_root=ROOT,
            source_root=TEMPLATES_ROOT,
            environ={
                "CODE_MOWER_RUNNER_LABELS": (
                    f"self-hosted,Linux,équipe-linux,team[linux],{rocket_label},1e3,08"
                )
            },
        )
        self.assertEqual(unicode_check.status, STATUS_PASS)

        # Gate-health workflow must also preserve supplementary Unicode without surrogate escapes.
        plan = code_mower_init.render_init_plan(
            cfg,
            profile_id="recommended",
            config_path="code-mower.yml",
        )
        gate_health_entry = next(
            item
            for item in plan.data["generated_files"]
            if item.get("path") == code_mower_init.GATE_HEALTH_WORKFLOW_PATH
        )
        gate_health_rendered = code_mower_init._materialize_generated_file(
            gate_health_entry,
            code_mower_init.GATE_HEALTH_WORKFLOW_PATH,
            Path(code_mower_init.GATE_HEALTH_WORKFLOW_PATH),
            source_root=TEMPLATES_ROOT,
        ).text
        self.assertNotIn("\\ud83d", gate_health_rendered.lower())
        self.assertIn(rocket_label, gate_health_rendered)
        gate_health_yaml = yaml.safe_load(gate_health_rendered)
        self.assertEqual(
            gate_health_yaml["env"]["CODE_MOWER_LOCAL_AUDIT_RUNNER_LABELS"],
            f"self-hosted,Linux,équipe-linux,team[linux],{rocket_label},1e3,08",
        )
        self.assertEqual(
            gate_health_yaml["env"]["CODE_MOWER_LOCAL_AUDIT_RUNNER_LABEL"],
            "équipe-linux",
        )

        # Hand-edited unquoted YAML scalars (on/off/08) must NOT be coerced to bool/int.
        hand_edited = (
            "name: hand-edited\n"
            "on: push\n"
            "jobs:\n"
            "  audit:\n"
            "    runs-on: [self-hosted, Linux, on, off, 08]\n"
        )
        self.assertEqual(
            self_hosted_runs_on_labels(hand_edited),
            (("self-hosted", "Linux", "on", "off", "08"),),
        )

        # Block-list YAML with escaped double/single-quoted labels also decodes accurately.
        block_workflow = (
            "jobs:\n"
            "  audit:\n"
            "    runs-on:\n"
            "      - self-hosted\n"
            '      - "\\u00e9quipe-linux"\n'
            '      - "team[linux]"\n'
            f'      - "{rocket_label}"\n'
            '      - "team\\"1"\n'
            "      - 'it''s-ok'\n"
        )
        self.assertEqual(
            self_hosted_runs_on_labels(block_workflow),
            (("self-hosted", "équipe-linux", "team[linux]", rocket_label, 'team"1', "it's-ok"),),
        )

    def test_actionlint_config_text_quotes_yaml_sensitive_runner_labels(self) -> None:
        # Plain ASCII labels stay unquoted so existing actionlint config snapshots remain unchanged.
        default_cfg = actionlint_config_text([])
        self.assertEqual(
            default_cfg,
            "self-hosted-runner:\n  labels:\n    - code-mower-audit\n",
        )
        self.assertEqual(
            actionlint_config_text(["code-mower-linux-audit"]),
            "self-hosted-runner:\n  labels:\n    - code-mower-linux-audit\n",
        )

        # Punctuation, numeric, YAML-keyword, and Unicode labels must serialize as YAML strings.
        rocket_label = "linux-\U0001f680"
        sensitive_labels = [
            "team: linux",
            "1e3",
            "08",
            "team[linux]",
            "on",
            "yes",
            rocket_label,
            "code-mower-linux-audit",
        ]
        rendered_actionlint_cfg = actionlint_config_text(sensitive_labels)
        self.assertIn('    - "team: linux"\n', rendered_actionlint_cfg)
        self.assertIn('    - "1e3"\n', rendered_actionlint_cfg)
        self.assertIn('    - "08"\n', rendered_actionlint_cfg)
        self.assertIn('    - "team[linux]"\n', rendered_actionlint_cfg)
        self.assertIn(f'    - "{rocket_label}"\n', rendered_actionlint_cfg)
        self.assertIn("    - code-mower-linux-audit\n", rendered_actionlint_cfg)

        parsed = yaml.safe_load(rendered_actionlint_cfg)
        self.assertIsInstance(parsed, dict)
        parsed_labels = parsed["self-hosted-runner"]["labels"]
        self.assertIsInstance(parsed_labels, list)
        self.assertTrue(all(type(item) is str for item in parsed_labels))
        self.assertEqual(parsed_labels, sorted(sensitive_labels))

        # End-to-end: rendered workflow with punctuation-sensitive labels -> actionlint config YAML.
        cfg = code_mower_config.load_config(EXAMPLE_CONFIG_PATH)
        cfg["owner_surface"].pop("local_audit_runner_label", None)
        cfg["owner_surface"]["local_audit_runner_labels"] = [
            "self-hosted",
            "Linux",
            "team: linux",
            "1e3",
            "08",
            "team[linux]",
            rocket_label,
        ]
        self.assertEqual(code_mower_config.validate_config(cfg), [])
        rendered_workflow = self._materialize_local_audit_workflow(cfg)
        extracted = custom_self_hosted_runner_labels(
            [
                GeneratedWorkflow(
                    path=".github/workflows/code-mower-local-audit.yml",
                    text=rendered_workflow,
                )
            ]
        )
        e2e_cfg = actionlint_config_text(extracted)
        e2e_parsed = yaml.safe_load(e2e_cfg)
        e2e_labels = e2e_parsed["self-hosted-runner"]["labels"]
        self.assertTrue(all(type(item) is str for item in e2e_labels))
        self.assertEqual(
            e2e_labels,
            sorted(["team: linux", "1e3", "08", "team[linux]", rocket_label]),
        )

        # Keep src/code_mower/workflow_actionlint.py and tools/workflow_actionlint.py byte-identical.
        self.assertEqual(
            (ROOT / "src" / "code_mower" / "workflow_actionlint.py").read_bytes(),
            (ROOT / "tools" / "workflow_actionlint.py").read_bytes(),
        )

    def test_contradictory_local_audit_runner_label_rejected_for_gate_health_consistency(self) -> None:
        cfg = code_mower_config.load_config(EXAMPLE_CONFIG_PATH)
        cfg["owner_surface"]["local_audit_runner_label"] = "code-mower-audit"
        cfg["owner_surface"]["local_audit_runner_labels"] = [
            "self-hosted",
            "linux",
            "x64",
            "code-mower-linux-audit",
        ]
        issues = code_mower_config.validate_config(cfg)
        self.assertTrue(
            any(issue.path == "owner_surface.local_audit_runner_label" for issue in issues)
        )
        with self.assertRaises(code_mower_config.ConfigError):
            code_mower_init.render_init_plan(
                cfg,
                profile_id="recommended",
                config_path="code-mower.yml",
            )

        # Matching singular label succeeds (case-insensitively) and keeps gate-health aligned.
        cfg["owner_surface"]["local_audit_runner_label"] = "CODE-MOWER-LINUX-AUDIT"
        self.assertEqual(code_mower_config.validate_config(cfg), [])
        plan_ci = code_mower_init.render_init_plan(
            cfg,
            profile_id="recommended",
            config_path="code-mower.yml",
        )
        self.assertTrue(plan_ci.data["generated_files"])

        cfg["owner_surface"]["local_audit_runner_label"] = "code-mower-linux-audit"
        self.assertEqual(code_mower_config.validate_config(cfg), [])
        plan = code_mower_init.render_init_plan(
            cfg,
            profile_id="recommended",
            config_path="code-mower.yml",
        )
        gate_health_entry = next(
            item
            for item in plan.data["generated_files"]
            if item.get("path") == code_mower_init.GATE_HEALTH_WORKFLOW_PATH
        )
        self.assertEqual(gate_health_entry["local_audit_runner_label"], "code-mower-linux-audit")
        self.assertEqual(
            gate_health_entry["local_audit_runner_labels_csv"],
            "self-hosted,linux,x64,code-mower-linux-audit",
        )
        gate_health_rendered = code_mower_init._materialize_generated_file(
            gate_health_entry,
            code_mower_init.GATE_HEALTH_WORKFLOW_PATH,
            Path(code_mower_init.GATE_HEALTH_WORKFLOW_PATH),
            source_root=TEMPLATES_ROOT,
        ).text
        self.assertIn(
            'CODE_MOWER_LOCAL_AUDIT_RUNNER_LABELS: "self-hosted,linux,x64,code-mower-linux-audit"',
            gate_health_rendered,
        )
        self.assertIn('--runner-labels "${CODE_MOWER_LOCAL_AUDIT_RUNNER_LABELS}"', gate_health_rendered)

        # Online macOS runner with the same custom label must NOT suppress missing Linux runner alert.
        macos_only_runners = [
            {
                "name": "mac-studio",
                "status": "online",
                "labels": [
                    {"name": "self-hosted"},
                    {"name": "macOS"},
                    {"name": "ARM64"},
                    {"name": "code-mower-linux-audit"},
                ],
            }
        ]
        missing_linux = code_mower_gate_health.runner_alert(
            macos_only_runners,
            "code-mower-linux-audit",
            runner_labels="self-hosted,linux,x64,code-mower-linux-audit",
        )
        self.assertIsNotNone(missing_linux)
        assert missing_linux is not None
        self.assertEqual(missing_linux.key, "runner-missing")

        # Online Linux runner with all required labels clears the alert (case-insensitively).
        linux_runners = macos_only_runners + [
            {
                "name": "linux-worker-1",
                "status": "online",
                "labels": [
                    {"name": "self-hosted"},
                    {"name": "Linux"},
                    {"name": "X64"},
                    {"name": "code-mower-linux-audit"},
                ],
            }
        ]
        self.assertIsNone(
            code_mower_gate_health.runner_alert(
                linux_runners,
                "code-mower-linux-audit",
                runner_labels="self-hosted,linux,x64,code-mower-linux-audit",
            )
        )

    def test_local_audit_runner_labels_require_self_hosted_and_reject_separator_only(self) -> None:
        for invalid_labels in (
            ["linux", "x64", "code-mower-linux-audit"],
            ["ubuntu-latest"],
            ["self-hosted", "linux,x64", "code-mower-linux-audit"],
            ", , ",
            "   ",
            [],
            ["", "  "],
        ):
            cfg = code_mower_config.load_config(EXAMPLE_CONFIG_PATH)
            cfg["owner_surface"].pop("local_audit_runner_label", None)
            cfg["owner_surface"]["local_audit_runner_labels"] = invalid_labels
            issues = code_mower_config.validate_config(cfg)
            self.assertTrue(
                any(
                    issue.path.startswith("owner_surface.local_audit_runner_labels")
                    for issue in issues
                ),
                msg=f"expected validation issue for {invalid_labels!r}, got {issues!r}",
            )
            with self.assertRaises(code_mower_config.ConfigError):
                code_mower_init.render_init_plan(
                    cfg,
                    profile_id="recommended",
                    config_path="code-mower.yml",
                )

        # Mixed commas with empty segments normalize consistently across workflow and gate-health.
        cfg = code_mower_config.load_config(EXAMPLE_CONFIG_PATH)
        cfg["owner_surface"].pop("local_audit_runner_label", None)
        cfg["owner_surface"]["local_audit_runner_labels"] = "self-hosted, , linux, code-mower-linux-audit, "
        self.assertEqual(code_mower_config.validate_config(cfg), [])
        plan = code_mower_init.render_init_plan(
            cfg,
            profile_id="recommended",
            config_path="code-mower.yml",
        )
        gate_health_entry = next(
            item
            for item in plan.data["generated_files"]
            if item.get("path") == code_mower_init.GATE_HEALTH_WORKFLOW_PATH
        )
        self.assertEqual(
            gate_health_entry["local_audit_runner_labels_csv"],
            "self-hosted,linux,code-mower-linux-audit",
        )
        rendered = self._materialize_local_audit_workflow(cfg)
        self.assertIn("runs-on: [self-hosted, linux, code-mower-linux-audit]", rendered)

    def test_unsafe_local_audit_runner_labels_rejected_by_config_validation(self) -> None:
        bad_cfg = code_mower_config.load_config(EXAMPLE_CONFIG_PATH)
        bad_cfg["owner_surface"]["local_audit_runner_labels"] = [
            "self-hosted",
            "linux",
            "$(whoami)",
        ]
        issues = code_mower_config.validate_config(bad_cfg)
        self.assertTrue(
            any(issue.path.startswith("owner_surface.local_audit_runner_labels") for issue in issues)
        )


class ContainerDocsAndPackagingTests(unittest.TestCase):
    def test_canonical_doc_registered_and_distinguishes_postures(self) -> None:
        self.assertTrue(RUNTIME_DOC_PATH.is_file())
        doc_text = RUNTIME_DOC_PATH.read_text(encoding="utf-8")
        for keyword in (
            "demonstrator",
            "shadow",
            "active-supervised",
            "build",
            "up -d",
            "healthcheck",
            "restart",
            "Upgrade",
            "Roll back",
            "down -v",
            "local_audit_runner_labels",
        ):
            self.assertIn(keyword, doc_text)

        docs_manifest = (ROOT / "docs" / "docs-manifest.yml").read_text(encoding="utf-8")
        self.assertIn("path: docs/linux-container-runtime.md", docs_manifest)

        docs_readme = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
        self.assertIn("linux-container-runtime.md", docs_readme)

        packaged_targets = {target for _, target, _ in package_manifest.PACKAGE_FILES}
        for target in (
            "src/code_mower/container_entrypoint.py",
            "src/code_mower/doctor_checks/container.py",
            "docs/linux-container-runtime.md",
            "docker/runtime.Dockerfile",
            "docker/compose.yaml",
            "docker/compose.secrets.yaml",
        ):
            self.assertIn(target, packaged_targets)

        committed_manifest = json.loads(
            (ROOT / "code-mower-package-manifest.json").read_text(encoding="utf-8")
        )
        committed_targets = {entry["target"] for entry in committed_manifest["files_written"]}
        for target in (
            "src/code_mower/container_entrypoint.py",
            "src/code_mower/doctor_checks/container.py",
            "docs/linux-container-runtime.md",
            "docker/runtime.Dockerfile",
            "docker/compose.yaml",
            "docker/compose.secrets.yaml",
        ):
            self.assertIn(target, committed_targets)

        pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('dependencies = ["PyYAML>=6.0", "packaging>=23.2"]', pyproject_text)
        self.assertIn('"docs/linux-container-runtime.md"', pyproject_text)

        manifest_in = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn("include docker/runtime.Dockerfile", manifest_in)
        self.assertIn("include docker/compose.yaml", manifest_in)
        self.assertIn("include docker/compose.secrets.yaml", manifest_in)

        package_static_text = (ROOT / "src" / "code_mower" / "package_static.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('"include docker/runtime.Dockerfile"', package_static_text)
        self.assertIn('"include docker/compose.yaml"', package_static_text)
        self.assertIn('"include docker/compose.secrets.yaml"', package_static_text)


if __name__ == "__main__":
    unittest.main()
