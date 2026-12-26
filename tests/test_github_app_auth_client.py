"""Auth, JWT/token lifecycle, client boundary, ETag, and rate-limit tests for the GitHub App service."""

from __future__ import annotations

import http.client
import io
import json
import os
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from typing import Any

from tests._github_app_test_helpers import (
    HAS_CRYPTOGRAPHY,
    HAS_OPENSSL,
    SHA_A,
    SHA_B,
    SHA_C,
    WEBHOOK_HMAC_FIXTURE,
    FakeClock,
    FakeGitHubServer,
    _b64url_decode,
    _dummy_signer,
    _generate_ephemeral_rsa_pair,
    _json_response,
    _make_config,
    _token_response,
    _verify_rs256_signature,
)

from code_mower.github_app import (
    GATE_STATUS_CONTEXT,
    PROFILE_ACTIVE,
    PROFILE_SHADOW,
    GitHubAPIError,
    GitHubAppAuthError,
    GitHubAppClient,
    GitHubAppRateLimitError,
    InstallationPermissionError,
    InstallationRevokedError,
    InstallationTokenProvider,
    MutationsHaltedError,
    PermissionProfileError,
    RawHttpResponse,
    Reconciler,
    RepositoryNotAllowedError,
    cli as github_app_cli,
    mint_app_jwt,
    strip_disallowed_fields,
)


class AuthAndTokenLifecycleTests(unittest.TestCase):
    @unittest.skipUnless(
        HAS_CRYPTOGRAPHY or (HAS_OPENSSL and os.name == "posix"),
        "requires cryptography or POSIX openssl for RS256 signing test",
    )
    def test_mint_app_jwt_real_rs256_signature_verifies(self) -> None:
        priv_pem, pub_pem = _generate_ephemeral_rsa_pair()
        now = 1_770_000_000
        token = mint_app_jwt("98765", priv_pem, now=now, ttl_seconds=540)

        parts = token.split(".")
        self.assertEqual(len(parts), 3)
        header = json.loads(_b64url_decode(parts[0]))
        payload = json.loads(_b64url_decode(parts[1]))
        self.assertEqual(header, {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(payload, {"iat": now - 60, "exp": now + 540, "iss": "98765"})

        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        sig = _b64url_decode(parts[2])
        self.assertTrue(_verify_rs256_signature(signing_input, sig, pub_pem))

        if HAS_OPENSSL and os.name == "posix":
            openssl_token = mint_app_jwt(
                "98765", priv_pem, now=now, ttl_seconds=540, backend="openssl"
            )
            o_parts = openssl_token.split(".")
            self.assertTrue(
                _verify_rs256_signature(
                    f"{o_parts[0]}.{o_parts[1]}".encode("ascii"),
                    _b64url_decode(o_parts[2]),
                    pub_pem,
                )
            )

    def test_mint_app_jwt_rejects_invalid_ttl_and_pem(self) -> None:
        with self.assertRaises(GitHubAppAuthError):
            mint_app_jwt("123", "not-a-pem", now=1_770_000_000)
        with self.assertRaises(GitHubAppAuthError):
            mint_app_jwt("123", "", now=1_770_000_000, ttl_seconds=601, signer=_dummy_signer)
        with self.assertRaises(GitHubAppAuthError):
            mint_app_jwt("", "", now=1_770_000_000, signer=_dummy_signer)

    @unittest.skipUnless(os.name == "posix", "POSIX /dev/fd pipe test")
    def test_openssl_pipe_signing_launches_subprocess_before_writing_large_pem(self) -> None:
        from unittest import mock
        from code_mower.github_app import auth as gh_auth

        # Construct a 28 KiB PEM-like payload (safely within 32 KiB cap) to confirm
        # Popen is started BEFORE writing and the writer thread drains concurrently.
        pem_head = "-----" + "BEGIN PRIVATE KEY" + "-----\n"
        pem_foot = "\n-----" + "END PRIVATE KEY" + "-----\n"
        large_pem = pem_head + ("A" * 28_000) + pem_foot
        expected_bytes = (large_pem.strip() + "\n").encode("utf-8")
        observed: dict[str, Any] = {}

        class FakePopen:
            def __init__(self, cmd: list[str], **kwargs: Any) -> None:
                observed["cmd"] = cmd
                pass_fds = kwargs.get("pass_fds", ())
                self.read_fd = os.dup(pass_fds[0])
                self.returncode = 0

            def communicate(
                self,
                input: bytes | None = None,  # noqa: A002
                timeout: float | None = None,
            ) -> tuple[bytes, bytes]:
                del timeout
                observed["input"] = input
                chunks: list[bytes] = []
                try:
                    while True:
                        chunk = os.read(self.read_fd, 4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                finally:
                    os.close(self.read_fd)
                observed["pem_read"] = b"".join(chunks)
                return b"mock-rs256-sig", b""

        with mock.patch.object(gh_auth.subprocess, "Popen", FakePopen):
            sig = gh_auth.sign_rs256(b"hdr.payload", large_pem, backend="openssl")

        self.assertEqual(sig, b"mock-rs256-sig")
        self.assertEqual(observed["input"], b"hdr.payload")
        self.assertEqual(observed["pem_read"], expected_bytes)

    def test_token_caching_and_proactive_refresh_before_expiry_without_pat(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        requests: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []
        counter = {"n": 0}

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del timeout
            counter["n"] += 1
            parsed = json.loads(body.decode("utf-8")) if body else {}
            requests.append((method, url, dict(headers), parsed))
            expires = datetime.fromtimestamp(clock() + 3600, tz=timezone.utc)
            return _token_response(
                token=f"ghs_inst_token_{counter['n']}",
                expires_at=expires,
                permissions=dict(PROFILE_ACTIVE.required_permissions),
            )

        config = _make_config(profile_name="active", repos=("acme/alpha", "acme/beta"))
        provider = InstallationTokenProvider(
            config, transport=transport, signer=_dummy_signer, clock=clock
        )

        # First call exchanges JWT for downscoped installation token.
        tok1 = provider.get_token()
        self.assertEqual(tok1.token, "ghs_inst_token_1")
        self.assertEqual(provider.token_refresh_count, 1)
        self.assertNotIn("ghs_inst_token_1", repr(tok1))
        self.assertNotIn("unused-when-signer-injected", repr(config))
        self.assertEqual(requests[0][3]["repositories"], ["alpha", "beta"])
        self.assertEqual(
            requests[0][3]["permissions"], dict(PROFILE_ACTIVE.required_permissions)
        )

        # Still fresh (30 minutes later): cached token reused.
        clock.advance(1800)
        tok2 = provider.get_token()
        self.assertEqual(tok2.token, "ghs_inst_token_1")
        self.assertEqual(provider.token_refresh_count, 1)

        # Within refresh skew (300s remaining): proactively refreshes.
        clock.advance(1505)
        tok3 = provider.get_token()
        self.assertEqual(tok3.token, "ghs_inst_token_2")
        self.assertEqual(provider.token_refresh_count, 2)

    def test_installation_revocation_halts_mutations_and_surfaces_single_owner_action(self) -> None:
        clock = FakeClock()
        calls = {"count": 0}

        def revoked_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            calls["count"] += 1
            return _json_response(403, {"message": "This installation has been suspended"})

        provider = InstallationTokenProvider(
            _make_config(profile_name="active"),
            transport=revoked_transport,
            signer=_dummy_signer,
            clock=clock,
        )

        with self.assertRaises(InstallationRevokedError) as first_ctx:
            provider.get_token()
        self.assertTrue(provider.is_halted)
        diag = first_ctx.exception.diagnostic
        self.assertEqual(diag.reason, "credentials_unavailable")
        self.assertEqual(diag.http_status, 403)
        self.assertIn("installation 789012", diag.owner_action)

        # Subsequent call fails closed immediately WITHOUT making another network request
        # and returns the exact same deduplicated owner-action diagnostic.
        with self.assertRaises(MutationsHaltedError) as second_ctx:
            provider.get_token()
        self.assertEqual(calls["count"], 1)
        self.assertEqual(second_ctx.exception.diagnostic, diag)

        # Explicit owner recovery clears halt.
        provider.reset_after_owner_recovery()
        self.assertFalse(provider.is_halted)
        self.assertIsNone(provider.owner_action)

    def test_token_exchange_rate_limit_403_does_not_halt_provider(self) -> None:
        clock = FakeClock()
        phase = {"step": 0}

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            phase["step"] += 1
            if phase["step"] == 1:
                return _json_response(
                    403,
                    {"message": "You have exceeded a secondary rate limit."},
                    headers={"retry-after": "5"},
                )
            if phase["step"] == 2:
                return _json_response(
                    403,
                    {"message": "API rate limit exceeded"},
                    headers={"x-ratelimit-remaining": "0"},
                )
            if phase["step"] == 3:
                return _token_response(
                    token="ghs_recovered_after_rate_limit",
                    expires_at=datetime.fromtimestamp(clock() + 3600, tz=timezone.utc),
                    permissions=dict(PROFILE_ACTIVE.required_permissions),
                )
            return _json_response(
                403,
                {"message": "This installation has been suspended"},
                headers={"x-ratelimit-remaining": "4999"},
            )

        provider = InstallationTokenProvider(
            _make_config(profile_name="active"),
            transport=transport,
            signer=_dummy_signer,
            clock=clock,
        )

        # 1. Secondary rate-limit 403 with Retry-After: 5 sets a 5s cooldown without halting.
        with self.assertRaises(GitHubAppRateLimitError) as rl1:
            provider.get_token()
        self.assertEqual(rl1.exception.retry_after_seconds, 5.0)
        self.assertFalse(provider.is_halted)
        self.assertIsNone(provider.owner_action)

        # Immediate retry before 5s elapses fails fast with ZERO additional transport calls!
        with self.assertRaises(GitHubAppRateLimitError) as rl1_defer:
            provider.get_token()
        self.assertEqual(rl1_defer.exception.retry_after_seconds, 5.0)
        self.assertEqual(phase["step"], 1)

        # 2. After 5s, rate-limit 403 WITHOUT Retry-After or X-RateLimit-Reset applies the
        #    60s fallback cooldown and blocks immediate retries without halting.
        clock.advance(5)
        with self.assertRaises(GitHubAppRateLimitError) as rl2:
            provider.get_token()
        self.assertEqual(rl2.exception.retry_after_seconds, 60.0)
        self.assertFalse(provider.is_halted)
        self.assertEqual(phase["step"], 2)

        # Immediate retry through GitHubAppClient also honors the 60s fallback cooldown!
        client = GitHubAppClient(
            provider,
            transport=lambda *a: _json_response(200, []),
            clock=clock,
            sleep=clock.sleep,
        )
        with self.assertRaises(GitHubAppRateLimitError) as rl2_defer:
            client.list_open_pulls("acme/widget")
        self.assertEqual(rl2_defer.exception.retry_after_seconds, 60.0)
        self.assertEqual(phase["step"], 2)

        # 3. After 60s cooldown expires, token exchange succeeds cleanly!
        clock.advance(60)
        token = provider.get_token()
        self.assertEqual(token.token, "ghs_recovered_after_rate_limit")
        self.assertFalse(provider.is_halted)

        # Non-rate-limit 403 on forced refresh STILL halts immediately as revocation.
        with self.assertRaises(InstallationRevokedError):
            provider.get_token(force_refresh=True)
        self.assertTrue(provider.is_halted)
        self.assertIsNotNone(provider.owner_action)

    def test_over_privileged_installation_token_fails_closed_and_halts(self) -> None:
        clock = FakeClock()

        def over_privileged_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            perms = dict(PROFILE_SHADOW.required_permissions)
            perms["contents"] = "read"
            return _token_response(
                expires_at=datetime.fromtimestamp(clock() + 3600, tz=timezone.utc),
                permissions=perms,
            )

        provider = InstallationTokenProvider(
            _make_config(profile_name="shadow"),
            transport=over_privileged_transport,
            signer=_dummy_signer,
            clock=clock,
        )
        with self.assertRaises(InstallationPermissionError) as ctx:
            provider.get_token()
        self.assertTrue(provider.is_halted)
        self.assertEqual(ctx.exception.diagnostic.reason, "policy_denied")
        self.assertIn("contents:read", ctx.exception.diagnostic.owner_action)


class ClientBoundaryETagAndRateLimitTests(unittest.TestCase):
    def _build_client(
        self,
        api_transport: Any,
        *,
        profile_name: str = "active",
        repos: tuple[str, ...] = ("acme/widget",),
        clock: FakeClock | None = None,
    ) -> tuple[GitHubAppClient, FakeClock]:
        clk = clock or FakeClock()
        config = _make_config(profile_name=profile_name, repos=repos)
        token_seq = {"n": 0}

        def auth_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            token_seq["n"] += 1
            return _token_response(
                token=f"ghs_tok_{token_seq['n']}",
                expires_at=datetime.fromtimestamp(clk() + 3600, tz=timezone.utc),
                permissions=dict(config.profile.required_permissions),
            )

        provider = InstallationTokenProvider(
            config, transport=auth_transport, signer=_dummy_signer, clock=clk
        )
        client = GitHubAppClient(
            provider,
            transport=api_transport,
            clock=clk,
            sleep=clk.sleep,
        )
        return client, clk

    def test_client_strips_patch_and_diff_hunk_and_rejects_diff_accept(self) -> None:
        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, headers, body, timeout
            self.assertIn("/pulls/7/files", url)
            return _json_response(
                200,
                [
                    {
                        "filename": "src/app.py",
                        "status": "modified",
                        "additions": 3,
                        "deletions": 1,
                        "patch": "@@ -1,2 +1,4 @@\n+SECRET_DIFF_LINE",
                        "nested": {"diff_hunk": "@@ -1 +1 @@\n-old"},
                    }
                ],
            )

        client, _ = self._build_client(transport, profile_name="shadow")
        files = client.list_pull_files_metadata("acme/widget", 7)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["filename"], "src/app.py")
        self.assertNotIn("patch", files[0])
        self.assertNotIn("diff_hunk", files[0]["nested"])

        with self.assertRaises(GitHubAppAuthError):
            client.request(
                "GET",
                "/repos/acme/widget/pulls/7",
                accept="application/vnd.github.diff",
            )

        cleaned = strip_disallowed_fields({"a": 1, "patch": "secret", "items": [{"diff_hunk": "x", "ok": True}]})
        self.assertEqual(cleaned, {"a": 1, "items": [{"ok": True}]})

    def test_repository_allowlist_enforced_before_network_call(self) -> None:
        called = {"n": 0}

        def transport(*args: Any) -> RawHttpResponse:
            del args
            called["n"] += 1
            return _json_response(200, [])

        client, _ = self._build_client(transport, repos=("acme/allowed",))
        with self.assertRaises(RepositoryNotAllowedError):
            client.list_open_pulls("acme/other")
        self.assertEqual(called["n"], 0)

    def test_etag_conditional_get_returns_304_not_modified(self) -> None:
        seen_headers: list[dict[str, str]] = []

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, body, timeout
            seen_headers.append(dict(headers))
            if headers.get("If-None-Match") == 'W/"etag-v1"':
                return RawHttpResponse(status=304, headers={"etag": 'W/"etag-v1"'}, body=b"")
            return _json_response(
                200,
                [{"number": 12, "head": {"sha": SHA_A}}],
                headers={"etag": 'W/"etag-v1"'},
            )

        client, _ = self._build_client(transport, profile_name="shadow")
        pulls1, not_mod1, etag1 = client.list_open_pulls("acme/widget")
        self.assertFalse(not_mod1)
        self.assertEqual(etag1, 'W/"etag-v1"')
        self.assertEqual(len(pulls1), 1)
        self.assertNotIn("If-None-Match", seen_headers[0])

        pulls2, not_mod2, etag2 = client.list_open_pulls("acme/widget")
        self.assertTrue(not_mod2)
        self.assertEqual(pulls2, [])
        self.assertEqual(etag2, 'W/"etag-v1"')
        self.assertEqual(seen_headers[1]["If-None-Match"], 'W/"etag-v1"')

    def test_paginated_pulls_does_not_cache_etag_when_subsequent_page_fails(self) -> None:
        seen_headers: list[dict[str, str]] = []
        fail_page_2 = {"fail": True}

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, body, timeout
            seen_headers.append(dict(headers))
            if "&page=1" in url:
                if headers.get("If-None-Match") == 'W/"multi-v1"':
                    return RawHttpResponse(status=304, headers={"etag": 'W/"multi-v1"'}, body=b"")
                return _json_response(
                    200,
                    [{"number": 1, "head": {"sha": SHA_A}}],
                    headers={"etag": 'W/"multi-v1"'},
                )
            if "&page=2" in url:
                if fail_page_2["fail"]:
                    return _json_response(500, {"message": "transient error on page 2"})
                return _json_response(200, [])
            raise AssertionError(f"unexpected url: {url}")

        client, _ = self._build_client(transport, profile_name="shadow")
        with self.assertRaises(GitHubAPIError):
            client.list_open_pulls("acme/widget", per_page=1)

        # Page 1's ETag must NOT have been cached after page 2 failed!
        self.assertEqual(client.export_etags(), {})

        # Next sweep succeeds across all pages and sends NO stale If-None-Match.
        # Because the listing spans >1 page (page 1 full + page 2 terminal), page 1's ETag
        # must NOT be cached as a collection-wide validator!
        fail_page_2["fail"] = False
        pulls, not_mod, etag = client.list_open_pulls("acme/widget", per_page=1)
        self.assertFalse(not_mod)
        self.assertEqual(len(pulls), 1)
        self.assertIsNone(etag)
        self.assertNotIn("If-None-Match", seen_headers[2])
        self.assertEqual(client.export_etags(), {})

    def test_multipage_pulls_never_caches_page1_etag_and_evicts_prior_etag(self) -> None:
        seen_headers: list[dict[str, str]] = []
        mode = {"pages": 1}

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, body, timeout
            seen_headers.append(dict(headers))
            if "&page=1" in url:
                if mode["pages"] == 1:
                    return _json_response(
                        200,
                        [{"number": 1, "head": {"sha": SHA_A}}],
                        headers={"etag": 'W/"one-page-v1"'},
                    )
                return _json_response(
                    200,
                    [
                        {"number": 1, "head": {"sha": SHA_A}},
                        {"number": 2, "head": {"sha": SHA_B}},
                    ],
                    headers={
                        "etag": 'W/"multi-page-v2"',
                        "link": '<https://api.github.com/repos/acme/widget/pulls?page=2>; rel="next"',
                    },
                )
            if "&page=2" in url:
                return _json_response(200, [{"number": 3, "head": {"sha": SHA_C}}])
            raise AssertionError(f"unexpected url: {url}")

        client, _ = self._build_client(transport, profile_name="shadow")
        # 1. Single-page listing (1 < per_page=2) caches page 1's ETag.
        pulls1, not_mod1, etag1 = client.list_open_pulls("acme/widget", per_page=2)
        self.assertFalse(not_mod1)
        self.assertEqual(len(pulls1), 1)
        self.assertEqual(etag1, 'W/"one-page-v1"')
        self.assertIn('W/"one-page-v1"', client.export_etags().values())

        # 2. Repo grows to 2 pages -> prior ETag is evicted and page 1's ETag is NOT cached.
        mode["pages"] = 2
        pulls2, not_mod2, etag2 = client.list_open_pulls("acme/widget", per_page=2)
        self.assertFalse(not_mod2)
        self.assertEqual([p["number"] for p in pulls2], [1, 2, 3])
        self.assertIsNone(etag2)
        self.assertEqual(client.export_etags(), {})

        # 3. Next poll does NOT send If-None-Match, so page 2 changes are always observed.
        pulls3, _, _ = client.list_open_pulls("acme/widget", per_page=2)
        self.assertEqual(len(pulls3), 3)
        self.assertNotIn("If-None-Match", seen_headers[3])

    def test_list_open_pulls_truncation_raises_and_marks_sweep_error(self) -> None:
        def full_pages_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, headers, body, timeout
            if "&page=1" in url:
                return _json_response(
                    200,
                    [{"number": 1, "head": {"sha": SHA_A}}],
                    headers={"etag": 'W/"trunc-1"'},
                )
            if "&page=2" in url:
                return _json_response(
                    200,
                    [{"number": 2, "head": {"sha": SHA_B}}],
                    headers={
                        "link": '<https://api.github.com/repos/acme/widget/pulls?page=3>; rel="next"'
                    },
                )
            raise AssertionError(f"unexpected url: {url}")

        client, clock = self._build_client(full_pages_transport, profile_name="shadow")
        with self.assertRaises(GitHubAPIError) as exc_ctx:
            client.list_open_pulls("acme/widget", per_page=1, max_pages=2)
        self.assertIn("pagination limit", str(exc_ctx.exception))
        self.assertEqual(client.export_etags(), {})

        # End-to-end: poll_once surfaces repo status="error" and reconcile --once exits 1.
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=clock)
        orig_list = client.list_open_pulls
        client.list_open_pulls = lambda repo, **kw: orig_list(repo, per_page=1, max_pages=2, **kw)  # type: ignore[method-assign]
        out = io.StringIO()
        with redirect_stdout(out):
            rc = github_app_cli.main(["reconcile", "--once", "--json"], reconciler=reconciler)
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["repositories"][0]["status"], "error")

    def test_list_check_runs_statuses_and_comments_fail_closed_on_truncation(self) -> None:
        # 1. check-runs: full page at max_pages raises GitHubAPIError.
        def truncated_checks_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, headers, body, timeout
            if "check-runs" in url:
                return _json_response(
                    200,
                    {
                        "total_count": 3,
                        "check_runs": [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}],
                    },
                )
            raise AssertionError(f"unexpected url: {url}")

        client_cr, _ = self._build_client(truncated_checks_transport, profile_name="shadow")
        with self.assertRaises(GitHubAPIError):
            client_cr.list_check_runs("acme/widget", SHA_A, per_page=1, max_pages=2)

        # 2. check-runs: short page that still disagrees with total_count raises GitHubAPIError.
        def short_total_mismatch_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, headers, body, timeout
            if "&page=1" in url:
                return _json_response(
                    200,
                    {
                        "total_count": 5,
                        "check_runs": [{"id": 1, "name": "ci", "status": "completed", "conclusion": "success"}],
                    },
                )
            return _json_response(200, {"total_count": 5, "check_runs": []})

        client_cr2, _ = self._build_client(short_total_mismatch_transport, profile_name="shadow")
        with self.assertRaises(GitHubAPIError):
            client_cr2.list_check_runs("acme/widget", SHA_A, per_page=10, max_pages=2)

        # 3. commit statuses: full page at max_pages WITH rel="next" raises GitHubAPIError.
        def truncated_statuses_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, headers, body, timeout
            page = int(url.rsplit("page=", 1)[1])
            return _json_response(
                200,
                [{"context": f"ci-{page}", "state": "success"}],
                headers={
                    "link": f'<https://api.github.com/repos/acme/widget/commits/{SHA_A}/statuses?page={page + 1}>; rel="next"'
                },
            )

        client_st, _ = self._build_client(truncated_statuses_transport, profile_name="shadow")
        with self.assertRaises(GitHubAPIError):
            client_st.list_commit_statuses("acme/widget", SHA_A, per_page=1, max_pages=2)

        # 4. issue comments: supports >500 comments across >5 pages AND fails closed if truncated.
        def many_comments_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, headers, body, timeout
            page = int(url.rsplit("page=", 1)[1])
            if page <= 6:
                return _json_response(
                    200,
                    [{"id": (page - 1) * 100 + idx, "body": "ok"} for idx in range(1, 101)],
                    headers={
                        "link": f'<https://api.github.com/repos/acme/widget/issues/9/comments?page={page + 1}>; rel="next"'
                    },
                )
            return _json_response(200, [{"id": 601, "body": "last"}])

        client_cm, _ = self._build_client(many_comments_transport, profile_name="shadow")
        comments = client_cm.list_issue_comments("acme/widget", 9)
        self.assertEqual(len(comments), 601)
        with self.assertRaises(GitHubAPIError):
            client_cm.list_issue_comments("acme/widget", 9, max_pages=5)

    def test_exact_multiple_terminal_page_succeeds_without_next_link_and_fails_with_next_link(
        self,
    ) -> None:
        include_next_on_page2 = {"value": False}

        def boundary_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, headers, body, timeout
            page = int(url.rsplit("page=", 1)[1])
            next_headers = (
                {"link": '<https://api.github.com/next>; rel="next"'}
                if page == 1 or include_next_on_page2["value"]
                else {}
            )
            if "/pulls?" in url:
                items = (
                    [{"number": 1, "head": {"sha": SHA_A}}, {"number": 2, "head": {"sha": SHA_B}}]
                    if page == 1
                    else [{"number": 3, "head": {"sha": SHA_C}}, {"number": 4, "head": {"sha": SHA_A}}]
                )
                return _json_response(200, items, headers=next_headers)
            if "/check-runs?" in url:
                total = 6 if include_next_on_page2["value"] else 4
                runs = [
                    {"id": (page - 1) * 2 + 1, "name": "ci-a", "status": "completed", "conclusion": "success"},
                    {"id": (page - 1) * 2 + 2, "name": "ci-b", "status": "completed", "conclusion": "success"},
                ]
                return _json_response(
                    200, {"total_count": total, "check_runs": runs}, headers=next_headers
                )
            if "/statuses?" in url:
                statuses = [
                    {"context": f"ci-{(page - 1) * 2 + 1}", "state": "success"},
                    {"context": f"ci-{(page - 1) * 2 + 2}", "state": "success"},
                ]
                return _json_response(200, statuses, headers=next_headers)
            if "/comments?" in url:
                comments = [{"id": (page - 1) * 2 + 1}, {"id": (page - 1) * 2 + 2}]
                return _json_response(200, comments, headers=next_headers)
            raise AssertionError(f"unexpected url: {url}")

        client, _ = self._build_client(boundary_transport, profile_name="shadow")

        # Exact boundary: max_pages=2, per_page=2, 4 items, NO rel="next" on page 2 -> SUCCEEDS!
        pulls, _, _ = client.list_open_pulls("acme/widget", per_page=2, max_pages=2)
        self.assertEqual(len(pulls), 4)
        self.assertEqual(len(client.list_check_runs("acme/widget", SHA_A, per_page=2, max_pages=2)), 4)
        self.assertEqual(len(client.list_commit_statuses("acme/widget", SHA_A, per_page=2, max_pages=2)), 4)
        self.assertEqual(len(client.list_issue_comments("acme/widget", 1, per_page=2, max_pages=2)), 4)

        # With rel="next" on page 2 -> RAISES GitHubAPIError across all methods!
        include_next_on_page2["value"] = True
        with self.assertRaises(GitHubAPIError):
            client.list_open_pulls("acme/widget", per_page=2, max_pages=2)
        with self.assertRaises(GitHubAPIError):
            client.list_check_runs("acme/widget", SHA_A, per_page=2, max_pages=2)
        with self.assertRaises(GitHubAPIError):
            client.list_commit_statuses("acme/widget", SHA_A, per_page=2, max_pages=2)
        with self.assertRaises(GitHubAPIError):
            client.list_issue_comments("acme/widget", 1, per_page=2, max_pages=2)

    def test_backoff_events_history_is_bounded_deque(self) -> None:
        client, _ = self._build_client(lambda *args: _json_response(200, []), profile_name="shadow")
        for idx in range(300):
            client._backoff_events.append({"attempt": idx})
        self.assertEqual(len(client.backoff_events), 256)
        self.assertEqual(client.backoff_events[0]["attempt"], 44)
        self.assertEqual(client.backoff_events[-1]["attempt"], 299)

    def test_rate_limit_backoff_distinguishes_rate_limit_403_from_revocation_403(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        attempts = {"n": 0}

        def rate_limit_then_ok(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            attempts["n"] += 1
            if attempts["n"] == 1:
                return _json_response(
                    429,
                    {"message": "secondary rate limit"},
                    headers={"retry-after": "3"},
                )
            if attempts["n"] == 2:
                return _json_response(
                    403,
                    {"message": "API rate limit exceeded"},
                    headers={
                        "x-ratelimit-remaining": "0",
                        "x-ratelimit-reset": str(int(clock()) + 5),
                    },
                )
            return _json_response(200, [])

        client, _ = self._build_client(rate_limit_then_ok, clock=clock)
        pulls, not_mod, _ = client.list_open_pulls("acme/widget")
        self.assertFalse(not_mod)
        self.assertEqual(pulls, [])
        self.assertEqual(clock.sleeps, [3.0, 5.0])
        self.assertFalse(client.token_provider.is_halted)

        # Now simulate a true revocation/permission 403 (not rate-limited): must halt immediately!
        def revocation_403(*args: Any) -> RawHttpResponse:
            del args
            return _json_response(
                403,
                {"message": "Resource not accessible by integration"},
                headers={"x-ratelimit-remaining": "4999"},
            )

        revoked_client, _ = self._build_client(revocation_403)
        with self.assertRaises(InstallationRevokedError):
            revoked_client.list_open_pulls("acme/widget")
        self.assertTrue(revoked_client.token_provider.is_halted)
        self.assertIsNotNone(revoked_client.token_provider.owner_action)

    def test_401_triggers_single_forced_token_refresh_and_halts_if_persistent(self) -> None:
        seen_auth: list[str] = []

        def flaky_401_then_ok(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, body, timeout
            seen_auth.append(headers["Authorization"])
            if len(seen_auth) == 1:
                return _json_response(401, {"message": "Bad credentials"})
            return _json_response(200, [])

        client, _ = self._build_client(flaky_401_then_ok)
        pulls, _, _ = client.list_open_pulls("acme/widget")
        self.assertEqual(pulls, [])
        self.assertEqual(seen_auth, ["Bearer ghs_tok_1", "Bearer ghs_tok_2"])
        self.assertFalse(client.token_provider.is_halted)

        # Persistent 401 after refresh halts immediately.
        def always_401(*args: Any) -> RawHttpResponse:
            del args
            return _json_response(401, {"message": "Bad credentials"})

        revoked_client, _ = self._build_client(always_401)
        with self.assertRaises(InstallationRevokedError):
            revoked_client.list_open_pulls("acme/widget")
        self.assertTrue(revoked_client.token_provider.is_halted)

    def test_idempotent_status_publication_skips_unchanged_and_denies_shadow(self) -> None:
        posted: list[dict[str, Any]] = []
        current_statuses: list[dict[str, Any]] = []

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del headers, timeout
            if method == "GET" and url.endswith(f"/commits/{SHA_A}/statuses?per_page=100&page=1"):
                return _json_response(200, list(current_statuses))
            if method == "POST" and url.endswith(f"/statuses/{SHA_A}"):
                payload = json.loads(body.decode("utf-8")) if body else {}
                stored = {**payload, "creator": {"login": "code-mower-app[bot]"}}
                posted.append(stored)
                current_statuses.insert(0, stored)
                return _json_response(201, stored)
            raise AssertionError(f"unexpected call: {method} {url}")

        # Shadow profile refuses status publication completely.
        shadow_client, _ = self._build_client(transport, profile_name="shadow")
        with self.assertRaises(ValueError):
            shadow_client.publish_commit_status_idempotent(
                "acme/widget", SHA_A, state="success", description="ok"
            )
        self.assertEqual(posted, [])

        # Existing matching status from a DIFFERENT publisher (e.g. github-actions[bot] during
        # migration) MUST NOT be skipped; App publishes under its own identity and learns its
        # creator login from the 201 response, then skips identical subsequent publishes!
        current_statuses.insert(
            0,
            {
                "context": GATE_STATUS_CONTEXT,
                "state": "success",
                "description": "Gate passed",
                "creator": {"login": "github-actions[bot]"},
            },
        )
        active_client, _ = self._build_client(transport, profile_name="active")
        first = active_client.publish_commit_status_idempotent(
            "acme/widget", SHA_A, state="success", description="Gate passed"
        )
        self.assertEqual(first.action, "published")
        self.assertEqual(active_client.status_creator_login, "code-mower-app[bot]")
        self.assertEqual(len(posted), 1)

        second = active_client.publish_commit_status_idempotent(
            "acme/widget", SHA_A, state="success", description="Gate passed"
        )
        self.assertEqual(second.action, "skipped_unchanged")
        self.assertEqual(len(posted), 1)

        # Fresh client with explicit app_slug skips its own App's status immediately, but
        # publishes if another publisher overwrote the latest status!
        config_with_slug = _make_config(
            profile_name="active", repos=("acme/widget",), app_slug="code-mower-app"
        )
        slug_clock = FakeClock()
        slug_provider = InstallationTokenProvider(
            config_with_slug,
            transport=lambda *a: _token_response(
                expires_at=datetime.fromtimestamp(slug_clock() + 3600, tz=timezone.utc),
                permissions=dict(PROFILE_ACTIVE.required_permissions),
            ),
            signer=_dummy_signer,
            clock=slug_clock,
        )
        slug_client = GitHubAppClient(
            slug_provider, transport=transport, clock=slug_clock, sleep=slug_clock.sleep
        )
        self.assertEqual(slug_client.status_creator_login, "code-mower-app[bot]")
        self.assertEqual(
            slug_client.publish_commit_status_idempotent(
                "acme/widget", SHA_A, state="success", description="Gate passed"
            ).action,
            "skipped_unchanged",
        )
        # Status with missing/unknown creator fails safe by publishing!
        current_statuses.insert(
            0,
            {
                "context": GATE_STATUS_CONTEXT,
                "state": "success",
                "description": "Gate passed",
            },
        )
        self.assertEqual(
            slug_client.publish_commit_status_idempotent(
                "acme/widget", SHA_A, state="success", description="Gate passed"
            ).action,
            "published",
        )
        self.assertEqual(len(posted), 2)

        # ADR #1146 restricts publish_commit_status_idempotent strictly to code-mower/gate!
        for bad_context in ("code-mower/audit/claude", "ci/unit", ""):
            with self.assertRaises((PermissionProfileError, ValueError)):
                active_client.publish_commit_status_idempotent(
                    "acme/widget",
                    SHA_A,
                    state="success",
                    description="forged",
                    context=bad_context,
                )
        self.assertEqual(len(posted), 2)

    def test_client_request_enforces_allowlist_and_permitted_mutation_endpoints(self) -> None:
        calls: list[tuple[str, str]] = []

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del headers, body, timeout
            calls.append((method, url))
            return _json_response(200, {})

        shadow_client, _ = self._build_client(transport, profile_name="shadow")
        active_client, _ = self._build_client(transport, profile_name="active")

        # 1. Non-allowlisted repos and paths escaping /repos/{owner}/{repo} are rejected centrally.
        for escaped_path in (
            "/repos/evil/other/pulls",
            "/user",
            "/orgs/acme/repos",
        ):
            with self.assertRaises(RepositoryNotAllowedError):
                active_client.request("GET", escaped_path)

        # 2. Traversal / dot-segments / content-blob endpoints are blocked at the HTTP boundary.
        for forbidden_get in (
            "/repos/acme/widget/../other/pulls",
            "/repos/acme/widget/%2e%2e/other/pulls",
            "/repos/acme/widget/contents/README.md",
            "/repos/acme/widget/git/blobs/" + SHA_A,
            "/repos/acme/widget/tarball/main",
        ):
            with self.assertRaises(PermissionProfileError):
                active_client.request("GET", forbidden_get)

        # 3. Non-GET/HEAD methods (PUT/PATCH/DELETE) and non-status POSTs are blocked centrally.
        for method, path, payload in (
            ("PUT", "/repos/acme/widget/pulls/1/merge", {"merge_method": "squash"}),
            ("PATCH", "/repos/acme/widget/pulls/1", {"state": "closed"}),
            ("DELETE", "/repos/acme/widget/git/refs/heads/feat", None),
            ("POST", "/repos/acme/widget/issues/1/comments", {"body": "nope"}),
            ("POST", f"/repos/acme/widget/statuses/{SHA_A}", {"context": "code-mower/audit/claude", "state": "success"}),
        ):
            with self.assertRaises(PermissionProfileError):
                active_client.request(method, path, body=payload)

        # 4. Shadow profile blocks even POST /repos/{owner}/{repo}/statuses/{sha}.
        with self.assertRaises(PermissionProfileError):
            shadow_client.request(
                "POST",
                f"/repos/acme/widget/statuses/{SHA_A}",
                body={"context": GATE_STATUS_CONTEXT, "state": "success"},
            )
        self.assertEqual(calls, [])

        # 5. Active profile permits POST /repos/{owner}/{repo}/statuses/{sha} with code-mower/gate.
        resp = active_client.request(
            "POST",
            f"/repos/acme/widget/statuses/{SHA_A}",
            body={"context": GATE_STATUS_CONTEXT, "state": "success", "description": "ok"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(calls), 1)

    def test_rate_limit_exceeding_max_backoff_fails_fast_without_premature_retry(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        calls = {"n": 0}

        def long_retry_after_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            calls["n"] += 1
            return _json_response(
                429,
                {"message": "You have exceeded a secondary rate limit."},
                headers={"Retry-After": "300"},
            )

        client, _ = self._build_client(long_retry_after_transport, clock=clock)
        with self.assertRaises(GitHubAppRateLimitError) as ctx:
            client.list_open_pulls("acme/widget")
        self.assertEqual(ctx.exception.http_status, 429)
        self.assertEqual(ctx.exception.retry_after_seconds, 300.0)
        # Must fail fast on attempt 1 with ZERO sleeps and ZERO premature retries!
        self.assertEqual(calls["n"], 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(client.backoff_events, ())

        # Same fail-fast guarantee for X-RateLimit-Remaining: 0 + distant X-RateLimit-Reset.
        reset_calls = {"n": 0}

        def long_reset_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            reset_calls["n"] += 1
            return _json_response(
                403,
                {"message": "API rate limit exceeded"},
                headers={
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(int(clock()) + 300),
                },
            )

        client2, _ = self._build_client(long_reset_transport, clock=clock)
        with self.assertRaises(GitHubAppRateLimitError) as ctx2:
            client2.list_open_pulls("acme/widget")
        self.assertEqual(ctx2.exception.http_status, 403)
        self.assertEqual(ctx2.exception.retry_after_seconds, 300.0)
        self.assertEqual(reset_calls["n"], 1)
        self.assertEqual(clock.sleeps, [])
        self.assertFalse(client2.token_provider.is_halted)

    def test_shared_rate_limit_deadline_blocks_subsequent_requests_until_expiry(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        calls = {"n": 0}

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            calls["n"] += 1
            if calls["n"] == 1:
                return _json_response(
                    429,
                    {"message": "You have exceeded a secondary rate limit."},
                    headers={"Retry-After": "300"},
                )
            return _json_response(200, [])

        client, _ = self._build_client(transport, clock=clock)

        # First call receives Retry-After: 300 (> max_backoff_seconds=60) and records shared deadline.
        with self.assertRaises(GitHubAppRateLimitError) as first_ctx:
            client.list_open_pulls("acme/widget")
        self.assertEqual(first_ctx.exception.retry_after_seconds, 300.0)
        self.assertEqual(calls["n"], 1)

        # Immediate second request fails fast with ZERO transport calls!
        with self.assertRaises(GitHubAppRateLimitError) as second_ctx:
            client.get_pull_request("acme/widget", 1)
        self.assertEqual(second_ctx.exception.retry_after_seconds, 300.0)
        self.assertEqual(calls["n"], 1)

        # Still deferred 1s before expiry (still zero extra transport calls).
        clock.advance(299)
        with self.assertRaises(GitHubAppRateLimitError) as third_ctx:
            client.list_open_pulls("acme/widget")
        self.assertAlmostEqual(third_ctx.exception.retry_after_seconds or 0.0, 1.0, places=3)
        self.assertEqual(calls["n"], 1)

        # Once the deadline expires, requests resume normally.
        clock.advance(1)
        pulls, _, _ = client.list_open_pulls("acme/widget")
        self.assertEqual(pulls, [])
        self.assertEqual(calls["n"], 2)

    def test_401_then_rate_limit_retry_does_not_force_redundant_token_refresh(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        attempts = {"n": 0}

        def transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            attempts["n"] += 1
            if attempts["n"] == 1:
                return _json_response(401, {"message": "Bad credentials"})
            if attempts["n"] == 2:
                return _json_response(
                    429,
                    {"message": "You have exceeded a secondary rate limit."},
                    headers={"Retry-After": "2"},
                )
            return _json_response(200, [])

        client, _ = self._build_client(transport, clock=clock)
        pulls, _, _ = client.list_open_pulls("acme/widget")
        self.assertEqual(pulls, [])
        self.assertEqual(attempts["n"], 3)
        # 1 initial token fetch + 1 forced refresh on 401 = 2 total (NOT 3 on the 429 retry!).
        self.assertEqual(client.token_provider.token_refresh_count, 2)
        self.assertEqual(clock.sleeps, [2.0])

    def test_secondary_rate_limit_enforces_minimum_60s_exponential_cooldown(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        calls = {"n": 0}

        def secondary_rl_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            calls["n"] += 1
            return _json_response(
                403,
                {"message": "You have exceeded a secondary rate limit. Please wait a few minutes."},
                headers={"X-RateLimit-Remaining": "4999"},
            )

        # With default max_backoff_seconds=60.0: attempt 0 sleeps full 60s (NOT 1s), then
        # attempt 1 requires 120s (> 60s) -> records 120s shared deadline and fails fast!
        client, _ = self._build_client(secondary_rl_transport, clock=clock)
        with self.assertRaises(GitHubAppRateLimitError) as ctx:
            client.list_open_pulls("acme/widget")
        self.assertEqual(ctx.exception.http_status, 403)
        self.assertEqual(ctx.exception.retry_after_seconds, 120.0)
        self.assertEqual(clock.sleeps, [60.0])
        self.assertEqual(calls["n"], 2)

        # Immediate follow-up request fails fast under shared 120s deadline with zero calls!
        with self.assertRaises(GitHubAppRateLimitError) as follow_ctx:
            client.get_pull_request("acme/widget", 1)
        self.assertEqual(follow_ctx.exception.retry_after_seconds, 120.0)
        self.assertEqual(calls["n"], 2)

        # With tighter max_backoff_seconds=30.0: attempt 0 (60s > 30s) fails fast immediately!
        clock2 = FakeClock(1_770_000_000.0)
        calls2 = {"n": 0}

        def secondary_rl_transport2(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            calls2["n"] += 1
            return _json_response(
                429,
                {"message": "Abuse detection mechanism triggered."},
                headers={"X-RateLimit-Remaining": "4500"},
            )

        config = _make_config(profile_name="active", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config,
            transport=lambda *a: _token_response(
                expires_at=datetime.fromtimestamp(clock2() + 3600, tz=timezone.utc),
                permissions=dict(PROFILE_ACTIVE.required_permissions),
            ),
            signer=_dummy_signer,
            clock=clock2,
        )
        tight_client = GitHubAppClient(
            provider,
            transport=secondary_rl_transport2,
            clock=clock2,
            sleep=clock2.sleep,
            max_backoff_seconds=30.0,
        )
        with self.assertRaises(GitHubAppRateLimitError) as tight_ctx:
            tight_client.list_open_pulls("acme/widget")
        self.assertEqual(tight_ctx.exception.http_status, 429)
        self.assertEqual(tight_ctx.exception.retry_after_seconds, 60.0)
        self.assertEqual(clock2.sleeps, [])
        self.assertEqual(calls2["n"], 1)

    def test_list_pull_reviews_pagination_and_fail_closed_truncation(self) -> None:
        # 1. Multi-page reviews with Link rel="next" collects every page cleanly.
        def paged_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, headers, body, timeout
            if url.endswith("&page=1"):
                return _json_response(
                    200,
                    [{"id": 1, "state": "COMMENTED", "user": {"login": "alice"}}],
                    headers={
                        "Link": '<https://api.github.com/repos/acme/widget/pulls/5/reviews?per_page=1&page=2>; rel="next"'
                    },
                )
            return _json_response(
                200,
                [
                    {
                        "id": 2,
                        "state": "APPROVED",
                        "commit_id": SHA_A,
                        "user": {"login": "repo-owner"},
                    }
                ],
                headers={
                    "Link": '<https://api.github.com/repos/acme/widget/pulls/5/reviews?per_page=1&page=1>; rel="prev"'
                },
            )

        client, _ = self._build_client(paged_transport)
        reviews = client.list_pull_reviews("acme/widget", 5, per_page=1, max_pages=5)
        self.assertEqual([r["id"] for r in reviews], [1, 2])

        # 2. Exceeding max_pages with Link rel="next" fails closed with HTTP 502 GitHubAPIError!
        def truncated_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, body, timeout
            return _json_response(
                200,
                [{"id": 1, "state": "APPROVED", "commit_id": SHA_A, "user": {"login": "owner"}}],
                headers={
                    "Link": '<https://api.github.com/repos/acme/widget/pulls/5/reviews?per_page=1&page=2>; rel="next"'
                },
            )

        trunc_client, _ = self._build_client(truncated_transport)
        with self.assertRaises(GitHubAPIError) as ctx:
            trunc_client.list_pull_reviews("acme/widget", 5, per_page=1, max_pages=1)
        self.assertEqual(ctx.exception.status, 502)

    def test_default_api_transport_normalizes_response_read_timeout_to_504(self) -> None:
        from unittest.mock import patch
        from code_mower.github_app.client import _default_api_transport

        for read_exc in (TimeoutError("socket read timed out"), http.client.IncompleteRead(b"")):
            class _StalledResponse:
                status = 200
                headers: dict[str, str] = {}

                def __enter__(self) -> _StalledResponse:
                    return self

                def __exit__(self, *args: Any) -> None:
                    return None

                def read(self, _n: int = -1, _err: Exception = read_exc) -> bytes:
                    raise _err

            with patch(
                "code_mower.github_app.client._open_no_redirect",
                return_value=_StalledResponse(),
            ):
                with self.assertRaises(GitHubAPIError) as ctx:
                    _default_api_transport(
                        "GET",
                        "https://api.github.com/repos/acme/widget/pulls",
                        {},
                        None,
                        5.0,
                    )
            self.assertEqual(ctx.exception.status, 504)

    def test_default_transports_reject_http_redirects_fail_closed(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest.mock import patch

        from code_mower.github_app.auth import default_http_transport
        from code_mower.github_app.client import _default_api_transport

        observed_requests: list[tuple[str, str, str | None]] = []

        class _RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _handle(self) -> None:
                observed_requests.append(
                    (self.command, self.path, self.headers.get("Authorization"))
                )
                if self.path == "/repos/acme/widget/pulls":
                    self.send_response(307)
                    self.send_header(
                        "Location",
                        f"http://127.0.0.1:{self.server.server_address[1]}/repos/unallowlisted/repo/pulls",
                    )
                    self.end_headers()
                    return
                if self.path.startswith("/redirect/"):
                    code = int(self.path.rsplit("/", 1)[1])
                    self.send_response(code)
                    if code != 304:
                        self.send_header(
                            "Location",
                            f"http://127.0.0.1:{self.server.server_address[1]}/repos/unallowlisted/repo/pulls",
                        )
                    self.end_headers()
                    return
                if self.path == "/repos/acme/widget/pulls/1":
                    self.send_response(304)
                    self.send_header("ETag", 'W/"etag-304"')
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"should_never_be_reached":true}')

            def do_GET(self) -> None:  # noqa: N802
                self._handle()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length > 0:
                    self.rfile.read(length)
                self._handle()

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with patch("urllib.request.getproxies", return_value={}):
                # 1. Both default transports MUST refuse 301/302/303/307/308 without a second request.
                for status_code in (301, 302, 303, 307, 308):
                    api_resp = _default_api_transport(
                        "GET",
                        f"http://127.0.0.1:{port}/redirect/{status_code}",
                        {"Authorization": "Bearer secret-installation-token"},
                        None,
                        5.0,
                    )
                    self.assertEqual(api_resp.status, status_code)

                    auth_resp = default_http_transport(
                        "POST",
                        f"http://127.0.0.1:{port}/redirect/{status_code}",
                        {"Authorization": "Bearer secret-app-jwt"},
                        b"{}",
                        5.0,
                    )
                    self.assertEqual(auth_resp.status, status_code)

                # 2. GitHubAppClient using the default transport rejects 307 redirect to an
                #    unallowlisted repo fail-closed without ever hitting the redirect target.
                server = FakeGitHubServer(profile_name="shadow")
                config = _make_config(profile_name="shadow", repos=("acme/widget",))
                provider = InstallationTokenProvider(
                    config,
                    transport=server.auth_transport,
                    signer=_dummy_signer,
                    clock=server.clock,
                )
                client = GitHubAppClient(
                    provider,
                    clock=server.clock,
                    sleep=server.clock.sleep,
                )
                client._api_base_url = f"http://127.0.0.1:{port}"

                with self.assertRaises(GitHubAPIError) as ctx:
                    client.request("GET", "/repos/acme/widget/pulls")
                self.assertEqual(ctx.exception.status, 307)
                self.assertIn("redirect", str(ctx.exception).lower())

                # 3. 304 Not Modified conditional GET still succeeds normally via default transport.
                resp_304 = client.request("GET", "/repos/acme/widget/pulls/1", use_etag=True)
                self.assertEqual(resp_304.status, 304)
                self.assertTrue(resp_304.not_modified)
                self.assertEqual(resp_304.etag, 'W/"etag-304"')

            # Confirm the unallowlisted redirect destination was NEVER requested!
            requested_paths = [path for _method, path, _auth in observed_requests]
            self.assertNotIn("/repos/unallowlisted/repo/pulls", requested_paths)
            self.assertEqual(requested_paths.count("/repos/acme/widget/pulls"), 1)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
