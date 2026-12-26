"""Comprehensive unit tests for the DB-free GitHub App service (#1088 / ADR #1146)."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from code_mower import audit_publication, cli as code_mower_cli
from code_mower.github_app import (
    DB_FREE_POST_BOUNDED_STATUS_ADDENDUM,
    DB_FREE_PR_OPS_ADDENDUM,
    DENIED_OPERATIONS,
    FORBIDDEN_PERMISSIONS,
    GATE_SHADOW_STATUS_CONTEXT,
    GATE_STATUS_CONTEXT,
    PROFILE_ACTIVE,
    PROFILE_ACTIVE_PR_OPS,
    PROFILE_SHADOW,
    PermissionProfile,
    ChangedFileMetadata,
    DeliveryDeduplicator,
    EvaluationCoordinator,
    GitHubAppAuthError,
    GitHubAPIError,
    GitHubAppClient,
    GitHubAppConfig,
    GitHubAppRateLimitError,
    HttpCallbackTaskDispatcher,
    InlineTaskDispatcher,
    InstallationPermissionError,
    InstallationRevokedError,
    InstallationTokenProvider,
    MutationsHaltedError,
    PermissionProfileError,
    PullRequestSnapshot,
    RawHttpResponse,
    Reconciler,
    ReconciliationCheckpoint,
    ReconciliationTask,
    RepositoryAllowlist,
    RepositoryNotAllowedError,
    TaskDispatchError,
    WebhookPayloadError,
    WebhookVerificationError,
    cli as github_app_cli,
    compute_webhook_signature,
    default_metadata_gate_evaluator,
    extract_exact_head_audit_verdicts,
    get_profile,
    has_exact_head_owner_approval,
    has_exact_head_owner_gate_override,
    mint_app_jwt,
    parse_repo_allowlist_modes,
    parse_webhook_event,
    strip_disallowed_fields,
    validate_granted_permissions,
    verify_webhook_signature,
)
from code_mower.package_manifest import PACKAGE_FILES

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
WEBHOOK_HMAC_FIXTURE = "unit-test-webhook-hmac"
HAS_CRYPTOGRAPHY = importlib.util.find_spec("cryptography") is not None
HAS_OPENSSL = shutil.which("openssl") is not None


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _generate_ephemeral_rsa_pair() -> tuple[str, str]:
    """Generate a temporary RSA keypair in memory for RS256 verification tests."""

    if HAS_CRYPTOGRAPHY:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        priv = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        pub = key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        return priv, pub

    priv_proc = subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
        check=True,
        capture_output=True,
    )
    pub_proc = subprocess.run(
        ["openssl", "pkey", "-pubout"],
        input=priv_proc.stdout,
        check=True,
        capture_output=True,
    )
    return priv_proc.stdout.decode("utf-8"), pub_proc.stdout.decode("utf-8")


def _verify_rs256_signature(signing_input: bytes, signature: bytes, public_pem: str) -> bool:
    if HAS_CRYPTOGRAPHY:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        pub_key = serialization.load_pem_public_key(public_pem.encode("utf-8"))
        pub_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        return True

    r_pub, w_pub = os.pipe()
    r_sig, w_sig = os.pipe()
    os.write(w_pub, public_pem.encode("utf-8"))
    os.close(w_pub)
    os.write(w_sig, signature)
    os.close(w_sig)
    try:
        completed = subprocess.run(
            [
                "openssl",
                "dgst",
                "-sha256",
                "-verify",
                f"/dev/fd/{r_pub}",
                "-signature",
                f"/dev/fd/{r_sig}",
            ],
            input=signing_input,
            pass_fds=(r_pub, r_sig),
            capture_output=True,
            check=False,
        )
        return completed.returncode == 0
    finally:
        os.close(r_pub)
        os.close(r_sig)


def _dummy_signer(signing_input: bytes) -> bytes:
    return b"sig:" + signing_input[:16]


def _json_response(
    status: int,
    payload: Any,
    *,
    headers: dict[str, str] | None = None,
) -> RawHttpResponse:
    merged = {"content-type": "application/json"}
    if headers:
        merged.update({k.lower(): v for k, v in headers.items()})
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    return RawHttpResponse(status=status, headers=merged, body=body)


def _token_response(
    *,
    token: str = "ghs_mock_installation_token",
    expires_at: datetime,
    permissions: dict[str, str],
) -> RawHttpResponse:
    return _json_response(
        201,
        {
            "token": token,
            "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "permissions": permissions,
            "repository_selection": "selected",
        },
    )


def _make_config(
    *,
    profile_name: str = "shadow",
    repos: tuple[str, ...] = ("acme/widget",),
    allow_checks_write: bool = False,
    allow_actions_read: bool = False,
    app_slug: str | None = None,
) -> GitHubAppConfig:
    return GitHubAppConfig(
        app_id="123456",
        installation_id=789012,
        private_key_pem="unused-when-signer-injected",
        repository_allowlist=RepositoryAllowlist(repos),
        profile=get_profile(profile_name),
        allow_checks_write=allow_checks_write,
        allow_actions_read=allow_actions_read,
        app_slug=app_slug,
    )


def _make_publication_run(
    value: dict[str, Any],
    *,
    run_id: int,
    comment_id: int,
    workflow_head_sha: str,
    repo: str = "acme/widget",
    repo_id: int = 101,
    default_branch: str = "main",
    status: str = "completed",
    conclusion: str | None = "success",
    job_status: str = "completed",
    job_conclusion: str | None = "success",
) -> dict[str, Any]:
    """Build a realistic GitHub Actions workflow run + publication_jobs dict."""

    return {
        "id": run_id,
        "path": audit_publication.WORKFLOW,
        "name": audit_publication.WORKFLOW_NAME,
        "event": "repository_dispatch",
        "run_attempt": 1,
        "status": status,
        "conclusion": conclusion,
        "head_branch": default_branch,
        "head_sha": workflow_head_sha,
        "repository": {"id": repo_id, "full_name": repo},
        "head_repository": {"id": repo_id},
        "publication_jobs": [
            {
                "id": run_id + 300,
                "run_id": run_id,
                "name": audit_publication.receipt_name(value, comment_id),
                "status": job_status,
                "conclusion": job_conclusion,
            }
        ],
    }


class FakeClock:
    def __init__(self, initial: float = 1_770_000_000.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class PermissionProfileTests(unittest.TestCase):
    def test_shadow_profile_is_strictly_read_only_and_forbids_contents(self) -> None:
        self.assertEqual(PROFILE_SHADOW.name, "shadow")
        self.assertFalse(PROFILE_SHADOW.mutations_enabled)
        self.assertFalse(PROFILE_SHADOW.allows_merge)
        self.assertEqual(PROFILE_SHADOW.allowed_mutations, frozenset())
        self.assertNotIn("contents", PROFILE_SHADOW.required_permissions)
        self.assertIn("contents", FORBIDDEN_PERMISSIONS)
        self.assertEqual(
            dict(PROFILE_SHADOW.required_permissions),
            {
                "metadata": "read",
                "pull_requests": "read",
                "issues": "read",
                "checks": "read",
                "statuses": "read",
            },
        )
        with self.assertRaises(ValueError):
            PROFILE_SHADOW.assert_mutation_allowed("post_bounded_status")

    def test_active_profile_allows_only_post_bounded_status_without_contents_or_merge(self) -> None:
        self.assertEqual(PROFILE_ACTIVE.name, "active")
        self.assertTrue(PROFILE_ACTIVE.mutations_enabled)
        self.assertFalse(PROFILE_ACTIVE.allows_merge)
        self.assertEqual(PROFILE_ACTIVE.allowed_mutations, frozenset({"post_bounded_status"}))
        self.assertNotIn("contents", PROFILE_ACTIVE.required_permissions)
        self.assertEqual(PROFILE_ACTIVE.required_permissions["statuses"], "write")

        PROFILE_ACTIVE.assert_mutation_allowed("post_bounded_status")
        for denied in DENIED_OPERATIONS:
            with self.assertRaises(ValueError):
                PROFILE_ACTIVE.assert_mutation_allowed(denied)
        with self.assertRaises(ValueError):
            PROFILE_ACTIVE.assert_mutation_allowed("push_commit")

    def test_validate_granted_permissions_rejects_contents_and_over_privilege(self) -> None:
        valid_shadow = validate_granted_permissions(
            PROFILE_SHADOW,
            dict(PROFILE_SHADOW.required_permissions),
        )
        self.assertTrue(valid_shadow.valid)

        # contents: read must fail closed in ALL profiles (shadow, active, active_pr_ops).
        for profile in (PROFILE_SHADOW, PROFILE_ACTIVE, PROFILE_ACTIVE_PR_OPS):
            grants = dict(profile.required_permissions)
            grants["contents"] = "read"
            result = validate_granted_permissions(profile, grants)
            self.assertFalse(result.valid)
            self.assertTrue(any("contents:read" in err for err in result.errors))

        # pull_requests: write and issues: write must fail closed in frozen shadow and active profiles.
        for profile in (PROFILE_SHADOW, PROFILE_ACTIVE):
            self.assertEqual(profile.required_permissions["pull_requests"], "read")
            self.assertEqual(profile.required_permissions["issues"], "read")
            for over_scope in ("pull_requests", "issues"):
                over_grants = dict(profile.required_permissions)
                over_grants[over_scope] = "write"
                self.assertFalse(validate_granted_permissions(profile, over_grants).valid)

        # statuses: write must fail closed in shadow profile.
        shadow_with_write = dict(PROFILE_SHADOW.required_permissions)
        shadow_with_write["statuses"] = "write"
        res_shadow = validate_granted_permissions(PROFILE_SHADOW, shadow_with_write)
        self.assertFalse(res_shadow.valid)

        # active accepts checks: write ONLY when explicitly enabled.
        active_with_checks = dict(PROFILE_ACTIVE.required_permissions)
        active_with_checks["checks"] = "write"
        self.assertFalse(
            validate_granted_permissions(
                PROFILE_ACTIVE, active_with_checks, allow_checks_write=False
            ).valid
        )
        self.assertTrue(
            validate_granted_permissions(
                PROFILE_ACTIVE, active_with_checks, allow_checks_write=True
            ).valid
        )

        # actions: read is rejected by default (strict minimal profile) and accepted ONLY when
        # allow_actions_read=True; actions: write is ALWAYS rejected in both profiles!
        for profile in (PROFILE_SHADOW, PROFILE_ACTIVE):
            with_actions_read = dict(profile.required_permissions)
            with_actions_read["actions"] = "read"
            self.assertFalse(
                validate_granted_permissions(
                    profile, with_actions_read, allow_actions_read=False
                ).valid
            )
            self.assertTrue(
                validate_granted_permissions(
                    profile, with_actions_read, allow_actions_read=True
                ).valid
            )
            with_actions_write = dict(profile.required_permissions)
            with_actions_write["actions"] = "write"
            self.assertFalse(
                validate_granted_permissions(
                    profile, with_actions_write, allow_actions_read=True
                ).valid
            )

    def test_db_free_addendum_preserves_adr_1146_invariants(self) -> None:
        self.assertEqual(GATE_STATUS_CONTEXT, "code-mower/gate")
        self.assertEqual(
            DB_FREE_POST_BOUNDED_STATUS_ADDENDUM["exempted_mutations"],
            ("post_bounded_status",),
        )
        self.assertEqual(DB_FREE_POST_BOUNDED_STATUS_ADDENDUM["contents_permission"], "none")
        self.assertFalse(DB_FREE_POST_BOUNDED_STATUS_ADDENDUM["operator_merge"])
        self.assertEqual(
            DB_FREE_POST_BOUNDED_STATUS_ADDENDUM["merge_approval"], "human_required"
        )
        self.assertTrue(DB_FREE_POST_BOUNDED_STATUS_ADDENDUM["client_boundary_patch_stripping"])

    def test_active_pr_ops_requires_issues_and_pull_requests_write_without_merge_or_contents(self) -> None:
        self.assertEqual(
            dict(PROFILE_ACTIVE_PR_OPS.required_permissions),
            {
                "metadata": "read",
                "pull_requests": "write",
                "issues": "write",
                "checks": "read",
                "statuses": "write",
            },
        )
        self.assertEqual(
            PROFILE_ACTIVE_PR_OPS.token_request_permissions(),
            dict(PROFILE_ACTIVE_PR_OPS.required_permissions),
        )
        self.assertFalse(PROFILE_ACTIVE_PR_OPS.allows_merge)
        self.assertNotIn("contents", PROFILE_ACTIVE_PR_OPS.required_permissions)
        self.assertEqual(DB_FREE_PR_OPS_ADDENDUM["issues_permission"], "write")
        self.assertEqual(DB_FREE_PR_OPS_ADDENDUM["pull_requests_permission"], "write")
        self.assertEqual(DB_FREE_PR_OPS_ADDENDUM["contents_permission"], "none")
        for under_scope in ("issues", "pull_requests"):
            under_grants = {**PROFILE_ACTIVE_PR_OPS.required_permissions, under_scope: "read"}
            res = validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, under_grants)
            self.assertFalse(res.valid)
            self.assertTrue(any(f"{under_scope}:write" in err for err in res.errors))
            with self.assertRaises(PermissionProfileError):
                PermissionProfile(
                    name="invalid_pr_ops",
                    mutations_enabled=True,
                    required_permissions=under_grants,
                    optional_permissions={},
                    allowed_mutations=frozenset({"remove_managed_label"}),
                )
        with self.assertRaises(PermissionProfileError):
            PROFILE_ACTIVE_PR_OPS.assert_mutation_allowed("merge_pull_request")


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


class WebhookAndDispatcherTests(unittest.TestCase):
    def test_hmac_sha256_verification_and_metadata_only_parsing(self) -> None:
        body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 42, "full_name": "Acme/Widget"},
                "installation": {"id": 789012},
                "pull_request": {
                    "number": 15,
                    "head": {"sha": SHA_A},
                    "body": "UNTRUSTED PR BODY MUST NOT APPEAR IN EVENT",
                },
            }
        ).encode("utf-8")
        sig = compute_webhook_signature(body, WEBHOOK_HMAC_FIXTURE)
        self.assertTrue(verify_webhook_signature(body, sig, WEBHOOK_HMAC_FIXTURE))
        self.assertFalse(verify_webhook_signature(body + b" ", sig, WEBHOOK_HMAC_FIXTURE))
        self.assertFalse(verify_webhook_signature(body, "sha256=deadbeef", WEBHOOK_HMAC_FIXTURE))
        self.assertFalse(verify_webhook_signature(body, sig, "wrong-secret"))
        self.assertFalse(verify_webhook_signature(body, None, WEBHOOK_HMAC_FIXTURE))

        event = parse_webhook_event(
            {
                "X-Hub-Signature-256": sig,
                "X-GitHub-Delivery": "deliv-1",
                "X-GitHub-Event": "pull_request",
            },
            body,
            secret=WEBHOOK_HMAC_FIXTURE,
            now=1_770_000_000.0,
        )
        self.assertEqual(event.delivery_id, "deliv-1")
        self.assertEqual(event.repo_full_name, "acme/widget")
        self.assertEqual(event.repo_id, 42)
        self.assertEqual(event.pr_number, 15)
        self.assertEqual(event.head_sha, SHA_A)
        self.assertNotIn("UNTRUSTED PR BODY", json.dumps(event.to_dict()))

        with self.assertRaises(WebhookVerificationError):
            parse_webhook_event(
                {
                    "X-Hub-Signature-256": "sha256=" + "0" * 64,
                    "X-GitHub-Delivery": "deliv-2",
                    "X-GitHub-Event": "pull_request",
                },
                body,
                secret=WEBHOOK_HMAC_FIXTURE,
            )

        with self.assertRaises(WebhookPayloadError):
            parse_webhook_event(
                {
                    "X-Hub-Signature-256": sig,
                    "X-GitHub-Delivery": "deliv-3",
                    "X-GitHub-Event": "pull_request",
                },
                body,
                secret=WEBHOOK_HMAC_FIXTURE,
                max_bytes=10,
            )

    def test_pluggable_task_dispatchers_inline_and_http_callback(self) -> None:
        task = ReconciliationTask.create(
            repo="Acme/Widget",
            repo_id=42,
            pr_number=9,
            head_sha=SHA_A,
            source="webhook",
            delivery_id="deliv-99",
            now=1_770_000_000.0,
        )
        roundtrip = ReconciliationTask.from_dict(task.to_dict())
        self.assertEqual(roundtrip, task)

        bad_payload = task.to_dict()
        bad_payload["extra_field"] = "forbidden"
        with self.assertRaises(TaskDispatchError):
            ReconciliationTask.from_dict(bad_payload)

        handled: list[ReconciliationTask] = []
        inline = InlineTaskDispatcher(lambda t: handled.append(t) or "ok")
        receipt = inline.dispatch(task)
        self.assertTrue(receipt.accepted)
        self.assertEqual(receipt.mode, "inline")
        self.assertEqual(handled, [task])

        # HttpCallbackTaskDispatcher: Cloud Tasks-compatible JSON payload with zero GCP SDK!
        sent: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []

        def callback_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del timeout
            sent.append(
                (method, url, dict(headers), json.loads(body.decode("utf-8")) if body else {})
            )
            return _json_response(202, {"queued": True})

        with self.assertRaises(TaskDispatchError):
            HttpCallbackTaskDispatcher("http://external.example/tasks")

        http_dispatcher = HttpCallbackTaskDispatcher(
            "https://worker.example.invalid/reconcile",
            headers_provider=lambda t: {"Authorization": f"Bearer oidc-{t.task_id}"},
            transport=callback_transport,
        )
        http_receipt = http_dispatcher.dispatch(task)
        self.assertTrue(http_receipt.accepted)
        self.assertEqual(http_receipt.mode, "http_callback")
        self.assertEqual(http_receipt.http_status, 202)
        self.assertEqual(sent[0][0], "POST")
        self.assertEqual(sent[0][2]["X-Code-Mower-Task-Id"], task.task_id)
        self.assertEqual(sent[0][3], task.to_dict())

    def test_http_callback_dispatcher_normalizes_transport_errors_to_task_dispatch_error(
        self,
    ) -> None:
        task = ReconciliationTask.create(
            repo="acme/widget",
            repo_id=101,
            pr_number=7,
            head_sha=SHA_A,
            source="webhook",
            delivery_id="deliv-cb-err",
            now=1_770_000_000.0,
        )

        for exc_to_raise in (
            GitHubAppAuthError("network transport failure for https://worker.example.invalid"),
            OSError("temporary failure in name resolution"),
        ):
            def failing_transport(
                method: str,
                url: str,
                headers: dict[str, str],
                body: bytes | None,
                timeout: float,
                _err: Exception = exc_to_raise,
            ) -> RawHttpResponse:
                del method, url, headers, body, timeout
                raise _err

            dispatcher = HttpCallbackTaskDispatcher(
                "https://worker.example.invalid/reconcile",
                transport=failing_transport,
            )
            with self.assertRaises(TaskDispatchError):
                dispatcher.dispatch(task)

        # End-to-end through /webhook HTTP server: callback transport error returns HTTP 503
        # and forgets delivery_id so retry succeeds!
        server = FakeGitHubServer(profile_name="active")
        config = _make_config(profile_name="active", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        dns_dispatcher = HttpCallbackTaskDispatcher(
            "https://worker.example.invalid/reconcile",
            transport=lambda *args: (_ for _ in ()).throw(
                GitHubAppAuthError("network transport failure")
            ),
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            dispatcher=dns_dispatcher,
            clock=server.clock,
        )
        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0
        )
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = json.dumps(
                {
                    "action": "synchronize",
                    "repository": {"id": 101, "full_name": "acme/widget"},
                    "pull_request": {"number": 7, "head": {"sha": SHA_A}},
                }
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-cb-dns-1",
                "X-Hub-Signature-256": compute_webhook_signature(payload, WEBHOOK_HMAC_FIXTURE),
            }
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("POST", "/webhook", body=payload, headers=headers)
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 503)
                self.assertEqual(body["error"], "dispatch_failed")
                self.assertTrue(body["retryable"])
            finally:
                conn.close()
            self.assertEqual(len(reconciler.deduplicator), 0)
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)


class FakeGitHubServer:
    """In-memory mock GitHub REST API for reconciliation fixture scenarios."""

    def __init__(
        self,
        *,
        profile_name: str = "active",
        allow_actions_read: bool = False,
        app_bot_login: str = "code-mower-app[bot]",
    ) -> None:
        self.profile = get_profile(profile_name)
        self.allow_actions_read = allow_actions_read
        self.app_bot_login = app_bot_login
        self.clock = FakeClock(1_770_000_000.0)
        self.prs: dict[tuple[str, int], dict[str, Any]] = {}
        self.check_runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.statuses: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.files: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.reviews: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.timelines: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.workflow_runs: dict[tuple[str, int], dict[str, Any]] = {}
        self.workflow_run_jobs: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pr_error_status: dict[tuple[str, int], int] = {}
        self.repo_list_error_status: dict[str, int] = {}
        self.repo_etags: dict[str, str] = {}
        self.posted_statuses: list[tuple[str, str, dict[str, Any]]] = []
        self.revoked = False
        self._next_pub_id = 1000

    def set_pr(
        self,
        repo: str,
        pr_number: int,
        *,
        head_sha: str,
        labels: tuple[str, ...] = (),
        state: str = "open",
        draft: bool = False,
        base_ref: str = "main",
        base_sha: str = "0" * 40,
        repo_id: int = 101,
        repo_private: bool | None = None,
        updated_at: str = "2026-12-07T00:00:00Z",
        etag: str | None = None,
    ) -> None:
        slug = repo.lower()
        repo_obj: dict[str, Any] = {"id": repo_id, "full_name": slug, "default_branch": "main"}
        if repo_private is not None:
            repo_obj["private"] = repo_private
        self.prs[(slug, pr_number)] = {
            "number": pr_number,
            "state": state,
            "draft": draft,
            "updated_at": updated_at,
            "user": {"login": "contributor"},
            "labels": [{"name": label} for label in labels],
            "head": {"sha": head_sha, "ref": f"feat/pr-{pr_number}"},
            "base": {
                "ref": base_ref,
                "sha": base_sha,
                "repo": repo_obj,
            },
        }
        if etag is not None:
            self.repo_etags[slug] = etag

    def set_checks(self, repo: str, head_sha: str, runs: list[dict[str, Any]]) -> None:
        self.check_runs[(repo.lower(), head_sha.lower())] = runs

    def add_audit_status(
        self,
        repo: str,
        head_sha: str,
        *,
        lane: str,
        state: str = "success",
        creator: str | None = "github-actions[bot]",
    ) -> None:
        entry: dict[str, Any] = {
            "context": f"code-mower/audit/{lane}",
            "state": state,
            "description": f"{lane} exact-HEAD audit {state}",
        }
        if creator is not None:
            entry["creator"] = {"login": creator}
        self.statuses.setdefault((repo.lower(), head_sha.lower()), []).insert(0, entry)

    def add_attested_audit(
        self,
        repo: str,
        head_sha: str,
        *,
        lane: str,
        verdict: str = "PASS",
        pr_numbers: tuple[int, ...] | None = None,
    ) -> None:
        """Attach canonical default-branch-attested CODE_MOWER_AUDIT_PUBLICATION comments."""

        slug = repo.lower()
        target_sha = head_sha.lower()
        if pr_numbers is None:
            targets = [
                num
                for (r, num), pr in sorted(self.prs.items())
                if r == slug and str((pr.get("head") or {}).get("sha") or "").lower() == target_sha
            ]
        else:
            targets = list(pr_numbers)
        for pr_num in targets:
            self._next_pub_id += 1
            cid = self._next_pub_id
            self.add_audit_publication_comment(
                slug,
                pr_num,
                lane=lane,
                head_sha=target_sha,
                verdict=verdict,
                comment_id=cid,
                run_id=90_000 + cid,
                attested=True,
            )

    def add_audit_publication_comment(
        self,
        repo: str,
        pr_number: int,
        *,
        lane: str,
        head_sha: str,
        verdict: str = "PASS",
        author: str = "github-actions[bot]",
        created_at: int = 1_770_000_010,
        comment_id: int = 1,
        repo_id: int = 101,
        run_id: int = 9001,
        workflow_head_sha: str | None = None,
        attested: bool = True,
        receipt_status: str = "completed",
        receipt_conclusion: str = "success",
        findings: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        slug = repo.lower()
        wf_sha = (workflow_head_sha or ("d" * 40)).lower()
        value: dict[str, Any] = {
            "schema": audit_publication.SCHEMA,
            "repository_id": repo_id,
            "pr_number": pr_number,
            "head_sha_start": head_sha.lower(),
            "head_sha_end": head_sha.lower(),
            "lane": lane,
            "verdict": verdict,
            "created_at": created_at,
            "source_run_id": run_id + 100,
            "source_run_attempt": 1,
            "source_job_id": run_id + 200,
        }
        if findings is not None:
            value["findings"] = findings
        body = audit_publication.render(value, {"id": run_id, "head_sha": wf_sha}, comment_id)
        comment = {
            "id": comment_id,
            "user": {"login": author},
            "body": body,
        }
        self.comments.setdefault((slug, pr_number), []).append(comment)
        if attested:
            self.workflow_runs[(slug, run_id)] = {
                "id": run_id,
                "path": audit_publication.WORKFLOW,
                "name": audit_publication.WORKFLOW_NAME,
                "event": "repository_dispatch",
                "run_attempt": 1,
                "status": receipt_status,
                "conclusion": receipt_conclusion,
                "head_branch": "main",
                "head_sha": wf_sha,
                "repository": {"id": repo_id, "full_name": slug},
                "head_repository": {"id": repo_id},
            }
            self.workflow_run_jobs[(slug, run_id)] = [
                {
                    "id": run_id + 300,
                    "run_id": run_id,
                    "name": audit_publication.receipt_name(value, comment_id),
                    "status": receipt_status,
                    "conclusion": receipt_conclusion,
                }
            ]
        return value

    def auth_transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> RawHttpResponse:
        del method, url, headers, body, timeout
        if self.revoked:
            return _json_response(403, {"message": "Installation suspended"})
        perms = dict(self.profile.required_permissions)
        if self.allow_actions_read:
            perms["actions"] = "read"
        return _token_response(
            expires_at=datetime.fromtimestamp(self.clock() + 3600, tz=timezone.utc),
            permissions=perms,
        )

    def api_transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> RawHttpResponse:
        del timeout
        if self.revoked:
            return _json_response(403, {"message": "Installation suspended"})

        path = url.split("https://api.github.com", 1)[1]
        base_path, _, _query = path.partition("?")
        parts = base_path.strip("/").split("/")
        # /repos/{owner}/{name}/...
        assert parts[0] == "repos"
        slug = f"{parts[1]}/{parts[2]}".lower()
        tail = parts[3:]

        if method == "GET" and tail == ["pulls"]:
            if slug in self.repo_list_error_status:
                code = self.repo_list_error_status[slug]
                return _json_response(code, {"message": f"error {code}"})
            etag = self.repo_etags.get(slug, 'W/"v1"')
            open_prs = [
                pr
                for (r, _num), pr in sorted(self.prs.items())
                if r == slug and pr["state"] == "open"
            ]
            params = parse_qs(_query)
            per_page = int(params.get("per_page", ["50"])[0])
            page = int(params.get("page", ["1"])[0])
            start = (page - 1) * per_page
            end = start + per_page
            if page == 1 and headers.get("If-None-Match") == etag and len(open_prs) <= per_page:
                return RawHttpResponse(status=304, headers={"etag": etag}, body=b"")
            page_items = open_prs[start:end]
            resp_headers: dict[str, str] = {"etag": etag} if etag else {}
            if end < len(open_prs):
                resp_headers["link"] = (
                    f'<https://api.github.com/repos/{slug}/pulls'
                    f'?state=open&per_page={per_page}&page={page + 1}>; rel="next"'
                )
            return _json_response(200, page_items, headers=resp_headers)

        if method == "GET" and len(tail) == 2 and tail[0] == "pulls":
            pr_num = int(tail[1])
            if (slug, pr_num) in self.pr_error_status:
                code = self.pr_error_status[(slug, pr_num)]
                return _json_response(code, {"message": f"pr error {code}"})
            pr = self.prs.get((slug, pr_num))
            if pr is None:
                return _json_response(404, {"message": "Not Found"})
            pr_payload = dict(pr)
            if "changed_files" not in pr_payload:
                pr_payload["changed_files"] = len(self.files.get((slug, pr_num), []))
            return _json_response(200, pr_payload)

        if method == "GET" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "comments":
            pr_num = int(tail[1])
            return _json_response(200, list(self.comments.get((slug, pr_num), [])))

        if method == "GET" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "timeline":
            pr_num = int(tail[1])
            return _json_response(200, list(self.timelines.get((slug, pr_num), [])))

        if method == "GET" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "files":
            pr_num = int(tail[1])
            return _json_response(200, self.files.get((slug, pr_num), []))

        if method == "GET" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "reviews":
            pr_num = int(tail[1])
            return _json_response(200, list(self.reviews.get((slug, pr_num), [])))

        if method == "GET" and len(tail) == 3 and tail[0] == "commits" and tail[2] == "check-runs":
            sha = tail[1].lower()
            return _json_response(200, {"check_runs": self.check_runs.get((slug, sha), [])})

        if method == "GET" and len(tail) == 3 and tail[0] == "commits" and tail[2] == "statuses":
            sha = tail[1].lower()
            all_statuses = list(self.statuses.get((slug, sha), []))
            params = parse_qs(_query)
            per_page = int(params.get("per_page", ["100"])[0])
            page = int(params.get("page", ["1"])[0])
            start = (page - 1) * per_page
            end = start + per_page
            page_items = all_statuses[start:end]
            resp_headers: dict[str, str] = {}
            if end < len(all_statuses):
                resp_headers["link"] = (
                    f'<https://api.github.com/repos/{slug}/commits/{sha}/statuses'
                    f'?per_page={per_page}&page={page + 1}>; rel="next"'
                )
            return _json_response(200, page_items, headers=resp_headers)

        if method == "GET" and len(tail) == 3 and tail[0] == "commits" and tail[2] == "pulls":
            sha = tail[1].lower()
            matching_prs = [
                pr
                for (r, _num), pr in sorted(self.prs.items())
                if r == slug and str((pr.get("head") or {}).get("sha") or "").lower() == sha
            ]
            params = parse_qs(_query)
            per_page = int(params.get("per_page", ["100"])[0])
            page = int(params.get("page", ["1"])[0])
            start = (page - 1) * per_page
            end = start + per_page
            page_items = matching_prs[start:end]
            resp_headers = {}
            if end < len(matching_prs):
                resp_headers["link"] = (
                    f'<https://api.github.com/repos/{slug}/commits/{sha}/pulls'
                    f'?per_page={per_page}&page={page + 1}>; rel="next"'
                )
            return _json_response(200, page_items, headers=resp_headers)

        if method == "GET" and len(tail) == 3 and tail[0] == "actions" and tail[1] == "runs":
            run_id = int(tail[2])
            run_obj = self.workflow_runs.get((slug, run_id))
            if run_obj is None:
                return _json_response(404, {"message": "Not Found"})
            return _json_response(200, run_obj)

        if (
            method == "GET"
            and len(tail) == 4
            and tail[0] == "actions"
            and tail[1] == "runs"
            and tail[3] == "jobs"
        ):
            run_id = int(tail[2])
            if (
                (slug, run_id) not in self.workflow_runs
                and (slug, run_id) not in self.workflow_run_jobs
            ):
                return _json_response(404, {"message": "Not Found"})
            jobs_list = list(self.workflow_run_jobs.get((slug, run_id), []))
            return _json_response(200, {"total_count": len(jobs_list), "jobs": jobs_list})

        if method == "POST" and len(tail) == 2 and tail[0] == "statuses":
            sha = tail[1].lower()
            payload = json.loads(body.decode("utf-8")) if body else {}
            stored = {**payload, "creator": {"login": self.app_bot_login}}
            self.posted_statuses.append((slug, sha, stored))
            self.statuses.setdefault((slug, sha), []).insert(0, stored)
            return _json_response(201, stored)

        raise AssertionError(f"unhandled mock GitHub API request: {method} {path}")


class ReconciliationFixturesTests(unittest.TestCase):
    def _make_reconciler(
        self,
        server: FakeGitHubServer,
        *,
        profile_name: str = "active",
        repos: tuple[str, ...] = ("acme/widget",),
        checkpoint: ReconciliationCheckpoint | None = None,
        allow_actions_read: bool | None = None,
        trusted_audit_app_slugs: tuple[str, ...] = (),
        trusted_audit_creators: tuple[str, ...] = (),
        owner_logins: tuple[str, ...] = (),
    ) -> Reconciler:
        resolved_actions_read = (
            server.allow_actions_read if allow_actions_read is None else allow_actions_read
        )
        config = _make_config(
            profile_name=profile_name,
            repos=repos,
            allow_actions_read=resolved_actions_read,
        )
        provider = InstallationTokenProvider(
            config,
            transport=server.auth_transport,
            signer=_dummy_signer,
            clock=server.clock,
        )
        client = GitHubAppClient(
            provider,
            transport=server.api_transport,
            clock=server.clock,
            sleep=server.clock.sleep,
        )
        return Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            checkpoint=checkpoint,
            clock=server.clock,
            trusted_audit_app_slugs=trusted_audit_app_slugs,
            trusted_audit_creators=trusted_audit_creators,
            owner_logins=owner_logins,
        )

    def _signed_headers(
        self, body: bytes, *, delivery_id: str, event_type: str
    ) -> dict[str, str]:
        return {
            "X-Hub-Signature-256": compute_webhook_signature(body, WEBHOOK_HMAC_FIXTURE),
            "X-GitHub-Delivery": delivery_id,
            "X-GitHub-Event": event_type,
        }

    def test_duplicate_reordered_delayed_and_missing_webhooks_reconcile_via_polling(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            10,
            head_sha=SHA_B,
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
            etag='W/"etag-pr10-v1"',
        )
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_B, lane="claude")
        reconciler = self._make_reconciler(server, profile_name="active")

        # 1. Reordered / delayed webhook carrying STALE SHA_A after PR already moved to SHA_B.
        stale_body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 10, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        res1 = reconciler.handle_webhook(
            self._signed_headers(stale_body, delivery_id="deliv-stale-1", event_type="pull_request"),
            stale_body,
        )
        self.assertEqual(res1.status, "dispatched")
        assert res1.dispatch_receipt is not None
        pr_res = res1.dispatch_receipt.result[0]
        self.assertTrue(pr_res.stale_expected_head)
        self.assertEqual(pr_res.head_sha, SHA_B)
        self.assertEqual(pr_res.status, "published")
        self.assertEqual(pr_res.verdict.state, "success")
        # Published ONLY to live SHA_B, NEVER to stale SHA_A!
        self.assertEqual(len(server.posted_statuses), 1)
        self.assertEqual(server.posted_statuses[0][1], SHA_B)

        # 2. Duplicate delivery of the exact same X-GitHub-Delivery is suppressed immediately.
        res_dup = reconciler.handle_webhook(
            self._signed_headers(stale_body, delivery_id="deliv-stale-1", event_type="pull_request"),
            stale_body,
        )
        self.assertEqual(res_dup.status, "duplicate_delivery")
        self.assertEqual(len(server.posted_statuses), 1)

        # 3. Missing webhook for PR #11 (no webhook ever arrives!) — polling sweep converges it!
        server.set_pr(
            "acme/widget",
            11,
            head_sha=SHA_C,
            labels=("builder:claude", "needs-codex-audit", "codex-audit-done"),
            etag='W/"etag-pr11-v2"',
        )
        server.set_checks(
            "acme/widget",
            SHA_C,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_audit_publication_comment(
            "acme/widget",
            11,
            lane="codex",
            head_sha=SHA_C,
            verdict="PASS",
        )
        sweep1 = reconciler.poll_once()
        self.assertFalse(sweep1.halted)
        repo_res = sweep1.repositories[0]
        self.assertEqual(repo_res.status, "reconciled")
        by_pr = {item.pr_number: item for item in repo_res.pr_results}
        self.assertEqual(by_pr[10].status, "skipped_fresh")  # Freshness skip (already reconciled)!
        self.assertEqual(by_pr[11].status, "published")  # Missing webhook healed by poll!
        self.assertEqual(by_pr[11].verdict.state, "success")
        self.assertEqual(len(server.posted_statuses), 2)
        self.assertEqual(server.posted_statuses[1][1], SHA_C)

        # 4. Subsequent poll with unchanged ETag gets 304 Not Modified.
        sweep2 = reconciler.poll_once()
        self.assertTrue(sweep2.repositories[0].not_modified)
        self.assertEqual(sweep2.repositories[0].status, "not_modified")

    def test_fresh_state_latch_never_suppresses_same_head_reviewer_completion(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            22,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )

        first_pass_entered = threading.Event()
        release_first_pass = threading.Event()
        eval_calls = {"n": 0}

        def blocking_evaluator(snapshot: PullRequestSnapshot) -> Any:
            eval_calls["n"] += 1
            if eval_calls["n"] == 1:
                first_pass_entered.set()
                release_first_pass.wait(timeout=5.0)
            return default_metadata_gate_evaluator(snapshot)

        config = _make_config(
            profile_name="active", repos=("acme/widget",), allow_actions_read=True
        )
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider,
            transport=server.api_transport,
            clock=server.clock,
            sleep=server.clock.sleep,
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            evaluator=blocking_evaluator,
            clock=server.clock,
        )

        body_event_1 = json.dumps(
            {
                "action": "opened",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 22, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        body_event_2 = json.dumps(
            {
                "action": "labeled",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 22, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")

        results: dict[str, Any] = {}

        def worker_1() -> None:
            results["first"] = reconciler.handle_webhook(
                self._signed_headers(body_event_1, delivery_id="deliv-1", event_type="pull_request"),
                body_event_1,
            )

        def worker_2() -> None:
            results["second"] = reconciler.handle_webhook(
                self._signed_headers(body_event_2, delivery_id="deliv-2", event_type="pull_request"),
                body_event_2,
            )

        t1 = threading.Thread(target=worker_1)
        t1.start()
        self.assertTrue(first_pass_entered.wait(timeout=5.0))

        # While pass 1 is in-flight for (101, 22, SHA_A), Claude finishes its exact-HEAD audit on SHA_A!
        server.set_pr(
            "acme/widget",
            22,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        t2 = threading.Thread(target=worker_2)
        t2.start()

        # Give thread 2 a moment to set the fresh-state latch before releasing pass 1.
        threading.Event().wait(0.05)
        release_first_pass.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        # Must have evaluated TWICE (pass 1 pending, latched fresh pass 2 success)!
        self.assertEqual(eval_calls["n"], 2)
        pr_res_1 = results["first"].dispatch_receipt.result[0]
        pr_res_2 = results["second"].dispatch_receipt.result[0]
        self.assertEqual(pr_res_1.evaluation_passes, 2)
        self.assertTrue(pr_res_2.coalesced)
        self.assertEqual(pr_res_1.verdict.state, "success")
        self.assertEqual(pr_res_2.verdict.state, "success")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

    def test_shadow_profile_observes_without_any_remote_mutations(self) -> None:
        server = FakeGitHubServer(profile_name="shadow", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            5,
            head_sha=SHA_A,
            labels=("builder:codex", "claude-audit-done"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        reconciler = self._make_reconciler(server, profile_name="shadow")
        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        pr_res = sweep.repositories[0].pr_results[0]
        self.assertEqual(pr_res.status, "shadow_observed")
        self.assertEqual(pr_res.verdict.state, "success")
        self.assertEqual(server.posted_statuses, [])

    def test_author_exclusion_and_ci_gate_in_default_evaluator(self) -> None:
        # Builder cannot satisfy its own independent review requirement.
        self_reviewed = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=1,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "codex-audit-done"),
            head_ref="feat/a",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=({"name": "ci", "status": "completed", "conclusion": "success"},),
        )
        verdict = default_metadata_gate_evaluator(self_reviewed)
        self.assertEqual(verdict.state, "pending")
        self.assertEqual(verdict.reasons, ("independent_review_required",))

        # Failing CI blocks gate even with independent review done.
        failing_ci = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=2,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "claude-audit-done"),
            head_ref="feat/b",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=({"name": "ci", "status": "completed", "conclusion": "failure"},),
        )
        verdict_ci = default_metadata_gate_evaluator(failing_ci)
        self.assertEqual(verdict_ci.state, "failure")
        self.assertEqual(verdict_ci.reasons, ("ci_failed",))

    def test_webhook_rejects_unallowlisted_repo_and_handles_installation_deleted(self) -> None:
        server = FakeGitHubServer(profile_name="active")
        reconciler = self._make_reconciler(server, profile_name="active", repos=("acme/widget",))

        other_body = json.dumps(
            {
                "action": "opened",
                "repository": {"id": 999, "full_name": "evil/other"},
                "pull_request": {"number": 1, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        res_other = reconciler.handle_webhook(
            self._signed_headers(other_body, delivery_id="deliv-other", event_type="pull_request"),
            other_body,
        )
        self.assertEqual(res_other.status, "repository_not_allowed")
        self.assertEqual(server.posted_statuses, [])

        # Installation deletion webhook immediately halts mutations.
        deleted_body = json.dumps(
            {
                "action": "deleted",
                "installation": {"id": 789012},
            }
        ).encode("utf-8")
        res_del = reconciler.handle_webhook(
            self._signed_headers(deleted_body, delivery_id="deliv-del", event_type="installation"),
            deleted_body,
        )
        self.assertEqual(res_del.status, "halted")
        self.assertIsNotNone(res_del.owner_action)
        self.assertTrue(reconciler.client.token_provider.is_halted)

    def test_optional_checkpoint_file_roundtrip_and_delivery_ttl(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        dedupe = DeliveryDeduplicator(max_entries=2, ttl_seconds=60, clock=clock)
        self.assertFalse(dedupe.check_and_record("d1"))
        self.assertTrue(dedupe.check_and_record("d1"))
        clock.advance(61)
        self.assertFalse(dedupe.check_and_record("d1"))  # Expired after TTL

        with tempfile.TemporaryDirectory() as tmpdir:
            ckpt_path = Path(tmpdir) / "checkpoint.json"
            server = FakeGitHubServer(profile_name="shadow")
            server.set_pr("acme/widget", 3, head_sha=SHA_A, etag='W/"ckpt-v1"')
            ckpt = ReconciliationCheckpoint.load(ckpt_path)
            reconciler = self._make_reconciler(server, profile_name="shadow", checkpoint=ckpt)
            reconciler.poll_once()

            self.assertTrue(ckpt_path.is_file())
            reloaded = ReconciliationCheckpoint.load(ckpt_path)
            self.assertEqual(reloaded.pr_heads["acme/widget#3"], SHA_A)
            self.assertTrue(any(v == 'W/"ckpt-v1"' for v in reloaded.etags.values()))

    def test_evaluation_coordinator_serializes_without_deadlock(self) -> None:
        coord = EvaluationCoordinator()
        res, passes, coalesced = coord.run(("101", 1, SHA_A), lambda: "verdict")
        self.assertEqual(res, "verdict")
        self.assertEqual(passes, 1)
        self.assertFalse(coalesced)

    def test_labels_alone_and_stale_head_audit_never_produce_success(self) -> None:
        # 1. PR labels alone without exact-HEAD audit evidence MUST stay pending.
        label_only = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=10,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=({"name": "ci", "status": "completed", "conclusion": "success"},),
        )
        verdict = default_metadata_gate_evaluator(label_only)
        self.assertEqual(verdict.state, "pending")
        self.assertEqual(verdict.reasons, ("audit_pending",))

        # 2. Attested canonical CODE_MOWER_AUDIT_PUBLICATION comment for SHA_A passes SHA_A,
        #    but does NOT carry over when PR advances to SHA_B even if label remains!
        wf_sha = "d" * 40
        value_a = {
            "schema": audit_publication.SCHEMA,
            "repository_id": 101,
            "pr_number": 10,
            "head_sha_start": SHA_A,
            "head_sha_end": SHA_A,
            "lane": "claude",
            "verdict": "PASS",
            "created_at": 1_770_000_010,
            "source_run_id": 5001,
            "source_run_attempt": 1,
            "source_job_id": 5002,
        }
        trusted_comment_a = {
            "id": 100,
            "user": {"login": "github-actions[bot]"},
            "body": audit_publication.render(value_a, {"id": 9100, "head_sha": wf_sha}, 100),
        }
        pub_run_a = _make_publication_run(
            value_a, run_id=9100, comment_id=100, workflow_head_sha=wf_sha
        )
        pass_a = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=10,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=({"name": "ci", "status": "completed", "conclusion": "success"},),
            comments=(trusted_comment_a,),
            publication_runs={9100: pub_run_a},
            actions_read_enabled=True,
        )
        self.assertEqual(default_metadata_gate_evaluator(pass_a).state, "success")

        # After new commit SHA_B is pushed, stale SHA_A comment + label MUST fail closed to pending.
        # Even a spoofed comment from an untrusted user for SHA_B MUST be rejected!
        value_b = {**value_a, "head_sha_start": SHA_B, "head_sha_end": SHA_B, "created_at": 1_770_000_020}
        spoofed_comment_b = {
            "id": 101,
            "user": {"login": "untrusted-contributor"},
            "body": audit_publication.render(value_b, {"id": 9200, "head_sha": wf_sha}, 101),
        }
        pub_run_b = _make_publication_run(
            value_b, run_id=9200, comment_id=101, workflow_head_sha=wf_sha
        )
        pushed_b = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=10,
            head_sha=SHA_B,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:01:00Z",
            default_branch="main",
            check_runs=({"name": "ci", "status": "completed", "conclusion": "success"},),
            comments=(trusted_comment_a, spoofed_comment_b),
            publication_runs={9100: pub_run_a, 9200: pub_run_b},
            actions_read_enabled=True,
        )
        self.assertEqual(default_metadata_gate_evaluator(pushed_b).state, "pending")

        # 3. Self-audit exact-HEAD status from the PR's own builder lane cannot pass gate.
        self_audit_b = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=10,
            head_sha=SHA_B,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex",),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:01:00Z",
            check_runs=({"name": "ci", "status": "completed", "conclusion": "success"},),
            commit_statuses=(
                {
                    "context": "code-mower/audit/codex",
                    "state": "success",
                    "creator": {"login": "github-actions[bot]"},
                },
            ),
        )
        self.assertEqual(default_metadata_gate_evaluator(self_audit_b).state, "pending")

    def test_audit_status_and_check_run_forgery_by_untrusted_or_author_is_rejected(self) -> None:
        # 1. By DEFAULT (empty trusted_audit_app_slugs=() and trusted_audit_creators=()),
        #    BOTH github-actions[bot] commit statuses AND github-actions check runs MUST BE
        #    REJECTED (blocking PR-branch workflow forgery!).
        for forged_default_status in (
            # PR-branch workflow running as github-actions[bot]
            {
                "context": "code-mower/audit/claude",
                "state": "success",
                "creator": {"login": "github-actions[bot]"},
            },
            # PR author forging their own audit status
            {
                "context": "code-mower/audit/claude",
                "state": "success",
                "creator": {"login": "dev"},
            },
            # Arbitrary write-access contributor forging an audit status
            {
                "context": "code-mower/audit/claude",
                "state": "success",
                "creator": {"login": "malicious-collaborator"},
            },
            # Missing creator and app metadata (unauthenticated)
            {
                "context": "code-mower/audit/claude",
                "state": "success",
            },
            # Untrusted app slug
            {
                "context": "code-mower/audit/claude",
                "state": "success",
                "app": {"slug": "rogue-status-app"},
            },
        ):
            snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=77,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/forge",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"},),
                commit_statuses=(forged_default_status,),
            )
            verdict = default_metadata_gate_evaluator(snap)
            self.assertEqual(verdict.state, "pending")
            self.assertEqual(verdict.reasons, ("audit_pending",))

        # 2. Even if a caller misconfigures trusted_audit_creators to include the PR author,
        #    self-authored commit statuses are ALWAYS rejected!
        self_status_snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=77,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/forge",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"},),
            commit_statuses=(
                {
                    "context": "code-mower/audit/claude",
                    "state": "success",
                    "creator": {"login": "dev"},
                },
            ),
        )
        self.assertEqual(
            default_metadata_gate_evaluator(
                self_status_snap,
                trusted_audit_creators=("dev", "dedicated-audit-bot[bot]"),
            ).state,
            "pending",
        )

        # 3. By DEFAULT, github-actions check runs, untrusted app check runs, and missing-app
        #    check runs MUST ALL be rejected! Only explicit opt-in with a dedicated app passes.
        for forged_check in (
            {
                "id": 0,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "github-actions"},
            },
            {
                "id": 1,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
            },
            {
                "id": 2,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "rogue-ci-app"},
            },
            {
                "id": 3,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "dedicated-audit-app"},
                "creator": {"login": "dev"},
            },
        ):
            snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=78,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/forge-check",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                check_runs=(
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    forged_check,
                ),
            )
            self.assertEqual(default_metadata_gate_evaluator(snap).state, "pending")
            self.assertEqual(
                default_metadata_gate_evaluator(
                    snap,
                    trusted_audit_app_slugs=("dedicated-audit-app",),
                    trusted_audit_creators=("dedicated-audit-bot[bot]",),
                ).state,
                "pending",
            )

        # 4. With explicit opt-in for a dedicated non-github-actions bot, untrusted forged status
        #    arriving AFTER a trusted blocked status cannot override it.
        trusted_blocked_with_spoof = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=79,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/spoof-override",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"},),
            commit_statuses=(
                # Newer spoofed 'success' by PR author MUST be ignored!
                {
                    "context": "code-mower/audit/claude",
                    "state": "success",
                    "creator": {"login": "dev"},
                },
                # Trusted 'failure' by dedicated opt-in bot MUST remain authoritative!
                {
                    "context": "code-mower/audit/claude",
                    "state": "failure",
                    "creator": {"login": "dedicated-audit-bot[bot]"},
                },
            ),
        )
        self.assertEqual(
            default_metadata_gate_evaluator(
                trusted_blocked_with_spoof,
                trusted_audit_creators=("dedicated-audit-bot[bot]",),
            ).state,
            "failure",
        )

    def test_audit_check_run_ordering_prefers_newer_in_progress_rerun_over_older_completed(
        self,
    ) -> None:
        # Explicit opt-in for a dedicated non-github-actions audit app:
        opt_in_apps = ("dedicated-audit-app",)
        # Older completed PASS run has completed_at set; newer in-progress rerun has
        # completed_at=None and later started_at -> MUST yield pending, NOT stale success!
        rerun_in_progress = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=19,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/rerun",
            base_ref="main",
            updated_at="2026-12-07T00:05:00Z",
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 100,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-07T00:00:00Z",
                    "completed_at": "2026-12-07T00:02:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
                {
                    "id": 200,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "in_progress",
                    "conclusion": None,
                    "started_at": "2026-12-07T00:04:00Z",
                    "completed_at": None,
                    "app": {"slug": "dedicated-audit-app"},
                },
            ),
        )
        verdict_in_progress = default_metadata_gate_evaluator(
            rerun_in_progress, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_in_progress.state, "pending")
        self.assertEqual(verdict_in_progress.reasons, ("audit_pending",))

        # Newly queued rerun with started_at=None and higher check-run ID also overrides stale PASS.
        rerun_queued = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=19,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/rerun",
            base_ref="main",
            updated_at="2026-12-07T00:05:00Z",
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 100,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-07T00:00:00Z",
                    "completed_at": "2026-12-07T00:02:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
                {
                    "id": 250,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "queued",
                    "conclusion": None,
                    "started_at": None,
                    "completed_at": None,
                    "app": {"slug": "dedicated-audit-app"},
                },
            ),
        )
        verdict_queued = default_metadata_gate_evaluator(
            rerun_queued, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_queued.state, "pending")
        self.assertEqual(verdict_queued.reasons, ("audit_pending",))

        # Once the newer rerun completes with success, the gate passes cleanly under opt-in.
        rerun_completed = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=19,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/rerun",
            base_ref="main",
            updated_at="2026-12-07T00:06:00Z",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 100,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "failure",
                    "started_at": "2026-12-07T00:00:00Z",
                    "completed_at": "2026-12-07T00:02:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
                {
                    "id": 200,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-07T00:04:00Z",
                    "completed_at": "2026-12-07T00:06:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
            ),
        )
        verdict_done = default_metadata_gate_evaluator(
            rerun_completed, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_done.state, "success")

    def test_affirmative_ci_evidence_required_rejects_zero_ci_and_unknown_conclusions(
        self,
    ) -> None:
        wf_sha = "d" * 40
        value = {
            "schema": audit_publication.SCHEMA,
            "repository_id": 101,
            "pr_number": 88,
            "head_sha_start": SHA_A,
            "head_sha_end": SHA_A,
            "lane": "claude",
            "verdict": "PASS",
            "created_at": 1_770_000_010,
            "source_run_id": 7001,
            "source_run_attempt": 1,
            "source_job_id": 7002,
        }
        comment = {
            "id": 880,
            "user": {"login": "github-actions[bot]"},
            "body": audit_publication.render(value, {"id": 9880, "head_sha": wf_sha}, 880),
        }
        pub_run = _make_publication_run(
            value, run_id=9880, comment_id=880, workflow_head_sha=wf_sha
        )

        # 1. Zero non-gate/non-audit CI checks -> MUST stay pending even with attested audit PASS!
        no_ci = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=88,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/no-ci",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            check_runs=(),
            commit_statuses=(),
            comments=(comment,),
            publication_runs={9880: pub_run},
            actions_read_enabled=True,
        )
        verdict_no_ci = default_metadata_gate_evaluator(no_ci)
        self.assertEqual(verdict_no_ci.state, "pending")
        self.assertEqual(verdict_no_ci.reasons, ("ci_missing",))
        self.assertIn("affirmative CI", verdict_no_ci.description)

        # 2. Unknown/unrecognized conclusion (e.g. "stale" / "mystery") -> MUST stay pending!
        for unknown_conclusion in ("stale", "unrecognized_state", ""):
            unknown_ci = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=88,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/unknown-ci",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                check_runs=(
                    {
                        "name": "ci/unit",
                        "status": "completed",
                        "conclusion": unknown_conclusion,
                    },
                ),
                comments=(comment,),
                publication_runs={9880: pub_run},
                actions_read_enabled=True,
            )
            verdict_unknown = default_metadata_gate_evaluator(unknown_ci)
            self.assertEqual(verdict_unknown.state, "pending")
            self.assertEqual(verdict_unknown.reasons, ("ci_pending",))

        # 3. Affirmative passing conclusions ("success", "neutral", "skipped") pass cleanly!
        for ok_conclusion in ("success", "neutral", "skipped"):
            ok_ci = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=88,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/ok-ci",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
                check_runs=(
                    {
                        "name": "ci/unit",
                        "status": "completed",
                        "conclusion": ok_conclusion,
                    },
                ),
                comments=(comment,),
                publication_runs={9880: pub_run},
                actions_read_enabled=True,
            )
            self.assertEqual(default_metadata_gate_evaluator(ok_ci).state, "success")

    def test_changed_files_missing_protected_path_and_test_integrity_guardrails(self) -> None:
        wf_sha = "d" * 40
        value = {
            "schema": audit_publication.SCHEMA,
            "repository_id": 101,
            "pr_number": 91,
            "head_sha_start": SHA_A,
            "head_sha_end": SHA_A,
            "lane": "claude",
            "verdict": "PASS",
            "created_at": 1_770_000_010,
            "source_run_id": 7101,
            "source_run_attempt": 1,
            "source_job_id": 7102,
        }
        comment = {
            "id": 910,
            "user": {"login": "github-actions[bot]"},
            "body": audit_publication.render(value, {"id": 9910, "head_sha": wf_sha}, 910),
        }
        pub_run = _make_publication_run(
            value, run_id=9910, comment_id=910, workflow_head_sha=wf_sha
        )

        def _snap(
            changed_files: Any,
            *,
            owner_approved: bool = False,
        ) -> PullRequestSnapshot:
            return PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=91,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/policy",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=changed_files,
                check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"},),
                comments=(comment,),
                publication_runs={9910: pub_run},
                actions_read_enabled=True,
                owner_approved=owner_approved,
            )

        # (a) Missing changed-file metadata -> fail closed pending (never success).
        missing_verdict = default_metadata_gate_evaluator(_snap(None))
        self.assertEqual(missing_verdict.state, "pending")
        self.assertEqual(missing_verdict.reasons, ("policy_evidence_unavailable",))

        # (b) Protected path modified without owner approval -> fail closed pending.
        for protected_path in (
            ".github/workflows/ci.yml",
            ".github/CODEOWNERS",
            "CODEOWNERS",
            ".code-mower/config.yml",
        ):
            prot_verdict = default_metadata_gate_evaluator(
                _snap((ChangedFileMetadata(protected_path, "modified", 3, 1),))
            )
            self.assertEqual(prot_verdict.state, "pending")
            self.assertEqual(prot_verdict.reasons, ("protected_path_owner_approval_required",))
            # With explicit owner approval -> passes cleanly.
            self.assertEqual(
                default_metadata_gate_evaluator(
                    _snap(
                        (ChangedFileMetadata(protected_path, "modified", 3, 1),),
                        owner_approved=True,
                    )
                ).state,
                "success",
            )

        # (c) Test-integrity guard: deleted or emptied test files fail closed without owner approval.
        for bad_test_file in (
            ChangedFileMetadata("tests/test_auth.py", "removed", 0, 45),
            ChangedFileMetadata("tests/test_auth.py", "modified", 0, 20),
            ChangedFileMetadata("src/auth_test.ts", "removed", 0, 12),
        ):
            ti_verdict = default_metadata_gate_evaluator(_snap((bad_test_file,)))
            self.assertEqual(ti_verdict.state, "failure")
            self.assertEqual(ti_verdict.reasons, ("test_integrity_guard_triggered",))

        # Normal test modification (additions > 0) passes cleanly!
        ok_test_edit = default_metadata_gate_evaluator(
            _snap((ChangedFileMetadata("tests/test_auth.py", "modified", 10, 4),))
        )
        self.assertEqual(ok_test_edit.state, "success")

        # (d) End-to-end through Reconciler (default fetch_files_metadata=True):
        #     protected workflow file in /pulls/{n}/files with patch stripped still withholds success.
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 92, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        server.files[("acme/widget", 92)] = [
            {
                "filename": ".github/workflows/release.yml",
                "status": "modified",
                "additions": 2,
                "deletions": 1,
                "patch": "@@ -1 +1 @@ SECRET PATCH MUST BE STRIPPED",
            }
        ]
        reconciler = self._make_reconciler(server, profile_name="active")
        res = reconciler.reconcile_pr("acme/widget", 92, source="poll")
        self.assertEqual(res.verdict.state, "pending")
        self.assertEqual(res.verdict.reasons, ("protected_path_owner_approval_required",))

    def test_commit_statuses_included_in_ci_verdict_latest_per_context(self) -> None:
        opt_in_creators = ("dedicated-audit-bot[bot]",)
        # Failing CI commit status blocks gate even with passing check_runs + exact-HEAD audit.
        failing_status = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=2,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex",),
            head_ref="feat/b",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=({"name": "ci/gh", "status": "completed", "conclusion": "success"},),
            commit_statuses=(
                {"context": "code-mower/gate", "state": "failure"},
                {"context": "ci/buildkite", "state": "failure"},
                {
                    "context": "code-mower/audit/claude",
                    "state": "success",
                    "creator": {"login": "dedicated-audit-bot[bot]"},
                },
            ),
        )
        verdict_fail = default_metadata_gate_evaluator(
            failing_status, trusted_audit_creators=opt_in_creators
        )
        self.assertEqual(verdict_fail.state, "failure")
        self.assertEqual(verdict_fail.reasons, ("ci_failed",))

        # Pending CI commit status keeps gate pending.
        pending_status = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=2,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex",),
            head_ref="feat/b",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            commit_statuses=(
                {"context": "ci/circle", "state": "pending"},
                {
                    "context": "code-mower/audit/claude",
                    "state": "success",
                    "creator": {"login": "dedicated-audit-bot[bot]"},
                },
            ),
        )
        verdict_pending = default_metadata_gate_evaluator(
            pending_status, trusted_audit_creators=opt_in_creators
        )
        self.assertEqual(verdict_pending.state, "pending")
        self.assertEqual(verdict_pending.reasons, ("ci_pending",))

        # Newer success status supersedes older failure for same context; gate context ignored.
        recovered_status = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=2,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex",),
            head_ref="feat/b",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            commit_statuses=(
                {"context": "code-mower/gate", "state": "failure"},
                {"context": "ci/buildkite", "state": "success"},
                {"context": "ci/buildkite", "state": "failure"},
                {
                    "context": "code-mower/audit/claude",
                    "state": "success",
                    "creator": {"login": "dedicated-audit-bot[bot]"},
                },
            ),
        )
        verdict_ok = default_metadata_gate_evaluator(
            recovered_status, trusted_audit_creators=opt_in_creators
        )
        self.assertEqual(verdict_ok.state, "success")

    def test_304_pr_listing_still_reconciles_open_prs_for_missed_ci_and_audit_webhooks(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            14,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
            etag='W/"etag-unchanged"',
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "in_progress", "conclusion": None}],
        )
        reconciler = self._make_reconciler(server, profile_name="active")

        # Sweep 1 (HTTP 200): PR #14 is pending on CI.
        sweep1 = reconciler.poll_once()
        self.assertEqual(sweep1.repositories[0].pr_results[0].verdict.state, "pending")

        # CI finishes AND Claude exact-HEAD audit passes WITHOUT bumping PR listing ETag
        # (simulating dropped CI & audit webhooks!).
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")

        # Sweep 2 receives HTTP 304 on /pulls, yet STILL reconciles cached open PR #14!
        sweep2 = reconciler.poll_once()
        repo2 = sweep2.repositories[0]
        self.assertTrue(repo2.not_modified)
        self.assertEqual(len(repo2.pr_results), 1)
        self.assertEqual(repo2.pr_results[0].status, "published")
        self.assertEqual(repo2.pr_results[0].verdict.state, "success")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

    def test_allowlisted_repo_404_halts_mutations_and_surfaces_owner_action(self) -> None:
        server = FakeGitHubServer(profile_name="active")
        server.repo_list_error_status["acme/widget"] = 404
        reconciler = self._make_reconciler(server, profile_name="active")

        sweep = reconciler.poll_once()
        self.assertTrue(sweep.halted)
        self.assertTrue(reconciler.client.token_provider.is_halted)
        self.assertIsNotNone(sweep.owner_action)
        self.assertEqual(sweep.owner_action.http_status, 404)
        self.assertEqual(sweep.owner_action.reason, "credentials_unavailable")
        self.assertEqual(sweep.repositories[0].status, "halted")

    def test_head_race_reacquires_lock_for_actual_fetched_snapshot_head(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 30, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_B, lane="claude", pr_numbers=(30,))

        acquired_keys: list[tuple[str, int, str]] = []

        class RecordingCoordinator(EvaluationCoordinator):
            def run(self, key: tuple[str, int, str], fn: Any) -> tuple[Any, int, bool]:
                acquired_keys.append(key)
                return super().run(key, fn)

        config = _make_config(
            profile_name="active", repos=("acme/widget",), allow_actions_read=True
        )
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        original_get_pr = client.get_pull_request
        calls = {"n": 0}

        def racing_get_pr(repo: str, pr_number: int, *, use_etag: bool = False) -> Any:
            calls["n"] += 1
            if calls["n"] == 2:
                # Push advances PR #30 from SHA_A to SHA_B right after initial fetch!
                server.set_pr("acme/widget", 30, head_sha=SHA_B, labels=("builder:codex",))
            return original_get_pr(repo, pr_number, use_etag=use_etag)

        client.get_pull_request = racing_get_pr  # type: ignore[method-assign]
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            coordinator=RecordingCoordinator(),
            clock=server.clock,
        )

        res = reconciler.reconcile_pr("acme/widget", 30, source="poll")
        self.assertEqual(res.status, "published")
        self.assertEqual(res.head_sha, SHA_B)
        # First lock was SHA_A (released on race), second lock was SHA_B (published).
        self.assertEqual(acquired_keys, [("101", 30, SHA_A), ("101", 30, SHA_B)])
        self.assertEqual(len(server.posted_statuses), 1)
        self.assertEqual(server.posted_statuses[0][1], SHA_B)

    def test_head_advance_during_changed_files_collection_discards_stale_snapshot_and_retries(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 31, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude", pr_numbers=(31,))
        server.add_attested_audit("acme/widget", SHA_B, lane="claude", pr_numbers=(31,))

        reconciler = self._make_reconciler(server, profile_name="active")
        orig_files = reconciler.client.list_pull_files_metadata
        files_calls = {"n": 0}

        def racing_files(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files_calls["n"] += 1
            if files_calls["n"] == 1:
                # Push advances PR #31 from SHA_A to SHA_B mid-snapshot during /pulls/31/files!
                server.set_pr("acme/widget", 31, head_sha=SHA_B, labels=("builder:codex",))
            return orig_files(repo, pr_number, **kw)

        reconciler.client.list_pull_files_metadata = racing_files  # type: ignore[method-assign]
        res = reconciler.reconcile_pr("acme/widget", 31, source="poll")
        self.assertEqual(res.status, "published")
        self.assertEqual(res.head_sha, SHA_B)
        self.assertEqual(res.verdict.state, "success")
        # Mixed-HEAD SHA_A snapshot was discarded; ONLY fresh SHA_B was published!
        self.assertEqual(len(server.posted_statuses), 1)
        self.assertEqual(server.posted_statuses[0][1], SHA_B)
        self.assertEqual(files_calls["n"], 2)

    def test_delivery_deduplicator_preserves_chronological_expiry_on_duplicate_hit(self) -> None:
        clock = FakeClock(1_000.0)
        dedupe = DeliveryDeduplicator(max_entries=10, ttl_seconds=60, clock=clock)
        self.assertFalse(dedupe.check_and_record("d1"))  # t=1000
        clock.advance(50)
        self.assertFalse(dedupe.check_and_record("d2"))  # t=1050
        clock.advance(5)
        self.assertTrue(dedupe.check_and_record("d1"))  # duplicate hit at t=1055
        clock.advance(6)  # t=1061 -> d1 (t=1000) MUST have expired, d2 (t=1050) still valid
        self.assertFalse(dedupe.check_and_record("d1"))
        self.assertTrue(dedupe.check_and_record("d2"))

    def test_poll_once_isolates_single_pr_api_error_without_starving_other_prs(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 40, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/widget", 41, head_sha=SHA_B, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_B, lane="claude")
        # PR #40 encounters a transient HTTP 500; PR #41 is healthy.
        server.pr_error_status[("acme/widget", 40)] = 500

        reconciler = self._make_reconciler(server, profile_name="active")
        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[40].status, "error")
        self.assertEqual(by_pr[40].error, "HTTP 500")
        self.assertEqual(by_pr[41].status, "published")
        self.assertEqual(by_pr[41].verdict.state, "success")

    def test_failed_webhook_dispatch_does_not_suppress_redelivery(self) -> None:
        server = FakeGitHubServer(profile_name="active")
        attempts = {"n": 0}

        class FlakyDispatcher:
            def dispatch(self, task: ReconciliationTask) -> Any:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise TaskDispatchError("temporary queue outage")
                return InlineTaskDispatcher(lambda _t: "ok").dispatch(task)

        config = _make_config(profile_name="active", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            dispatcher=FlakyDispatcher(),
            clock=server.clock,
        )

        body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 50, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        headers = self._signed_headers(body, delivery_id="deliv-retry-1", event_type="pull_request")

        with self.assertRaises(TaskDispatchError):
            reconciler.handle_webhook(headers, body)

        # Redelivery of the exact same X-GitHub-Delivery MUST succeed instead of being dropped!
        retry_res = reconciler.handle_webhook(headers, body)
        self.assertEqual(retry_res.status, "dispatched")
        self.assertEqual(attempts["n"], 2)

    def test_reconciler_preserves_explicitly_supplied_empty_delivery_deduplicator(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        custom_dedupe = DeliveryDeduplicator(max_entries=5, ttl_seconds=15, clock=server.clock)
        self.assertEqual(len(custom_dedupe), 0)  # Falsy when empty!

        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            deduplicator=custom_dedupe,
            clock=server.clock,
        )
        self.assertIs(reconciler.deduplicator, custom_dedupe)

        # Verify the custom 15s TTL is actually honored (not default 86400s).
        payload = json.dumps({"zen": "custom ttl"}).encode("utf-8")
        headers = self._signed_headers(payload, delivery_id="d-custom-ttl", event_type="ping")
        self.assertEqual(reconciler.handle_webhook(headers, payload).status, "ping_ok")
        self.assertEqual(reconciler.handle_webhook(headers, payload).status, "duplicate_delivery")
        server.clock.advance(16)
        self.assertEqual(reconciler.handle_webhook(headers, payload).status, "ping_ok")

    def test_shared_head_open_prs_publish_order_independent_conservative_status(self) -> None:
        # Two open PRs share SHA_A: PR #1 passes independent exact-HEAD audit,
        # PR #2 is blocked. Regardless of evaluation order (1, 2) or (2, 1),
        # only ONE conservative status is published with identical state & description.
        published_by_order: list[dict[str, Any]] = []
        for reverse_order in (False, True):
            server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
            server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
            server.set_pr(
                "acme/widget",
                2,
                head_sha=SHA_A,
                labels=("builder:codex", "claude-audit-blocked"),
            )
            server.set_checks(
                "acme/widget",
                SHA_A,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
            server.add_attested_audit("acme/widget", SHA_A, lane="claude")

            reconciler = self._make_reconciler(server, profile_name="active")
            if reverse_order:
                orig_list = reconciler.client.list_open_pulls

                def _reversed_list(
                    repo: str,
                    _orig: Any = orig_list,
                    **kw: Any,
                ) -> Any:
                    pulls, not_modified, etag = _orig(repo, **kw)
                    return list(reversed(pulls)), not_modified, etag

                reconciler.client.list_open_pulls = _reversed_list  # type: ignore[method-assign]

            sweep = reconciler.poll_once()
            self.assertFalse(sweep.halted)
            # Published ONCE for shared SHA_A (zero oscillation between PR #1 and PR #2!).
            self.assertEqual(len(server.posted_statuses), 1)
            posted_payload = server.posted_statuses[0][2]
            self.assertEqual(posted_payload["state"], "failure")
            self.assertIn("#1, #2", posted_payload["description"])
            published_by_order.append(posted_payload)

            # A direct webhook for passing PR #1 must STILL respect blocked peer PR #2!
            pr1_res = reconciler.reconcile_pr("acme/widget", 1, source="webhook")
            self.assertEqual(pr1_res.status, "skipped_unchanged")
            self.assertEqual(pr1_res.verdict.state, "failure")
            self.assertEqual(len(server.posted_statuses), 1)

        self.assertEqual(published_by_order[0], published_by_order[1])

    def test_unattested_audit_publication_comment_is_not_accepted_as_pass(self) -> None:
        # 1. Raw CODE_MOWER_AUDIT_PUBLICATION comment with NO matching completed-success
        #    publication workflow run/receipt MUST NOT be accepted as PASS (stays pending)
        #    even when actions_read_enabled=True!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            51,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_audit_publication_comment(
            "acme/widget",
            51,
            lane="claude",
            head_sha=SHA_A,
            verdict="PASS",
            comment_id=510,
            run_id=9510,
            attested=False,
        )
        reconciler = self._make_reconciler(server, profile_name="active")
        res_unattested = reconciler.reconcile_pr("acme/widget", 51, source="poll")
        self.assertEqual(res_unattested.verdict.state, "pending")
        self.assertEqual(res_unattested.verdict.reasons, ("audit_pending",))

        # 2. Failed, in-progress, wrong-workflow, wrong-branch, rerun, or mismatched-job
        #    real workflow-run provenance MUST NEVER pass!
        wf_sha = "d" * 40
        value = {
            "schema": audit_publication.SCHEMA,
            "repository_id": 101,
            "pr_number": 52,
            "head_sha_start": SHA_A,
            "head_sha_end": SHA_A,
            "lane": "claude",
            "verdict": "PASS",
            "created_at": 1_770_000_050,
            "source_run_id": 6001,
            "source_run_attempt": 1,
            "source_job_id": 6002,
        }
        comment = {
            "id": 520,
            "user": {"login": "github-actions[bot]"},
            "body": audit_publication.render(value, {"id": 9520, "head_sha": wf_sha}, 520),
        }
        base_run = _make_publication_run(
            value, run_id=9520, comment_id=520, workflow_head_sha=wf_sha
        )

        # Even if a raw check-run happens to carry the receipt name, without real Actions
        # workflow-run provenance in snapshot.publication_runs it MUST NOT pass!
        check_run_only_snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=52,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 9521,
                    "name": audit_publication.receipt_name(value, 520),
                    "head_sha": wf_sha,
                    "status": "completed",
                    "conclusion": "success",
                    "details_url": "https://github.com/acme/widget/actions/runs/9520/job/9521",
                    "app": {"slug": "github-actions"},
                },
            ),
            comments=(comment,),
            actions_read_enabled=True,
        )
        verdict_cr_only = default_metadata_gate_evaluator(check_run_only_snap)
        self.assertEqual(verdict_cr_only.state, "pending")
        self.assertEqual(verdict_cr_only.reasons, ("audit_pending",))

        for bad_run in (
            {**base_run, "status": "in_progress", "conclusion": None},
            {**base_run, "status": "completed", "conclusion": "failure"},
            {**base_run, "path": ".github/workflows/untrusted.yml"},
            {**base_run, "name": "Untrusted Workflow"},
            {**base_run, "event": "pull_request"},
            {**base_run, "head_branch": "feat/attacker"},
            {**base_run, "run_attempt": 2},
            {
                **base_run,
                "publication_jobs": [
                    {
                        "id": 9820,
                        "run_id": 9520,
                        "name": audit_publication.receipt_name(value, 520),
                        "status": "completed",
                        "conclusion": "failure",
                    }
                ],
            },
            {**base_run, "publication_jobs": []},
        ):
            bad_snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=52,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/x",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
                check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"},),
                comments=(comment,),
                publication_runs={9520: bad_run},
                actions_read_enabled=True,
            )
            bad_verdict = default_metadata_gate_evaluator(bad_snap)
            self.assertEqual(bad_verdict.state, "pending")
            self.assertEqual(bad_verdict.reasons, ("audit_pending",))

        # 3. Completed-success real workflow run with matching receipt job passes cleanly!
        ok_run_snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=52,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"},),
            comments=(comment,),
            publication_runs={9520: base_run},
            actions_read_enabled=True,
        )
        self.assertEqual(default_metadata_gate_evaluator(ok_run_snap).state, "success")

    def test_concurrent_webhook_and_poll_serialize_on_shared_head_without_stale_publish(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            1,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_pr(
            "acme/widget",
            2,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )

        reconciler = self._make_reconciler(server, profile_name="active")
        poll_entered_eval = threading.Event()
        release_poll_eval = threading.Event()
        real_eval = reconciler._evaluator
        in_critical = {"count": 0, "max_concurrent": 0}
        guard = threading.Lock()
        first_hit = {"done": False}

        def gated_eval(snapshot: PullRequestSnapshot) -> Any:
            with guard:
                in_critical["count"] += 1
                in_critical["max_concurrent"] = max(
                    in_critical["max_concurrent"], in_critical["count"]
                )
                should_pause = not first_hit["done"]
                if should_pause:
                    first_hit["done"] = True
            try:
                if should_pause:
                    poll_entered_eval.set()
                    release_poll_eval.wait(timeout=5.0)
                return real_eval(snapshot)
            finally:
                with guard:
                    in_critical["count"] -= 1

        reconciler._evaluator = gated_eval  # type: ignore[method-assign]
        outcomes: dict[str, Any] = {}

        def run_poll() -> None:
            outcomes["poll"] = reconciler.poll_once()

        def run_webhook() -> None:
            # Webhook arrives for peer PR #2 sharing SHA_A while poll is inside PR #1!
            outcomes["webhook"] = reconciler.reconcile_pr("acme/widget", 2, source="webhook")

        t_poll = threading.Thread(target=run_poll)
        t_poll.start()
        self.assertTrue(poll_entered_eval.wait(timeout=5.0))

        # Audit finishes on SHA_A while poll holds the per-(repo, head_sha) coordination lock;
        # webhook thread starts and MUST serialize behind poll's evaluation + publish.
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        t_webhook = threading.Thread(target=run_webhook)
        t_webhook.start()
        threading.Event().wait(0.05)

        release_poll_eval.set()
        t_poll.join(timeout=5.0)
        t_webhook.join(timeout=5.0)

        # Mutual exclusion held across BOTH evaluation and publication on SHA_A!
        self.assertEqual(in_critical["max_concurrent"], 1)
        # Final status on GitHub MUST be fresh 'success' (never overwritten by stale 'pending').
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")
        self.assertEqual(outcomes["webhook"].verdict.state, "success")

    def test_shared_head_withholds_success_when_any_live_peer_fails_to_evaluate(self) -> None:
        # 1. Polling path: an existing 'success' status already stands on SHA_A; PR #2 shares
        #    SHA_A and hits HTTP 500 -> reconciler MUST invalidate the stale 'success' by
        #    publishing fail-closed 'error' (and NEVER publish 'success')!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/widget", 2, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        # Pre-seed an existing stale 'success' status on SHA_A to prove invalidation!
        server.statuses[("acme/widget", SHA_A)] = [
            {
                "context": GATE_STATUS_CONTEXT,
                "state": "success",
                "description": "Prior single-PR success",
            }
        ]
        server.pr_error_status[("acme/widget", 2)] = 500

        reconciler = self._make_reconciler(server, profile_name="active")
        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertEqual(len(server.posted_statuses), 1)
        self.assertEqual(server.posted_statuses[0][2]["state"], "error")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "error")
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[1].status, "error")
        self.assertIn("shared_head_peer_incomplete", by_pr[1].verdict.reasons)
        self.assertEqual(by_pr[2].status, "error")

        # 2. Webhook path on a BRAND-NEW empty-checkpoint reconciler: live peer discovery
        #    MUST find PR #2 without relying on cached checkpoint entries and keep 'error'!
        fresh_reconciler = self._make_reconciler(server, profile_name="active")
        self.assertEqual(fresh_reconciler.checkpoint.open_prs_by_repo, {})
        webhook_err = fresh_reconciler.reconcile_pr("acme/widget", 1, source="webhook")
        self.assertEqual(webhook_err.status, "error")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "error")
        # Idempotent publish skipped duplicate 'error' post; ZERO 'success' ever posted!
        self.assertTrue(all(p[2]["state"] != "success" for p in server.posted_statuses))

        # 3. Once PR #2 recovers as BLOCKED, a fresh empty-checkpoint webhook for passing PR #1
        #    MUST discover PR #2 live and publish 'failure' (never 'success')!
        server.pr_error_status.pop(("acme/widget", 2))
        server.set_pr(
            "acme/widget",
            2,
            head_sha=SHA_A,
            labels=("builder:codex", "claude-audit-blocked"),
        )
        cold_reconciler = self._make_reconciler(server, profile_name="active")
        self.assertEqual(cold_reconciler.checkpoint.open_prs_by_repo, {})
        webhook_blocked = cold_reconciler.reconcile_pr("acme/widget", 1, source="webhook")
        self.assertEqual(webhook_blocked.status, "published")
        self.assertEqual(webhook_blocked.verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "failure")

    def test_head_coordination_lock_reclaims_finished_entries(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        server.add_attested_audit("acme/widget", SHA_B, lane="claude")
        reconciler = self._make_reconciler(server, profile_name="active")

        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertEqual(reconciler._head_locks, {})

        # Concurrent contention + exception inside lock MUST still reclaim entry to 0.
        entered = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with reconciler._head_coordination_lock("acme/widget", SHA_A):
                entered.set()
                release.wait(timeout=5.0)

        def waiter_that_raises() -> None:
            with reconciler._head_coordination_lock("acme/widget", SHA_A):
                raise RuntimeError("boom inside lock")

        t1 = threading.Thread(target=holder)
        t1.start()
        self.assertTrue(entered.wait(timeout=5.0))
        caught: list[Exception] = []

        def run_waiter() -> None:
            try:
                waiter_that_raises()
            except RuntimeError as exc:
                caught.append(exc)

        t2 = threading.Thread(target=run_waiter)
        t2.start()
        threading.Event().wait(0.03)
        self.assertEqual(len(reconciler._head_locks), 1)
        release.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(len(caught), 1)
        self.assertEqual(reconciler._head_locks, {})

    def test_publication_receipt_fetch_prioritizes_five_most_recent_workflow_runs(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            61,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        # 5 older BLOCKED publication comments on 5 distinct workflow run_ids,
        # followed by a 6th (newest) PASS publication comment on a 6th distinct run_id!
        for idx in range(1, 6):
            server.add_audit_publication_comment(
                "acme/widget",
                61,
                lane="claude",
                head_sha=SHA_A,
                verdict="BLOCKED",
                created_at=1_770_000_000 + idx * 10,
                comment_id=600 + idx,
                run_id=9600 + idx,
                workflow_head_sha=f"{idx:040x}",
                attested=True,
            )
        newest_wf_sha = f"{6:040x}"
        server.add_audit_publication_comment(
            "acme/widget",
            61,
            lane="claude",
            head_sha=SHA_A,
            verdict="PASS",
            created_at=1_770_000_100,
            comment_id=606,
            run_id=9606,
            workflow_head_sha=newest_wf_sha,
            attested=True,
        )

        reconciler = self._make_reconciler(server, profile_name="active")
        res = reconciler.reconcile_pr("acme/widget", 61, source="poll")
        self.assertEqual(res.status, "published")
        self.assertEqual(res.verdict.state, "success")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

    def test_actions_read_disabled_blocks_actions_api_and_keeps_publication_comment_pending(
        self,
    ) -> None:
        # 1. By default (actions_read_enabled=False), GET /actions/runs/{id} and /jobs MUST be
        #    blocked at _validate_request_policy() with PermissionProfileError!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            70,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_audit_publication_comment(
            "acme/widget",
            70,
            lane="claude",
            head_sha=SHA_A,
            verdict="PASS",
            comment_id=700,
            run_id=9700,
            attested=True,
        )
        reconciler_off = self._make_reconciler(
            server, profile_name="active", allow_actions_read=False
        )
        self.assertFalse(reconciler_off.client.actions_read_enabled)
        with self.assertRaises(PermissionProfileError):
            reconciler_off.client.request("GET", "/repos/acme/widget/actions/runs/9700")
        with self.assertRaises(PermissionProfileError):
            reconciler_off.client.request("GET", "/repos/acme/widget/actions/runs/9700/jobs")
        with self.assertRaises(PermissionProfileError):
            reconciler_off.client.get_workflow_run("acme/widget", 9700)
        with self.assertRaises(PermissionProfileError):
            reconciler_off.client.list_workflow_run_jobs("acme/widget", 9700)

        # 2. Even though server has a valid workflow run, with actions_read_enabled=False the
        #    reconciler MUST NOT call /actions/runs/... and MUST keep the PR fail-closed pending
        #    with diagnostic reason "unattested_publication_comment_actions_read_disabled"!
        res_off = reconciler_off.reconcile_pr("acme/widget", 70, source="poll")
        self.assertEqual(res_off.verdict.state, "pending")
        self.assertIn(
            "unattested_publication_comment_actions_read_disabled", res_off.verdict.reasons
        )
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

        # 3. Enabling actions_read_enabled=True fetches real GET /actions/runs/{id} + /jobs,
        #    attests via audit_publication.attested(), and still blocks other /actions/* paths!
        server.allow_actions_read = True
        reconciler_on = self._make_reconciler(
            server, profile_name="active", allow_actions_read=True
        )
        self.assertTrue(reconciler_on.client.actions_read_enabled)
        with self.assertRaises(PermissionProfileError):
            reconciler_on.client.request("GET", "/repos/acme/widget/actions/workflows")
        with self.assertRaises(PermissionProfileError):
            reconciler_on.client.request("GET", "/repos/acme/widget/actions/secrets")
        with self.assertRaises(PermissionProfileError):
            reconciler_on.client.request("POST", "/repos/acme/widget/actions/runs/9700/rerun")

        res_on = reconciler_on.reconcile_pr("acme/widget", 70, source="poll")
        self.assertEqual(res_on.status, "published")
        self.assertEqual(res_on.verdict.state, "success")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

    def test_github_actions_is_explicitly_forbidden_in_trusted_audit_allowlists(self) -> None:
        snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=71,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/reviewer-app",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 42,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ),
            actions_read_enabled=False,
        )

        # Attempting to allowlist github-actions / github-actions[bot] MUST raise ValueError!
        for bad_slug in ("github-actions", "GitHub-Actions", "github-actions[bot]"):
            with self.assertRaises(ValueError):
                extract_exact_head_audit_verdicts(snap, trusted_audit_app_slugs=(bad_slug,))
            with self.assertRaises(ValueError):
                default_metadata_gate_evaluator(snap, trusted_audit_app_slugs=(bad_slug,))
        for bad_creator in ("github-actions[bot]", "GitHub-Actions[bot]", "github-actions"):
            with self.assertRaises(ValueError):
                extract_exact_head_audit_verdicts(snap, trusted_audit_creators=(bad_creator,))
            with self.assertRaises(ValueError):
                default_metadata_gate_evaluator(snap, trusted_audit_creators=(bad_creator,))

        # Dedicated non-github-actions reviewer App passes cleanly with actions_read_enabled=False
        # (strict minimal 4-permission profile, zero actions permission required)!
        verdict = default_metadata_gate_evaluator(
            snap,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        self.assertEqual(verdict.state, "success")

    def test_exact_head_owner_review_approval_semantics_and_protected_path_unblock(self) -> None:
        # 1. Direct unit checks for has_exact_head_owner_approval():
        self.assertFalse(
            has_exact_head_owner_approval(
                [{"id": 1, "user": {"login": "alice"}, "state": "APPROVED", "commit_id": SHA_A}],
                head_sha=SHA_A,
                owner_logins=(),
            )
        )
        # Non-owner approval ignored.
        self.assertFalse(
            has_exact_head_owner_approval(
                [{"id": 1, "user": {"login": "bob"}, "state": "APPROVED", "commit_id": SHA_A}],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )
        # Stale-SHA approval ignored.
        self.assertFalse(
            has_exact_head_owner_approval(
                [{"id": 1, "user": {"login": "alice"}, "state": "APPROVED", "commit_id": SHA_B}],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )
        # Exact-HEAD approval succeeds (case-insensitive login), and later COMMENTED keeps it.
        self.assertTrue(
            has_exact_head_owner_approval(
                [
                    {
                        "id": 1,
                        "user": {"login": "Alice"},
                        "state": "APPROVED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:00:00Z",
                    },
                    {
                        "id": 2,
                        "user": {"login": "Alice"},
                        "state": "COMMENTED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:05:00Z",
                    },
                ],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )
        # Subsequent CHANGES_REQUESTED revokes prior approval!
        self.assertFalse(
            has_exact_head_owner_approval(
                [
                    {
                        "id": 1,
                        "user": {"login": "alice"},
                        "state": "APPROVED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:00:00Z",
                    },
                    {
                        "id": 2,
                        "user": {"login": "alice"},
                        "state": "CHANGES_REQUESTED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:10:00Z",
                    },
                ],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )
        # Subsequent DISMISSED revokes prior approval!
        self.assertFalse(
            has_exact_head_owner_approval(
                [
                    {
                        "id": 1,
                        "user": {"login": "alice"},
                        "state": "APPROVED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:00:00Z",
                    },
                    {
                        "id": 2,
                        "user": {"login": "alice"},
                        "state": "DISMISSED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:10:00Z",
                    },
                ],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )

        # 2. End-to-end through Reconciler with dedicated reviewer App (strict minimal 4-permission
        #    profile, actions_read_enabled=False) on a protected-path PR:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            72,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 720,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        server.files[("acme/widget", 72)] = [
            {
                "filename": ".github/workflows/ci.yml",
                "status": "modified",
                "additions": 4,
                "deletions": 1,
            }
        ]
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
            owner_logins=("repo-owner",),
        )

        # Without owner approval -> protected path stays pending.
        res_unapproved = reconciler.reconcile_pr("acme/widget", 72, source="poll")
        self.assertEqual(res_unapproved.verdict.state, "pending")
        self.assertEqual(
            res_unapproved.verdict.reasons, ("protected_path_owner_approval_required",)
        )

        # Non-owner approval + stale-SHA owner approval -> still pending!
        server.reviews[("acme/widget", 72)] = [
            {
                "id": 10,
                "user": {"login": "random-reviewer"},
                "state": "APPROVED",
                "commit_id": SHA_A,
                "submitted_at": "2026-12-07T01:00:00Z",
            },
            {
                "id": 11,
                "user": {"login": "repo-owner"},
                "state": "APPROVED",
                "commit_id": SHA_B,
                "submitted_at": "2026-12-07T01:05:00Z",
            },
        ]
        res_stale = reconciler.reconcile_pr("acme/widget", 72, source="poll")
        self.assertEqual(res_stale.verdict.state, "pending")
        self.assertEqual(res_stale.verdict.reasons, ("protected_path_owner_approval_required",))

        # Exact-HEAD owner APPROVED review unblocks protected-path edit -> success!
        server.reviews[("acme/widget", 72)].append(
            {
                "id": 12,
                "user": {"login": "repo-owner"},
                "state": "APPROVED",
                "commit_id": SHA_A,
                "submitted_at": "2026-12-07T01:10:00Z",
            }
        )
        res_approved = reconciler.reconcile_pr("acme/widget", 72, source="poll")
        self.assertEqual(res_approved.status, "published")
        self.assertEqual(res_approved.verdict.state, "success")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

        # Subsequent owner CHANGES_REQUESTED revokes approval -> pending again!
        server.reviews[("acme/widget", 72)].append(
            {
                "id": 13,
                "user": {"login": "repo-owner"},
                "state": "CHANGES_REQUESTED",
                "commit_id": SHA_A,
                "submitted_at": "2026-12-07T01:20:00Z",
            }
        )
        res_revoked = reconciler.reconcile_pr("acme/widget", 72, source="poll")
        self.assertEqual(res_revoked.status, "published")
        self.assertEqual(res_revoked.verdict.state, "pending")
        self.assertEqual(res_revoked.verdict.reasons, ("protected_path_owner_approval_required",))

    def test_changed_file_metadata_completeness_fails_closed_on_truncation_or_mismatch(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            74,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 740,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )

        # 1. Exact count match (including 0 files when empty) passes cleanly!
        server.files[("acme/widget", 74)] = []
        server.prs[("acme/widget", 74)]["changed_files"] = 0
        res_empty = reconciler.reconcile_pr("acme/widget", 74, source="poll")
        self.assertEqual(res_empty.verdict.state, "success")

        server.files[("acme/widget", 74)] = [
            {"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0},
            {"filename": "src/b.py", "status": "modified", "additions": 2, "deletions": 1},
        ]
        server.prs[("acme/widget", 74)]["changed_files"] = 2
        res_exact = reconciler.reconcile_pr("acme/widget", 74, source="poll")
        self.assertEqual(res_exact.verdict.state, "success")

        # 2. Declared count exceeds returned files (including >3,000 GitHub cap), missing count,
        #    or non-int/bool changed_files MUST fail closed to pending!
        for bad_declared in (3, 3050, None, True, -1, "2"):
            server.prs[("acme/widget", 74)]["changed_files"] = bad_declared
            res_incomplete = reconciler.reconcile_pr("acme/widget", 74, source="poll")
            self.assertEqual(res_incomplete.verdict.state, "pending")
            self.assertEqual(
                res_incomplete.verdict.reasons, ("changed_file_metadata_incomplete",)
            )
            self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

    def test_commit_level_webhooks_reconcile_all_matching_open_prs_not_just_first(self) -> None:
        # Shadow mode with 2 open PRs (#81, #82) and 1 closed PR (#80) all referencing SHA_A.
        # Even if check_run/check_suite/workflow_run lists closed #80 first or multiple PRs,
        # routing by head_sha (pr_number=None) MUST reconcile ALL open PRs at SHA_A!
        server = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server.set_pr("acme/widget", 80, head_sha=SHA_A, state="closed", labels=("builder:codex",))
        server.set_pr("acme/widget", 81, head_sha=SHA_A, state="open", labels=("builder:codex",))
        server.set_pr("acme/widget", 82, head_sha=SHA_A, state="open", labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 810,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="shadow",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )

        for idx, event_type in enumerate(("check_run", "check_suite", "workflow_run"), start=1):
            payload_bytes = json.dumps(
                {
                    "action": "completed",
                    "repository": {"id": 101, "full_name": "acme/widget"},
                    event_type: {
                        "head_sha": SHA_A,
                        "pull_requests": [{"number": 80}, {"number": 81}, {"number": 82}],
                    },
                }
            ).encode("utf-8")
            headers = self._signed_headers(
                payload_bytes,
                delivery_id=f"deliv-commit-evt-{idx}",
                event_type=event_type,
            )
            parsed = parse_webhook_event(headers, payload_bytes, secret=WEBHOOK_HMAC_FIXTURE)
            self.assertIsNone(parsed.pr_number)
            self.assertEqual(parsed.head_sha, SHA_A)

            outcome = reconciler.handle_webhook(headers, payload_bytes)
            self.assertEqual(outcome.status, "dispatched")
            self.assertIsNotNone(outcome.dispatch_receipt)
            reconciled_prs = sorted(
                item.pr_number for item in outcome.dispatch_receipt.result
            )
            self.assertEqual(reconciled_prs, [81, 82])
            self.assertTrue(
                all(item.verdict.state == "success" for item in outcome.dispatch_receipt.result)
            )

        # Fallback when head_sha is absent: single PR falls back cleanly; ambiguous multi-PR ignored.
        no_sha_single = json.dumps(
            {
                "action": "completed",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "check_run": {"pull_requests": [{"number": 81}]},
            }
        ).encode("utf-8")
        ev_single = parse_webhook_event(
            self._signed_headers(no_sha_single, delivery_id="d-nosha-1", event_type="check_run"),
            no_sha_single,
            secret=WEBHOOK_HMAC_FIXTURE,
        )
        self.assertEqual(ev_single.pr_number, 81)
        self.assertIsNone(ev_single.head_sha)

        no_sha_multi = json.dumps(
            {
                "action": "completed",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "check_run": {"pull_requests": [{"number": 81}, {"number": 82}]},
            }
        ).encode("utf-8")
        ev_multi = parse_webhook_event(
            self._signed_headers(no_sha_multi, delivery_id="d-nosha-2", event_type="check_run"),
            no_sha_multi,
            secret=WEBHOOK_HMAC_FIXTURE,
        )
        self.assertIsNone(ev_multi.pr_number)
        self.assertIsNone(ev_multi.head_sha)

    def test_shadow_profile_aggregates_shared_head_verdicts_without_mutations(self) -> None:
        # Two open PRs share SHA_A: PR #1 passes, PR #2 is blocked.
        # Shadow profile MUST produce the exact same conservative aggregated verdict ('failure')
        # as active mode while issuing ZERO commit-status POST writes!
        server = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr(
            "acme/widget",
            2,
            head_sha=SHA_A,
            labels=("builder:codex", "claude-audit-blocked"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 901,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="shadow",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertEqual(server.posted_statuses, [])
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[1].status, "shadow_observed")
        self.assertEqual(by_pr[1].verdict.state, "failure")
        self.assertIn("shared_head_aggregated", by_pr[1].verdict.reasons)
        self.assertEqual(by_pr[2].status, "shadow_observed")
        self.assertEqual(by_pr[2].verdict.state, "failure")

    def test_poll_once_reuses_sweep_open_pulls_via_304_and_refreshes_on_mid_sweep_peer(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        for num, sha in ((1, SHA_A), (2, SHA_B), (3, SHA_C), (4, SHA_A)):
            server.set_pr("acme/widget", num, head_sha=sha, labels=("builder:codex",), etag='W/"s1"')
            server.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": 910 + num,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        list_outcomes: list[bool] = []  # True == 304 Not Modified, False == 200 OK
        orig_list = reconciler.client.list_open_pulls

        def tracking_list(repo: str, **kw: Any) -> Any:
            pulls, not_modified, etag = orig_list(repo, **kw)
            list_outcomes.append(not_modified)
            return pulls, not_modified, etag

        reconciler.client.list_open_pulls = tracking_list  # type: ignore[method-assign]

        # 1. Sweep 1 (4 open PRs): ONLY 1 full-repo list_open_pulls call (ZERO per-PR re-scans!);
        #    peer discovery uses O(1) GET /commits/{sha}/pulls per PR!
        commit_pull_calls: list[str] = []
        orig_commit_pulls = reconciler.client.list_pulls_for_commit

        def tracking_commit_pulls(repo: str, head_sha: str, **kw: Any) -> list[dict[str, Any]]:
            commit_pull_calls.append(head_sha)
            return orig_commit_pulls(repo, head_sha, **kw)

        reconciler.client.list_pulls_for_commit = tracking_commit_pulls  # type: ignore[method-assign]
        sweep1 = reconciler.poll_once()
        self.assertFalse(sweep1.halted)
        self.assertEqual(len(sweep1.repositories[0].pr_results), 4)
        self.assertEqual(list_outcomes, [False])
        self.assertEqual(len(commit_pull_calls), 4)

        # 2. Mid-sweep creation of a NEW blocked peer PR #5 sharing SHA_A (bumping repo ETag):
        #    When PR #1 evaluates during Sweep 2, conditional If-None-Match receives HTTP 200 OK,
        #    refreshes peer inventory inside the coordination lock, discovers PR #5, and publishes
        #    'failure' instead of stale 'success'!
        list_outcomes.clear()
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",), etag='W/"v1"')
        server2.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 921,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_get_pr2 = rec2.client.get_pull_request
        injected = {"done": False}

        def inject_mid_sweep_peer(repo: str, pr_number: int, **kw: Any) -> Any:
            if pr_number == 1 and not injected["done"]:
                injected["done"] = True
                # New blocked peer PR #5 opens on SHA_A right after poll_once() listed PR #1!
                server2.set_pr(
                    "acme/widget",
                    5,
                    head_sha=SHA_A,
                    labels=("builder:codex", "claude-audit-blocked"),
                    etag='W/"v2"',
                )
            return orig_get_pr2(repo, pr_number, **kw)

        rec2.client.get_pull_request = inject_mid_sweep_peer  # type: ignore[method-assign]
        sweep_mid = rec2.poll_once()
        self.assertFalse(sweep_mid.halted)
        self.assertEqual(sweep_mid.repositories[0].pr_results[0].verdict.state, "failure")
        self.assertEqual(server2.statuses[("acme/widget", SHA_A)][0]["state"], "failure")

    def test_renamed_files_preserve_previous_filename_for_protected_and_test_guards(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            75,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 750,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
            owner_logins=("repo-owner",),
        )

        # 1. Renaming a protected workflow file out of .github/workflows/ MUST require owner approval!
        server.files[("acme/widget", 75)] = [
            {
                "filename": "notes/ci.yml",
                "previous_filename": ".github/workflows/ci.yml",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            }
        ]
        res_prot_rename = reconciler.reconcile_pr("acme/widget", 75, source="poll")
        self.assertEqual(res_prot_rename.verdict.state, "pending")
        self.assertEqual(
            res_prot_rename.verdict.reasons, ("protected_path_owner_approval_required",)
        )
        self.assertIn(".github/workflows/ci.yml", res_prot_rename.verdict.description)

        # 2. Renaming a test file out of tests/ MUST trigger test_integrity_guard_triggered!
        server.files[("acme/widget", 75)] = [
            {
                "filename": "notes/disabled_auth.txt",
                "previous_filename": "tests/test_auth.py",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            }
        ]
        res_test_rename = reconciler.reconcile_pr("acme/widget", 75, source="poll")
        self.assertEqual(res_test_rename.verdict.state, "failure")
        self.assertEqual(res_test_rename.verdict.reasons, ("test_integrity_guard_triggered",))
        self.assertIn("tests/test_auth.py", res_test_rename.verdict.description)

        # 3. Pure rename staying inside tests/ (with no net deletions) passes cleanly!
        server.files[("acme/widget", 75)] = [
            {
                "filename": "tests/test_auth_v2.py",
                "previous_filename": "tests/test_auth.py",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            }
        ]
        res_test_move_ok = reconciler.reconcile_pr("acme/widget", 75, source="poll")
        self.assertEqual(res_test_move_ok.verdict.state, "success")

        # 4. Exact-HEAD owner APPROVED review unblocks protected-path rename cleanly!
        server.files[("acme/widget", 75)] = [
            {
                "filename": "notes/ci.yml",
                "previous_filename": ".github/workflows/ci.yml",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            }
        ]
        server.reviews[("acme/widget", 75)] = [
            {
                "id": 751,
                "user": {"login": "repo-owner"},
                "state": "APPROVED",
                "commit_id": SHA_A,
                "submitted_at": "2026-12-07T01:00:00Z",
            }
        ]
        res_owner_ok = reconciler.reconcile_pr("acme/widget", 75, source="poll")
        self.assertEqual(res_owner_ok.verdict.state, "success")

    def test_authoritative_etag_cache_stays_paired_across_mid_sweep_200_then_304_and_commit_webhook(
        self,
    ) -> None:
        # 1. Mid-sweep PR list change (200 refreshes inventory + ETag) followed by 304 on the next
        #    PR in the SAME sweep MUST reuse the NEW inventory (discovering blocked peer PR #3 on
        #    SHA_B), NEVER an older sweep snapshot!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",), etag='W/"v1"')
        server.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",), etag='W/"v1"')
        for sha, cid in ((SHA_A, 931), (SHA_B, 932)):
            server.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": cid,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_get_pr = reconciler.client.get_pull_request
        orig_list = reconciler.client.list_open_pulls
        list_statuses: list[tuple[bool, str | None]] = []
        injected = {"done": False}

        def tracking_list(repo: str, **kw: Any) -> Any:
            pulls, not_modified, etag = orig_list(repo, **kw)
            list_statuses.append((not_modified, etag))
            return pulls, not_modified, etag

        def inject_pr3_during_pr1(repo: str, pr_number: int, **kw: Any) -> Any:
            if pr_number == 1 and not injected["done"]:
                injected["done"] = True
                # Blocked PR #3 opens on SHA_B (PR #2's head!) while PR #1 is mid-evaluation!
                server.set_pr(
                    "acme/widget",
                    3,
                    head_sha=SHA_B,
                    labels=("builder:codex", "claude-audit-blocked"),
                    etag='W/"v2"',
                )
            return orig_get_pr(repo, pr_number, **kw)

        reconciler.client.list_open_pulls = tracking_list  # type: ignore[method-assign]
        reconciler.client.get_pull_request = inject_pr3_during_pr1  # type: ignore[method-assign]

        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[1].verdict.state, "success")
        # PR #2's O(1) /commits/{sha}/pulls peer check discovered newly opened blocked PR #3 live!
        self.assertEqual(by_pr[2].verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", SHA_B)][0]["state"], "failure")
        # Only 1 full-repo list_open_pulls call for the entire sweep (zero per-PR full-repo scans!).
        self.assertEqual(list_statuses, [(False, 'W/"v1"')])

        # 2. Commit-level webhook refreshes open-PR inventory (seeing newly opened PR #4 on SHA_C)
        #    -> synchronizes checkpoint.open_prs_by_repo -> subsequent poll_once receiving 304
        #    evaluates newly opened PR #4!
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",), etag='W/"w1"')
        server2.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 941,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        sweep_init = rec2.poll_once()
        self.assertEqual([r.pr_number for r in sweep_init.repositories[0].pr_results], [1])

        # New PR #4 opens on SHA_C (bumping ETag to W/"w2"), then commit-level check_run arrives for SHA_A!
        server2.set_pr("acme/widget", 4, head_sha=SHA_C, labels=("builder:codex",), etag='W/"w2"')
        server2.set_checks(
            "acme/widget",
            SHA_C,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 944,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_C,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        webhook_body = json.dumps(
            {
                "action": "completed",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "check_run": {"head_sha": SHA_A, "pull_requests": [{"number": 1}]},
            }
        ).encode("utf-8")
        wh_res = rec2.handle_webhook(
            self._signed_headers(webhook_body, delivery_id="deliv-sync-1", event_type="check_run"),
            webhook_body,
        )
        self.assertEqual(wh_res.status, "dispatched")
        # Commit-level webhook MUST have synchronized checkpoint.open_prs_by_repo to [1, 4]!
        self.assertEqual(rec2.checkpoint.open_prs_by_repo["acme/widget"], [1, 4])

        # Subsequent poll_once gets HTTP 304 on W/"w2" AND STILL reconciles newly opened PR #4!
        sweep_after = rec2.poll_once()
        self.assertTrue(sweep_after.repositories[0].not_modified)
        reconciled_after = {r.pr_number: r for r in sweep_after.repositories[0].pr_results}
        self.assertEqual(sorted(reconciled_after), [1, 4])
        self.assertEqual(reconciled_after[4].status, "published")
        self.assertEqual(reconciled_after[4].verdict.state, "success")
        self.assertEqual(server2.statuses[("acme/widget", SHA_C)][0]["state"], "success")

    def test_multipage_poll_uses_single_open_pulls_sweep_and_o1_commit_pulls_for_mid_sweep_peers(
        self,
    ) -> None:
        # Multi-page repo (55 open PRs > default per_page=50, where list_open_pulls disables ETag):
        # MUST perform ONLY 1 list_open_pulls() sweep (never O(N^2) re-listings) + O(1)
        # GET /commits/{sha}/pulls per PR, while still discovering a newly created mid-sweep
        # blocked peer PR #56 sharing PR #10's head_sha!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        for num in range(1, 56):
            sha = f"{num:040x}"
            server.set_pr("acme/widget", num, head_sha=sha, labels=("builder:codex",))
            server.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": 2000 + num,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )

        # Verify request policy: GET /commits/{sha}/pulls allowed; GET /commits/{sha} forbidden!
        with self.assertRaises(PermissionProfileError):
            reconciler.client.request("GET", f"/repos/acme/widget/commits/{SHA_A}")
        # Verify list_pulls_for_commit fails closed when pagination exceeds max_pages.
        server_trunc = FakeGitHubServer(profile_name="shadow")
        for num in range(1, 4):
            server_trunc.set_pr("acme/widget", num, head_sha=SHA_A)
        rec_trunc = self._make_reconciler(server_trunc, profile_name="shadow")
        self.assertEqual(
            len(rec_trunc.client.list_pulls_for_commit("acme/widget", SHA_A, per_page=2, max_pages=2)),
            3,
        )
        with self.assertRaises(GitHubAPIError):
            rec_trunc.client.list_pulls_for_commit("acme/widget", SHA_A, per_page=1, max_pages=2)

        list_open_calls = {"n": 0}
        commit_pulls_calls = {"n": 0}
        injected = {"done": False}
        orig_list_open = reconciler.client.list_open_pulls
        orig_commit_pulls = reconciler.client.list_pulls_for_commit
        orig_get_pr = reconciler.client.get_pull_request
        pr10_sha = f"{10:040x}"

        def count_list_open(repo: str, **kw: Any) -> Any:
            list_open_calls["n"] += 1
            return orig_list_open(repo, **kw)

        def count_commit_pulls(repo: str, head_sha: str, **kw: Any) -> list[dict[str, Any]]:
            commit_pulls_calls["n"] += 1
            return orig_commit_pulls(repo, head_sha, **kw)

        def inject_peer56_during_pr5(repo: str, pr_number: int, **kw: Any) -> Any:
            if pr_number == 5 and not injected["done"]:
                injected["done"] = True
                # Blocked peer PR #56 opens mid-sweep sharing PR #10's head_sha!
                server.set_pr(
                    "acme/widget",
                    56,
                    head_sha=pr10_sha,
                    labels=("builder:codex", "claude-audit-blocked"),
                )
            return orig_get_pr(repo, pr_number, **kw)

        reconciler.client.list_open_pulls = count_list_open  # type: ignore[method-assign]
        reconciler.client.list_pulls_for_commit = count_commit_pulls  # type: ignore[method-assign]
        reconciler.client.get_pull_request = inject_peer56_during_pr5  # type: ignore[method-assign]

        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertEqual(len(sweep.repositories[0].pr_results), 55)
        self.assertEqual(list_open_calls["n"], 1)
        self.assertEqual(commit_pulls_calls["n"], 55)
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[1].verdict.state, "success")
        self.assertEqual(by_pr[10].verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", pr10_sha)][0]["state"], "failure")

    def test_default_branch_commit_falls_back_to_authoritative_open_pulls_for_release_branch_peers(
        self,
    ) -> None:
        # Scenario 1: Commit SHA_A is already merged to main via PR #10, so GitHub's
        # GET /commits/{SHA_A}/pulls returns ONLY the merged PR #10 while open PRs #20
        # (targeting release/1.7, passable) and #21 (targeting release/1.6, blocked) share SHA_A.
        # Reconciler MUST detect the merged/missing primary PR, fall back to authoritative
        # open-PR inventory, discover peer PR #21, and publish 'failure' (never stale 'success')!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            20,
            head_sha=SHA_A,
            labels=("builder:codex",),
            base_ref="release/1.7",
        )
        server.set_pr(
            "acme/widget",
            21,
            head_sha=SHA_A,
            labels=("builder:codex", "claude-audit-blocked"),
            base_ref="release/1.6",
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 3020,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        merged_pr_only = [
            {
                "number": 10,
                "state": "closed",
                "merged_at": "2026-12-07T00:00:00Z",
                "head": {"sha": SHA_A, "ref": "feat/original"},
                "base": {"ref": "main"},
            }
        ]
        fallback_calls = {"n": 0}
        orig_list_open = reconciler.client.list_open_pulls

        def count_fallback(repo: str, **kw: Any) -> Any:
            fallback_calls["n"] += 1
            return orig_list_open(repo, **kw)

        reconciler.client.list_open_pulls = count_fallback  # type: ignore[method-assign]
        reconciler.client.list_pulls_for_commit = lambda repo, sha, **kw: list(merged_pr_only)  # type: ignore[method-assign]

        res_20 = reconciler.reconcile_pr("acme/widget", 20, source="poll")
        self.assertEqual(fallback_calls["n"], 1)
        self.assertEqual(res_20.status, "published")
        self.assertEqual(res_20.verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "failure")

        # Scenario 2: Commit SHA_B was pushed directly to main (GET /commits/{SHA_B}/pulls
        # returns [] omitting open release-branch PRs #30 and draft peer #31).
        # Reconciler detects primary PR #30 is missing, falls back to authoritative open-PR
        # inventory, discovers draft peer #31, and publishes 'pending'!
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr(
            "acme/widget",
            30,
            head_sha=SHA_B,
            labels=("builder:codex",),
            base_ref="release/1.7",
        )
        server2.set_pr(
            "acme/widget",
            31,
            head_sha=SHA_B,
            labels=("builder:codex",),
            draft=True,
            base_ref="release/1.6",
        )
        server2.set_checks(
            "acme/widget",
            SHA_B,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 3030,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_B,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        rec2.client.list_pulls_for_commit = lambda repo, sha, **kw: []  # type: ignore[method-assign]
        res_30 = rec2.reconcile_pr("acme/widget", 30, source="poll")
        self.assertEqual(res_30.status, "published")
        self.assertEqual(res_30.verdict.state, "pending")
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["state"], "pending")

    def test_primary_evaluation_api_error_invalidates_stale_gate_success_to_pending(self) -> None:
        # 1. Active profile: PR #95 already has a passing 'code-mower/gate: success' standing on
        #    SHA_A. When a subsequent primary evaluation hits a non-auth HTTP 500 while fetching
        #    PR metadata (e.g., /pulls/95/files), reconciler MUST publish fail-closed 'pending'
        #    to immediately invalidate the stale 'success' before returning status='error'!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 95, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 950,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        ok_res = reconciler.reconcile_pr("acme/widget", 95, source="poll")
        self.assertEqual(ok_res.status, "published")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

        # Now inject a non-auth HTTP 500 during _build_snapshot() (list_pull_files_metadata).
        def failing_files(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            del repo, pr_number, kw
            raise GitHubAPIError("GET", "/repos/acme/widget/pulls/95/files", 500, "Server Error")

        reconciler.client.list_pull_files_metadata = failing_files  # type: ignore[method-assign]
        err_res = reconciler.reconcile_pr("acme/widget", 95, source="poll")
        self.assertEqual(err_res.status, "error")
        self.assertEqual(err_res.error, "HTTP 500")
        self.assertIsNotNone(err_res.verdict)
        self.assertEqual(err_res.verdict.state, "pending")
        self.assertEqual(err_res.verdict.reasons, ("primary_evaluation_incomplete",))
        self.assertIsNotNone(err_res.publish_result)
        self.assertEqual(err_res.publish_result.action, "published")
        # Stale 'success' on GitHub was immediately invalidated to 'pending'!
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

        # 2. Shadow profile: same primary API error returns status='error' with zero mutations!
        shadow_server = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        shadow_server.set_pr("acme/widget", 96, head_sha=SHA_A, labels=("builder:codex",))
        shadow_rec = self._make_reconciler(shadow_server, profile_name="shadow")
        shadow_rec.client.list_pull_files_metadata = failing_files  # type: ignore[method-assign]
        shadow_err = shadow_rec.reconcile_pr("acme/widget", 96, source="poll")
        self.assertEqual(shadow_err.status, "error")
        self.assertEqual(shadow_err.verdict.state, "pending")
        self.assertEqual(shadow_server.posted_statuses, [])

    def test_truncated_commit_status_history_fails_closed_and_still_publishes_pending(
        self,
    ) -> None:
        # Case A: Commit has >1,000 commit statuses (exceeding max_pages=10) with a stale
        # 'code-mower/gate: success' standing near the top of page 1.
        # list_commit_statuses() MUST still fail closed on truncation, AND active-mode error
        # recovery MUST still publish fail-closed 'pending' via bounded status lookup!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 97, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 970,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        ok_res = reconciler.reconcile_pr("acme/widget", 97, source="poll")
        self.assertEqual(ok_res.status, "published")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

        # Append 1,050 older unrelated statuses behind the standing 'code-mower/gate: success'.
        server.statuses[("acme/widget", SHA_A)].extend(
            {"context": f"ci/noise-{idx}", "state": "success", "description": "ok"}
            for idx in range(1050)
        )
        with self.assertRaises(GitHubAPIError):
            reconciler.client.list_commit_statuses("acme/widget", SHA_A)

        err_res = reconciler.reconcile_pr("acme/widget", 97, source="poll")
        self.assertEqual(err_res.status, "error")
        self.assertEqual(err_res.verdict.state, "pending")
        self.assertEqual(err_res.verdict.reasons, ("primary_evaluation_incomplete",))
        self.assertIsNotNone(err_res.publish_result)
        self.assertEqual(err_res.publish_result.action, "published")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["context"], GATE_STATUS_CONTEXT)
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

        # Repeat poll on the same truncated commit MUST stay idempotent (no duplicate POST!).
        posted_count = len(server.posted_statuses)
        repeat_res = reconciler.reconcile_pr("acme/widget", 97, source="poll")
        self.assertEqual(repeat_res.status, "error")
        self.assertIsNotNone(repeat_res.publish_result)
        self.assertEqual(repeat_res.publish_result.action, "skipped_unchanged")
        self.assertEqual(len(server.posted_statuses), posted_count)

        # Case B: Stale 'code-mower/gate: success' is buried past page 10 behind 1,050 newer
        # unrelated statuses -> bounded lookup returns None (does NOT raise truncation error)
        # and active-mode error recovery STILL publishes fail-closed 'pending'!
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr("acme/widget", 98, head_sha=SHA_B, labels=("builder:codex",))
        server2.statuses[("acme/widget", SHA_B)] = [
            {"context": f"ci/newer-{idx}", "state": "success", "description": "ok"}
            for idx in range(1050)
        ] + [
            {
                "context": GATE_STATUS_CONTEXT,
                "state": "success",
                "description": "stale green",
                "creator": {"login": "code-mower-app[bot]"},
            }
        ]
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        buried_res = rec2.reconcile_pr("acme/widget", 98, source="poll")
        self.assertEqual(buried_res.status, "error")
        self.assertEqual(buried_res.verdict.state, "pending")
        self.assertIsNotNone(buried_res.publish_result)
        self.assertEqual(buried_res.publish_result.action, "published")
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["context"], GATE_STATUS_CONTEXT)
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["state"], "pending")

        # Next poll finds the newly published 'pending' at index 0 on page 1 -> skipped_unchanged!
        buried_repeat = rec2.reconcile_pr("acme/widget", 98, source="poll")
        self.assertEqual(buried_repeat.status, "error")
        self.assertIsNotNone(buried_repeat.publish_result)
        self.assertEqual(buried_repeat.publish_result.action, "skipped_unchanged")

    def test_pr_metadata_drift_revalidates_and_fails_closed_for_primary_and_peer_prs(
        self,
    ) -> None:
        # 1. Primary PR single metadata drift (label added mid-collection without changing head_sha):
        #    MUST detect drift on confirmation, re-evaluate fresh metadata, and publish failure!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 101, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 1010,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_files = rec.client.list_pull_files_metadata
        drifted_once = {"done": False}

        def mutate_label_mid_collection(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files(repo, pr_number, **kw)
            if pr_number == 101 and not drifted_once["done"]:
                drifted_once["done"] = True
                server.set_pr(
                    "acme/widget",
                    101,
                    head_sha=SHA_A,
                    labels=("builder:codex", "claude-audit-blocked"),
                )
            return files

        rec.client.list_pull_files_metadata = mutate_label_mid_collection  # type: ignore[method-assign]
        res_101 = rec.reconcile_pr("acme/widget", 101, source="poll")
        self.assertEqual(res_101.status, "published")
        self.assertEqual(res_101.verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "failure")

        # 2. Primary PR perpetual metadata drift (base_ref/draft keeps changing on same head_sha):
        #    MUST exhaust retries and publish fail-closed 'pending' to invalidate stale 'success'!
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr("acme/widget", 102, head_sha=SHA_B, labels=("builder:codex",))
        server2.set_checks(
            "acme/widget",
            SHA_B,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 1020,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_B,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        ok_102 = rec2.reconcile_pr("acme/widget", 102, source="poll")
        self.assertEqual(ok_102.status, "published")
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["state"], "success")

        orig_files2 = rec2.client.list_pull_files_metadata
        drift_seq = {"n": 0}

        def perpetually_drift_metadata(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files2(repo, pr_number, **kw)
            drift_seq["n"] += 1
            server2.set_pr(
                "acme/widget",
                102,
                head_sha=SHA_B,
                labels=("builder:codex",),
                draft=(drift_seq["n"] % 2 == 1),
                base_ref=f"release-{drift_seq['n']}",
            )
            return files

        rec2.client.list_pull_files_metadata = perpetually_drift_metadata  # type: ignore[method-assign]
        drift_res = rec2.reconcile_pr("acme/widget", 102, source="poll")
        self.assertEqual(drift_res.status, "head_moving")
        self.assertEqual(drift_res.error, "pr_metadata_drifted")
        self.assertIsNotNone(drift_res.verdict)
        self.assertEqual(drift_res.verdict.state, "pending")
        self.assertEqual(drift_res.verdict.reasons, ("pr_metadata_drifted",))
        self.assertIsNotNone(drift_res.publish_result)
        self.assertEqual(drift_res.publish_result.action, "published")
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["state"], "pending")

        # 3. Shared-HEAD peer PR single metadata drift (peer flips draft=True mid-collection):
        #    MUST detect drift on peer confirmation, re-evaluate peer, and aggregate 'pending'!
        server3 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server3.set_pr("acme/widget", 201, head_sha=SHA_C, labels=("builder:codex",))
        server3.set_pr("acme/widget", 202, head_sha=SHA_C, labels=("builder:codex",))
        server3.set_checks(
            "acme/widget",
            SHA_C,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 2010,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_C,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec3 = self._make_reconciler(
            server3,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_files3 = rec3.client.list_pull_files_metadata
        peer_drifted_once = {"done": False}

        def mutate_peer_once(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files3(repo, pr_number, **kw)
            if pr_number == 202 and not peer_drifted_once["done"]:
                peer_drifted_once["done"] = True
                server3.set_pr(
                    "acme/widget",
                    202,
                    head_sha=SHA_C,
                    labels=("builder:codex",),
                    draft=True,
                )
            return files

        rec3.client.list_pull_files_metadata = mutate_peer_once  # type: ignore[method-assign]
        res_201 = rec3.reconcile_pr("acme/widget", 201, source="poll")
        self.assertEqual(res_201.status, "published")
        self.assertEqual(res_201.verdict.state, "pending")
        self.assertEqual(server3.statuses[("acme/widget", SHA_C)][0]["state"], "pending")

        # 4. Shared-HEAD peer PR perpetual metadata drift -> incomplete peer -> fail-closed 'error'!
        peer_drift_seq = {"n": 0}

        def mutate_peer_forever(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files3(repo, pr_number, **kw)
            if pr_number == 202:
                peer_drift_seq["n"] += 1
                server3.set_pr(
                    "acme/widget",
                    202,
                    head_sha=SHA_C,
                    labels=("builder:codex", f"drift-{peer_drift_seq['n']}"),
                )
            return files

        rec3.client.list_pull_files_metadata = mutate_peer_forever  # type: ignore[method-assign]
        res_201_err = rec3.reconcile_pr("acme/widget", 201, source="poll")
        self.assertEqual(res_201_err.status, "error")
        self.assertIn("metadata_drifted", res_201_err.error or "")
        self.assertEqual(res_201_err.verdict.state, "error")
        self.assertEqual(server3.statuses[("acme/widget", SHA_C)][0]["state"], "error")

        # 5. Base branch advances (base.sha changes mid-collection with identical head.sha,
        #    base.ref, labels, draft, and changed_files count) -> MUST trigger drift retry and
        #    evaluate the updated diff (catching a protected workflow file exposed by the new base)!
        server4 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server4.set_pr(
            "acme/widget",
            301,
            head_sha=SHA_A,
            labels=("builder:codex",),
            base_ref="main",
            base_sha="1" * 40,
        )
        server4.files[("acme/widget", 301)] = [
            {"filename": "src/app.py", "status": "modified", "additions": 2, "deletions": 1}
        ]
        server4.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 3301,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec4 = self._make_reconciler(
            server4,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_files4 = rec4.client.list_pull_files_metadata
        base_moved = {"done": False}

        def advance_base_sha_once(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files4(repo, pr_number, **kw)
            if pr_number == 301 and not base_moved["done"]:
                base_moved["done"] = True
                server4.set_pr(
                    "acme/widget",
                    301,
                    head_sha=SHA_A,
                    labels=("builder:codex",),
                    base_ref="main",
                    base_sha="2" * 40,
                )
                server4.files[("acme/widget", 301)] = [
                    {
                        "filename": ".github/workflows/ci.yml",
                        "status": "modified",
                        "additions": 1,
                        "deletions": 0,
                    }
                ]
            return files

        rec4.client.list_pull_files_metadata = advance_base_sha_once  # type: ignore[method-assign]
        res_301 = rec4.reconcile_pr("acme/widget", 301, source="poll")
        self.assertEqual(res_301.status, "published")
        self.assertEqual(res_301.verdict.state, "pending")
        self.assertIn("protected_path_owner_approval_required", res_301.verdict.reasons)
        self.assertEqual(server4.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

    def test_evaluator_requires_recognized_builder_provenance_label(self) -> None:
        base_checks = (
            {"name": "ci/unit", "status": "completed", "conclusion": "success"},
            {
                "id": 4001,
                "name": "code-mower/audit/codex",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "dedicated-reviewer-app"},
            },
            {
                "id": 4002,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "dedicated-reviewer-app"},
            },
        )

        def _eval_with_labels(labels: tuple[str, ...], *, checks: tuple[dict[str, Any], ...] = base_checks) -> Any:
            snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=401,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="contributor",
                labels=labels,
                head_ref="feat/provenance",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),),
                check_runs=checks,
            )
            return default_metadata_gate_evaluator(
                snap,
                trusted_audit_app_slugs=("dedicated-reviewer-app",),
            )

        # 1. Missing, empty, or unrecognized builder: labels MUST fail closed as pending!
        for bad_labels in (
            (),
            ("needs-claude-audit",),
            ("builder:",),
            ("builder:   ",),
            ("builder:mystery-agent",),
            ("builder:human", "builder:mystery-agent"),
        ):
            verdict = _eval_with_labels(bad_labels)
            self.assertEqual(verdict.state, "pending", msg=f"labels={bad_labels!r}")
            self.assertEqual(verdict.reasons, ("builder_provenance_missing",))

        # 2. Recognized builder:human establishes non-agent provenance without excluding AI lanes.
        human_verdict = _eval_with_labels(("builder:human",))
        self.assertEqual(human_verdict.state, "success")

        # 3. Recognized builder:antigravity succeeds with independent Codex/Claude audits.
        ag_verdict = _eval_with_labels(("builder:antigravity",))
        self.assertEqual(ag_verdict.state, "success")

        # 4. Strict author exclusion still prevents self-audit for builder:codex with only codex audit.
        codex_only_checks = base_checks[:2]
        self_verdict = _eval_with_labels(("builder:codex",), checks=codex_only_checks)
        self.assertEqual(self_verdict.state, "pending")
        self.assertEqual(self_verdict.reasons, ("independent_review_required",))

    def test_canonical_provider_alias_normalization_enforces_author_exclusion(self) -> None:
        # Every same-provider builder/reviewer alias pair MUST be excluded from independent credit!
        same_provider_pairs = (
            ("builder:gemini", "gemini_cli"),
            ("builder:gemini", "gemini-cli"),
            ("builder:gemini-cli", "gemini"),
            ("builder:hermes", "hermes_cli"),
            ("builder:hermes", "hermes-cli"),
            ("builder:devin", "devin_cli"),
            ("builder:devin", "devin-cli"),
            ("builder:devin-cloud", "devin_cli"),
            ("builder:muse", "muse_cli"),
            ("builder:antigravity", "antigravity_cli"),
            ("builder:grok", "grok_build"),
            ("builder:grok-build", "grok"),
            ("builder:grok-build", "cursor_bugbot"),
            ("builder:grok-build", "cursor_cloud_agent"),
            ("builder:cursor", "grok_build"),
            ("builder:grok-bot", "grok_build"),
            ("builder:xai", "cursor_bugbot"),
            ("builder:gemini", "antigravity_cli"),
            ("builder:antigravity", "gemini_cli"),
            ("builder:claude-code", "claude_audit"),
            ("builder:claude", "claude_review"),
            ("builder:cursor", "cursor_bugbot"),
            ("builder:cursor", "cursor_cloud_agent"),
            ("builder:grok-bot", "cursor_bugbot"),
        )
        for idx, (builder_label, review_lane) in enumerate(same_provider_pairs, start=1):
            snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=500 + idx,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="contributor",
                labels=(builder_label,),
                head_ref="feat/alias-parity",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),),
                check_runs=(
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": 5000 + idx,
                        "name": f"code-mower/audit/{review_lane}",
                        "head_sha": SHA_A,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ),
            )
            verdict = default_metadata_gate_evaluator(
                snap,
                trusted_audit_app_slugs=("dedicated-reviewer-app",),
            )
            self.assertEqual(
                verdict.state,
                "pending",
                msg=f"{builder_label} must exclude {review_lane}",
            )
            self.assertEqual(verdict.reasons, ("independent_review_required",))

        # Cross-provider review passes; passing cursor_bugbot never masks blocked grok_build or satisfies needs-grok-build-audit; renamed alias (claude_audit -> claude) recovers.
        masked_snap = PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=598, head_sha=SHA_A, state="open", draft=False, author="contributor", labels=("builder:codex",), head_ref="feat/xai-mask", base_ref="main", updated_at="2026-12-07T00:00:00Z", default_branch="main", changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),), check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"}, {"id": 6001, "name": "code-mower/audit/grok_build", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "started_at": "2026-12-07T00:00:00Z", "app": {"slug": "dedicated-reviewer-app"}}, {"id": 6002, "name": "code-mower/audit/cursor_bugbot", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "started_at": "2026-12-07T00:01:00Z", "app": {"slug": "dedicated-reviewer-app"}}))
        req_gb_snap = PullRequestSnapshot(**{**vars(masked_snap), "labels": ("builder:codex", "needs-grok-build-audit"), "check_runs": (masked_snap.check_runs[0], masked_snap.check_runs[2])})
        rec_snap = PullRequestSnapshot(**{**vars(masked_snap), "check_runs": (masked_snap.check_runs[0], {**masked_snap.check_runs[1], "name": "code-mower/audit/claude_audit"}, {**masked_snap.check_runs[2], "name": "code-mower/audit/claude"})})
        cur_pair = PullRequestSnapshot(**{**vars(masked_snap), "check_runs": (masked_snap.check_runs[0], {**masked_snap.check_runs[1], "name": "code-mower/audit/cursor_bugbot"}, {**masked_snap.check_runs[2], "name": "code-mower/audit/cursor_cloud_agent"})})
        self.assertEqual((default_metadata_gate_evaluator(masked_snap, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state, default_metadata_gate_evaluator(req_gb_snap, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state, default_metadata_gate_evaluator(rec_snap, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state, default_metadata_gate_evaluator(cur_pair, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state), ("failure", "pending", "success", "failure"))
        cross_snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=599,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="contributor",
            labels=("builder:gemini",),
            head_ref="feat/alias-cross",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 5999,
                    "name": "code-mower/audit/claude_audit",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ),
        )
        cross_verdict = default_metadata_gate_evaluator(
            cross_snap,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        self.assertEqual(cross_verdict.state, "success")

    def test_poll_once_routes_through_configured_http_callback_dispatcher(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 11, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/widget", 12, head_sha=SHA_B, labels=("builder:codex",))

        dispatched_payloads: list[dict[str, Any]] = []
        fail_pr11 = {"enabled": False}

        def callback_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del headers, timeout
            self.assertEqual(method, "POST")
            self.assertEqual(url, "https://worker.example.com/reconcile")
            payload = json.loads((body or b"{}").decode("utf-8"))
            dispatched_payloads.append(payload)
            if fail_pr11["enabled"] and payload.get("pr_number") == 11:
                return _json_response(503, {"error": "queue overloaded"})
            return _json_response(202, {"queued": True})

        config = _make_config(
            profile_name="active", repos=("acme/widget",), app_slug="code-mower-app"
        )
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        dispatcher = HttpCallbackTaskDispatcher(
            "https://worker.example.com/reconcile",
            transport=callback_transport,
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            dispatcher=dispatcher,
            clock=server.clock,
        )

        # 1. Poll routes both open PRs through HttpCallbackTaskDispatcher (not local reconcile_pr)
        #    and exits 0 from `reconcile --once`!
        out_ok = io.StringIO()
        with redirect_stdout(out_ok):
            rc_ok = github_app_cli.main(["reconcile", "--once", "--json"], reconciler=reconciler)
        self.assertEqual(rc_ok, 0)
        sweep_ok = json.loads(out_ok.getvalue())
        self.assertFalse(sweep_ok["halted"])
        self.assertEqual(
            [(p["pr_number"], p["status"]) for p in sweep_ok["repositories"][0]["pr_results"]],
            [(11, "dispatched"), (12, "dispatched")],
        )
        self.assertEqual(
            [(p["repo"], p["pr_number"], p["head_sha"], p["source"]) for p in dispatched_payloads],
            [
                ("acme/widget", 11, SHA_A, "poll"),
                ("acme/widget", 12, SHA_B, "poll"),
            ],
        )
        # Zero local status mutations because work was delegated to the HTTP callback worker.
        self.assertEqual(server.posted_statuses, [])

        # 2. Callback failure on PR #11 isolates PR #11 as status="error" ("dispatch_failed"),
        #    still dispatches PR #12, and causes `reconcile --once` to exit 1!
        fail_pr11["enabled"] = True
        out_err = io.StringIO()
        with redirect_stdout(out_err):
            rc_err = github_app_cli.main(
                ["reconcile", "--once", "--force", "--json"], reconciler=reconciler
            )
        self.assertEqual(rc_err, 1)
        sweep_err = json.loads(out_err.getvalue())
        self.assertEqual(
            [(p["pr_number"], p["status"], p["error"]) for p in sweep_err["repositories"][0]["pr_results"]],
            [(11, "error", "dispatch_failed"), (12, "dispatched", None)],
        )

    def test_webhook_rejected_dispatch_receipt_forgets_delivery_and_allows_retry(self) -> None:
        from code_mower.github_app.dispatcher import DispatchReceipt

        class _ToggleRejectDispatcher:
            def __init__(self) -> None:
                self.reject = True
                self.seen_task_ids: list[str] = []

            def dispatch(self, task: ReconciliationTask) -> DispatchReceipt:
                self.seen_task_ids.append(task.task_id)
                if self.reject:
                    return DispatchReceipt(
                        accepted=False,
                        mode="custom_queue",
                        task_id=task.task_id,
                        http_status=503,
                    )
                return DispatchReceipt(
                    accepted=True,
                    mode="custom_queue",
                    task_id=task.task_id,
                    http_status=202,
                )

        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 15, head_sha=SHA_A, labels=("builder:codex",))
        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        dispatcher = _ToggleRejectDispatcher()
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            dispatcher=dispatcher,
            clock=server.clock,
        )

        body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 15, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        headers = self._signed_headers(
            body, delivery_id="deliv-reject-retry-1", event_type="pull_request"
        )

        # 1. Rejected receipt -> raises TaskDispatchError AND forgets delivery_id!
        with self.assertRaises(TaskDispatchError):
            reconciler.handle_webhook(headers, body)
        self.assertEqual(len(reconciler.deduplicator), 0)

        # 2. HTTP endpoint surfaces rejected receipt as HTTP 503 retryable error!
        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0
        )
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/webhook",
                    body=body,
                    headers={**headers, "Content-Length": str(len(body))},
                )
                resp = conn.getresponse()
                err_body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 503)
                self.assertEqual(err_body["error"], "dispatch_failed")
                self.assertTrue(err_body["retryable"])
            finally:
                conn.close()
            self.assertEqual(len(reconciler.deduplicator), 0)

            # 3. Once dispatcher recovers, redelivery with the EXACT SAME delivery_id succeeds!
            dispatcher.reject = False
            conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn2.request(
                    "POST",
                    "/webhook",
                    body=body,
                    headers={**headers, "Content-Length": str(len(body))},
                )
                resp2 = conn2.getresponse()
                ok_body = json.loads(resp2.read().decode("utf-8"))
                self.assertEqual(resp2.status, 200)
                self.assertEqual(ok_body["status"], "dispatched")
            finally:
                conn2.close()
            self.assertEqual(len(reconciler.deduplicator), 1)
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_coalesced_reconcile_preserves_each_callers_source_and_stale_expected_head(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 19, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 1919,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        entered_eval = threading.Event()
        release_eval = threading.Event()
        orig_files = reconciler.client.list_pull_files_metadata

        def paused_files(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            entered_eval.set()
            release_eval.wait(timeout=5.0)
            return orig_files(repo, pr_number, **kw)

        reconciler.client.list_pull_files_metadata = paused_files  # type: ignore[method-assign]
        results: dict[str, Any] = {}

        def caller_poll() -> None:
            results["poll"] = reconciler.reconcile_pr(
                "acme/widget",
                19,
                expected_head_sha=None,
                source="poll",
            )

        def caller_webhook() -> None:
            results["webhook"] = reconciler.reconcile_pr(
                "acme/widget",
                19,
                expected_head_sha=SHA_B,  # Stale expected head vs live SHA_A!
                source="webhook",
            )

        t_poll = threading.Thread(target=caller_poll)
        t_poll.start()
        self.assertTrue(entered_eval.wait(timeout=5.0))

        t_webhook = threading.Thread(target=caller_webhook)
        t_webhook.start()
        # Wait briefly until webhook caller has entered coordinator queue behind caller_poll.
        deadline = time.monotonic() + 2.0
        coord_key = ("101", 19, SHA_A)
        while time.monotonic() < deadline:
            with reconciler.coordinator._lock:
                slot = reconciler.coordinator._active.get(coord_key)
                if slot is not None and slot.dirty:
                    break
            time.sleep(0.01)
        release_eval.set()
        t_poll.join(timeout=5.0)
        t_webhook.join(timeout=5.0)

        self.assertEqual(results["poll"].source, "poll")
        self.assertFalse(results["poll"].stale_expected_head)
        self.assertFalse(results["poll"].coalesced)
        self.assertEqual(results["webhook"].source, "webhook")
        self.assertTrue(results["webhook"].stale_expected_head)
        self.assertTrue(results["webhook"].coalesced)

    def test_audit_attestation_preserves_repo_private_visibility_for_structured_findings(
        self,
    ) -> None:
        structured_findings = [
            {
                "finding_id": "F1",
                "severity": "P3",
                "file": "src/app.py",
                "line": 12,
                "title": "Minor naming suggestion",
            }
        ]

        # 1. Public repo (base.repo.private is False): structured-findings publication PASSES!
        pub_server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        pub_server.set_pr(
            "acme/widget",
            41,
            head_sha=SHA_A,
            labels=("builder:codex",),
            repo_private=False,
        )
        pub_server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        pub_server.add_audit_publication_comment(
            "acme/widget",
            41,
            lane="claude",
            head_sha=SHA_A,
            verdict="PASS",
            comment_id=4101,
            run_id=94101,
            attested=True,
            findings=structured_findings,
        )
        pub_rec = self._make_reconciler(
            pub_server, profile_name="active", allow_actions_read=True
        )
        pub_res = pub_rec.reconcile_pr("acme/widget", 41, source="poll")
        self.assertEqual(pub_res.status, "published")
        self.assertEqual(pub_res.verdict.state, "success")

        # 2. Private repo (base.repo.private is True): attested structured-findings publication PASSES!
        priv_server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        priv_server.set_pr(
            "acme/widget",
            42,
            head_sha=SHA_B,
            labels=("builder:codex",),
            repo_private=True,
        )
        priv_server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        priv_server.add_audit_publication_comment(
            "acme/widget",
            42,
            lane="claude",
            head_sha=SHA_B,
            verdict="PASS",
            comment_id=4201,
            run_id=94201,
            attested=True,
            findings=structured_findings,
        )
        priv_rec = self._make_reconciler(
            priv_server, profile_name="active", allow_actions_read=True
        )
        priv_res = priv_rec.reconcile_pr("acme/widget", 42, source="poll")
        self.assertEqual(priv_res.status, "published")
        self.assertEqual(priv_res.verdict.state, "success")

        # 3. Private repo with UNATTESTED structured-findings publication: still REJECTED!
        unk_server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        unk_server.set_pr(
            "acme/widget",
            43,
            head_sha=SHA_C,
            labels=("builder:codex",),
            repo_private=True,
        )
        unk_server.set_checks(
            "acme/widget",
            SHA_C,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        unk_server.add_audit_publication_comment(
            "acme/widget",
            43,
            lane="claude",
            head_sha=SHA_C,
            verdict="PASS",
            comment_id=4301,
            run_id=94301,
            attested=False,
            findings=structured_findings,
        )
        unk_rec = self._make_reconciler(
            unk_server, profile_name="active", allow_actions_read=True
        )
        unk_res = unk_rec.reconcile_pr("acme/widget", 43, source="poll")
        self.assertEqual(unk_res.verdict.state, "pending")
        self.assertEqual(unk_res.verdict.reasons, ("independent_review_required",))

    def test_scoped_installation_token_422_halts_with_owner_action_diagnostic(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        token_calls: list[dict[str, Any]] = []

        def transport_422(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, timeout
            token_calls.append(json.loads((body or b"{}").decode("utf-8")))
            return _json_response(
                422,
                {
                    "message": (
                        "There is at least one repository that does not exist or is not "
                        "accessible to the parent installation."
                    )
                },
            )

        config = _make_config(
            profile_name="active",
            repos=("acme/widget", "acme/removed-repo"),
            app_slug="code-mower-app",
        )
        provider = InstallationTokenProvider(
            config,
            transport=transport_422,
            signer=_dummy_signer,
            clock=clock,
        )
        with self.assertRaises(InstallationRevokedError) as ctx:
            provider.get_token()
        self.assertTrue(provider.is_halted)
        self.assertEqual(ctx.exception.diagnostic.http_status, 422)
        self.assertEqual(ctx.exception.diagnostic.reason, "credentials_unavailable")
        self.assertIn("allowlist", ctx.exception.diagnostic.owner_action.lower())
        self.assertEqual(len(token_calls), 1)
        self.assertEqual(sorted(token_calls[0]["repositories"]), ["removed-repo", "widget"])

        # Subsequent poll_once sees halted provider immediately without repeating HTTP 422 calls!
        server = FakeGitHubServer(profile_name="active")
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=clock, sleep=clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=clock)
        sweep = reconciler.poll_once()
        self.assertTrue(sweep.halted)
        self.assertIsNotNone(sweep.owner_action)
        self.assertEqual(sweep.owner_action.http_status, 422)
        self.assertEqual(len(token_calls), 1)

    def test_polling_paces_against_rate_limit_and_skips_fresh_settled_prs_while_webhooks_run_immediately(
        self,
    ) -> None:
        # 1. 25 settled open PRs in shadow mode: Sweep 1 reconciles all 25; Sweep 2 (304 Not Modified,
        #    unchanged head_sha & updated_at within TTL) skips redundant per-PR fetches cleanly,
        #    and adaptive recommended_poll_interval_seconds(120) paces above 120s to stay inside
        #    the 5,000 req/hr quota!
        server = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        for num in range(1, 26):
            sha = f"{num:040x}"
            server.set_pr("acme/widget", num, head_sha=sha, labels=("builder:codex",))
            server.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": 6000 + num,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        reconciler = self._make_reconciler(
            server,
            profile_name="shadow",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        get_pr_calls = {"n": 0}
        orig_get_pr = reconciler.client.get_pull_request

        def counting_get_pr(repo: str, pr_number: int, **kw: Any) -> Any:
            get_pr_calls["n"] += 1
            return orig_get_pr(repo, pr_number, **kw)

        reconciler.client.get_pull_request = counting_get_pr  # type: ignore[method-assign]

        sweep1 = reconciler.poll_once()
        self.assertFalse(sweep1.halted)
        self.assertEqual(len(sweep1.repositories[0].pr_results), 25)
        self.assertTrue(all(r.status == "shadow_observed" for r in sweep1.repositories[0].pr_results))
        # Adaptive poll interval scales > 120s for 25 open PRs so hourly quota stays < 5,000 req/hr!
        adaptive_25 = reconciler.recommended_poll_interval_seconds(120)
        self.assertGreater(adaptive_25, 120)
        self.assertLessEqual((3600.0 / adaptive_25) * (1 + 25 * 8), 5000.0)

        # Immediate Sweep 2 gets 304 Not Modified and skips all 25 settled PRs (0 get_pull_request calls!).
        get_pr_calls["n"] = 0
        sweep2 = reconciler.poll_once()
        self.assertTrue(sweep2.repositories[0].not_modified)
        self.assertEqual(sweep2.repositories[0].status, "not_modified")
        self.assertEqual(get_pr_calls["n"], 0)
        self.assertTrue(all(r.status == "skipped_fresh" for r in sweep2.repositories[0].pr_results))

        # Advancing clock past settled TTL (300s) resumes periodic refresh cleanly.
        server.clock.advance(301.0)
        sweep3 = reconciler.poll_once()
        self.assertGreater(get_pr_calls["n"], 0)
        self.assertTrue(all(r.status == "shadow_observed" for r in sweep3.repositories[0].pr_results))

        # 2. Low X-RateLimit-Remaining defers excess polling PRs (preserving webhook reserve)
        #    while an inbound webhook STILL reconciles a deferred PR immediately!
        server_rl = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        for num in range(1, 11):
            sha = f"{(100 + num):040x}"
            server_rl.set_pr("acme/widget", num, head_sha=sha, labels=("builder:codex",))
            server_rl.set_checks(
                "acme/widget",
                sha,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
        orig_transport = server_rl.api_transport

        def low_quota_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            # Reserve is 500 -> 524 leaves 24 usable reqs -> budget of 3 PRs per sweep (24 // 8).
            enriched["x-ratelimit-remaining"] = "524"
            enriched["x-ratelimit-reset"] = str(int(server_rl.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_rl = _make_config(profile_name="shadow", repos=("acme/widget",))
        prov_rl = InstallationTokenProvider(
            cfg_rl,
            transport=server_rl.auth_transport,
            signer=_dummy_signer,
            clock=server_rl.clock,
        )
        cli_rl = GitHubAppClient(
            prov_rl,
            transport=low_quota_transport,
            clock=server_rl.clock,
            sleep=server_rl.clock.sleep,
        )
        rec_rl = Reconciler(cli_rl, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_rl.clock)
        sweep_rl = rec_rl.poll_once()
        statuses_rl = {r.pr_number: r.status for r in sweep_rl.repositories[0].pr_results}
        self.assertEqual(sum(1 for st in statuses_rl.values() if st == "shadow_observed"), 3)
        self.assertEqual(sum(1 for st in statuses_rl.values() if st == "deferred_rate_limit"), 7)
        self.assertGreater(rec_rl.recommended_poll_interval_seconds(120), 600)

        # Webhook for a deferred PR (#10) reconciles immediately despite low polling budget!
        self.assertEqual(statuses_rl[10], "deferred_rate_limit")
        pr10_sha = f"{110:040x}"
        wh_body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 10, "head": {"sha": pr10_sha}},
            }
        ).encode("utf-8")
        wh_res = rec_rl.handle_webhook(
            self._signed_headers(wh_body, delivery_id="deliv-rl-bypass-10", event_type="pull_request"),
            wh_body,
        )
        self.assertEqual(wh_res.status, "dispatched")
        self.assertIsNotNone(wh_res.dispatch_receipt)
        self.assertEqual(wh_res.dispatch_receipt.result[0].status, "shadow_observed")

        # Single-shot `reconcile --once` MUST exit 1 when any PR is deferred_rate_limit,
        # while resident `serve` background poll stays healthy and adaptively paced!
        out_once = io.StringIO()
        with redirect_stdout(out_once):
            rc_once = github_app_cli.main(["reconcile", "--once", "--json"], reconciler=rec_rl)
        self.assertEqual(rc_once, 1)
        once_payload = json.loads(out_once.getvalue())
        self.assertTrue(
            any(
                pr["status"] == "deferred_rate_limit"
                for pr in once_payload["repositories"][0]["pr_results"]
            )
        )
        bg_status = github_app_cli.BackgroundPollStatus(clock=server_rl.clock)
        bg_err = io.StringIO()
        github_app_cli.run_background_poll_cycle(rec_rl, bg_status, err_stream=bg_err)
        self.assertTrue(bg_status.is_healthy)
        self.assertFalse(bg_status.is_degraded)
        self.assertGreater(rec_rl.recommended_poll_interval_seconds(120), 600)
        # Explicit owner-configured poll interval > 1800s MUST never be reduced!
        self.assertEqual(rec_rl.recommended_poll_interval_seconds(3600), 3600)

        # 3. Repeatedly failing PR under a tight budget (1 PR/sweep) records its attempt so
        #    unattempted healthy PR #2 runs next instead of being starved!
        server_fair = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server_fair.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_fair.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",))
        server_fair.pr_error_status[("acme/widget", 1)] = 500
        server_fair.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        orig_fair_transport = server_fair.api_transport

        def tight_budget_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_fair_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            # Reserve 500 -> 508 leaves 8 usable reqs -> budget of 1 PR per sweep!
            enriched["x-ratelimit-remaining"] = "508"
            enriched["x-ratelimit-reset"] = str(int(server_fair.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_fair = _make_config(profile_name="shadow", repos=("acme/widget",))
        prov_fair = InstallationTokenProvider(
            cfg_fair,
            transport=server_fair.auth_transport,
            signer=_dummy_signer,
            clock=server_fair.clock,
        )
        cli_fair = GitHubAppClient(
            prov_fair,
            transport=tight_budget_transport,
            clock=server_fair.clock,
            sleep=server_fair.clock.sleep,
        )
        rec_fair = Reconciler(cli_fair, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_fair.clock)

        # Sweep 1 attempts PR #1 (fails HTTP 500) and defers PR #2.
        fair1 = {r.pr_number: r.status for r in rec_fair.poll_once().repositories[0].pr_results}
        self.assertEqual(fair1, {1: "error", 2: "deferred_rate_limit"})

        # Sweep 2 MUST prioritize unattempted healthy PR #2 over previously failed PR #1!
        server_fair.clock.advance(10.0)
        fair2 = {r.pr_number: r.status for r in rec_fair.poll_once().repositories[0].pr_results}
        self.assertEqual(fair2, {2: "shadow_observed", 1: "deferred_rate_limit"})

        # Sweep 3 retries PR #1 once PR #2 has been attempted (never permanently skipped as fresh!).
        server_fair.clock.advance(10.0)
        fair3 = {r.pr_number: r.status for r in rec_fair.poll_once().repositories[0].pr_results}
        self.assertEqual(fair3[1], "error")

        # 4. Starvation-free round-robin under sustained tight budget (1 PR/sweep):
        #    2 pending PRs (#2, #3) + 1 overdue success PR (#1) MUST still reconcile PR #1 once
        #    its settled refresh TTL expires and it becomes the oldest due PR!
        server_rr = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server_rr.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_rr.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",))
        server_rr.set_pr("acme/widget", 3, head_sha=SHA_C, labels=("builder:codex",))
        # PR #1 passes (success); PRs #2 and #3 remain pending (no audit pass yet).
        server_rr.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 7001,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        for sha in (SHA_B, SHA_C):
            server_rr.set_checks(
                "acme/widget",
                sha,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
        orig_rr_transport = server_rr.api_transport

        def rr_budget_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_rr_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            enriched["x-ratelimit-remaining"] = "508"  # Budget = 1 PR/sweep
            enriched["x-ratelimit-reset"] = str(int(server_rr.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_rr = _make_config(profile_name="shadow", repos=("acme/widget",))
        prov_rr = InstallationTokenProvider(
            cfg_rr,
            transport=server_rr.auth_transport,
            signer=_dummy_signer,
            clock=server_rr.clock,
        )
        cli_rr = GitHubAppClient(
            prov_rr,
            transport=rr_budget_transport,
            clock=server_rr.clock,
            sleep=server_rr.clock.sleep,
        )
        rec_rr = Reconciler(
            cli_rr,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=server_rr.clock,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        # Initial 3 sweeps evaluate PR #1 (success at t=0), PR #2 (pending at t=10), PR #3 (pending at t=20).
        r1 = {r.pr_number: r.status for r in rec_rr.poll_once().repositories[0].pr_results}
        self.assertEqual(r1[1], "shadow_observed")
        server_rr.clock.advance(10.0)
        r2 = {r.pr_number: r.status for r in rec_rr.poll_once().repositories[0].pr_results}
        self.assertEqual(r2[2], "shadow_observed")
        server_rr.clock.advance(10.0)
        r3 = {r.pr_number: r.status for r in rec_rr.poll_once().repositories[0].pr_results}
        self.assertEqual(r3[3], "shadow_observed")

        # Advance past PR #1's 300s settled TTL: PR #1 (last_ts=0) is now OLDER than pending
        # PR #2 (last_ts=10) and PR #3 (last_ts=20), so PR #1 MUST be reconciled next (zero starvation)!
        server_rr.clock.advance(301.0)
        r4 = {r.pr_number: r.status for r in rec_rr.poll_once().repositories[0].pr_results}
        self.assertEqual(
            r4,
            {1: "shadow_observed", 2: "deferred_rate_limit", 3: "deferred_rate_limit"},
        )

        # 5. Cross-repository round-robin fairness under sustained tight budget (1 PR/sweep):
        #    Two allowlisted repos (acme/repo-a, acme/repo-b) MUST rotate across sweeps so
        #    repo-a reconciles on Sweep 1 and repo-b reconciles on Sweep 2 (zero repo starvation)!
        server_multi = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server_multi.set_pr("acme/repo-a", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_multi.set_pr("acme/repo-b", 2, head_sha=SHA_B, labels=("builder:codex",))
        for repo_name, sha in (("acme/repo-a", SHA_A), ("acme/repo-b", SHA_B)):
            server_multi.set_checks(
                repo_name,
                sha,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
        orig_multi_transport = server_multi.api_transport

        def multi_budget_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_multi_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            enriched["x-ratelimit-remaining"] = "508"  # Budget = 1 PR across entire sweep
            enriched["x-ratelimit-reset"] = str(int(server_multi.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_multi = _make_config(
            profile_name="shadow",
            repos=("acme/repo-a", "acme/repo-b"),
        )
        prov_multi = InstallationTokenProvider(
            cfg_multi,
            transport=server_multi.auth_transport,
            signer=_dummy_signer,
            clock=server_multi.clock,
        )
        cli_multi = GitHubAppClient(
            prov_multi,
            transport=multi_budget_transport,
            clock=server_multi.clock,
            sleep=server_multi.clock.sleep,
        )
        rec_multi = Reconciler(
            cli_multi, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_multi.clock
        )

        m_sweep1 = {
            repo_res.repo: repo_res.pr_results[0].status
            for repo_res in rec_multi.poll_once().repositories
        }
        self.assertEqual(
            m_sweep1,
            {"acme/repo-a": "shadow_observed", "acme/repo-b": "deferred_rate_limit"},
        )

        server_multi.clock.advance(10.0)
        m_sweep2 = {
            repo_res.repo: repo_res.pr_results[0].status
            for repo_res in rec_multi.poll_once().repositories
        }
        self.assertEqual(
            m_sweep2,
            {"acme/repo-b": "shadow_observed", "acme/repo-a": "deferred_rate_limit"},
        )

        # 6. Frequently force-pushed PR #1 MUST NOT starve overdue PR #2 under a 1-PR/sweep
        #    budget: even when PR #1 receives a brand-new head_sha + updated_at before every
        #    consecutive sweep, overdue PR #2 (older last_reconciled_at) reconciles next!
        server_churn = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        churn_sha_1 = f"{0xC101:040x}"
        churn_sha_2 = f"{0xC102:040x}"
        churn_sha_3 = f"{0xC103:040x}"
        churn_sha_4 = f"{0xC104:040x}"
        overdue_sha = f"{0xD200:040x}"
        server_churn.set_pr(
            "acme/widget",
            1,
            head_sha=churn_sha_1,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:00:01Z",
        )
        server_churn.set_pr(
            "acme/widget",
            2,
            head_sha=overdue_sha,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:00:01Z",
        )
        for sha in (churn_sha_1, churn_sha_2, churn_sha_3, churn_sha_4, overdue_sha):
            server_churn.set_checks(
                "acme/widget",
                sha,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
        orig_churn_transport = server_churn.api_transport

        def churn_budget_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_churn_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            enriched["x-ratelimit-remaining"] = "508"  # Budget = 1 PR/sweep
            enriched["x-ratelimit-reset"] = str(int(server_churn.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_churn = _make_config(profile_name="shadow", repos=("acme/widget",))
        prov_churn = InstallationTokenProvider(
            cfg_churn,
            transport=server_churn.auth_transport,
            signer=_dummy_signer,
            clock=server_churn.clock,
        )
        cli_churn = GitHubAppClient(
            prov_churn,
            transport=churn_budget_transport,
            clock=server_churn.clock,
            sleep=server_churn.clock.sleep,
        )
        rec_churn = Reconciler(
            cli_churn, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_churn.clock
        )

        # Sweep 1 (t=0): PR #1 reconciled, PR #2 deferred.
        c1 = {r.pr_number: r.status for r in rec_churn.poll_once().repositories[0].pr_results}
        self.assertEqual(c1, {1: "shadow_observed", 2: "deferred_rate_limit"})

        # Force-push PR #1 before Sweep 2 (t=10): never-evaluated PR #2 MUST run first!
        server_churn.clock.advance(10.0)
        server_churn.set_pr(
            "acme/widget",
            1,
            head_sha=churn_sha_2,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:00:10Z",
        )
        c2 = {r.pr_number: r.status for r in rec_churn.poll_once().repositories[0].pr_results}
        self.assertEqual(c2, {2: "shadow_observed", 1: "deferred_rate_limit"})

        # Force-push PR #1 again before Sweep 3 (t=20): PR #1 (last_ts=0) is now older than PR #2 (last_ts=10).
        server_churn.clock.advance(10.0)
        server_churn.set_pr(
            "acme/widget",
            1,
            head_sha=churn_sha_3,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:00:20Z",
        )
        c3 = {r.pr_number: r.status for r in rec_churn.poll_once().repositories[0].pr_results}
        self.assertEqual(c3, {1: "shadow_observed", 2: "deferred_rate_limit"})

        # Advance past TTL and force-push PR #1 YET AGAIN before Sweep 4 (t=330):
        # PR #2 (last_ts=10) is older than PR #1 (last_ts=20), so PR #2 MUST run despite PR #1's new HEAD!
        server_churn.clock.advance(310.0)
        server_churn.set_pr(
            "acme/widget",
            1,
            head_sha=churn_sha_4,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:05:30Z",
        )
        c4 = {r.pr_number: r.status for r in rec_churn.poll_once().repositories[0].pr_results}
        self.assertEqual(c4, {2: "shadow_observed", 1: "deferred_rate_limit"})

    def test_poll_once_isolates_transient_token_exchange_502_while_revocation_still_halts(
        self,
    ) -> None:
        # 1. Transient HTTP 502 during installation-token exchange on repo 1 MUST be isolated as
        #    status="error" ("auth_unavailable") so repo 2 still reconciles once token exchange
        #    recovers (without halting the provider)!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/first", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/second", 2, head_sha=SHA_B, labels=("builder:codex",))
        server.set_checks(
            "acme/second",
            SHA_B,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 972,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_B,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        auth_calls = {"n": 0}

        def flaky_repo_auth_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            auth_calls["n"] += 1
            if auth_calls["n"] == 1:
                return _json_response(502, {"message": "Bad Gateway"})
            return server.auth_transport(method, url, headers, body, timeout)

        config = _make_config(
            profile_name="active",
            repos=("acme/first", "acme/second"),
            app_slug="code-mower-app",
        )
        provider = InstallationTokenProvider(
            config,
            transport=flaky_repo_auth_transport,
            signer=_dummy_signer,
            clock=server.clock,
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=server.clock,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )

        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertFalse(provider.is_halted)
        by_repo = {r.repo: r for r in sweep.repositories}
        self.assertEqual(by_repo["acme/first"].status, "error")
        self.assertEqual(by_repo["acme/first"].error, "auth_unavailable")
        self.assertEqual(by_repo["acme/second"].status, "reconciled")
        self.assertEqual(by_repo["acme/second"].pr_results[0].status, "published")
        self.assertEqual(by_repo["acme/second"].pr_results[0].verdict.state, "success")

        # 2. Transient token-exchange failure mid-sweep (between PR #1 and PR #2 in one repo)
        #    MUST isolate PR #1 as status="error" while PR #2 still reconciles!
        server_pr = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server_pr.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_pr.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",))
        for sha, cid in ((SHA_A, 981), (SHA_B, 982)):
            server_pr.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": cid,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        pr_auth_calls = {"n": 0}

        def flaky_pr_auth_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            pr_auth_calls["n"] += 1
            if pr_auth_calls["n"] == 2:
                return _json_response(503, {"message": "Service Unavailable"})
            # Issue short-lived token (301s) on first call so advancing clock triggers refresh.
            return _token_response(
                expires_at=datetime.fromtimestamp(server_pr.clock() + 301, tz=timezone.utc),
                permissions=dict(server_pr.profile.required_permissions),
            )

        cfg_pr = _make_config(
            profile_name="active", repos=("acme/widget",), app_slug="code-mower-app"
        )
        prov_pr = InstallationTokenProvider(
            cfg_pr,
            transport=flaky_pr_auth_transport,
            signer=_dummy_signer,
            clock=server_pr.clock,
        )
        cli_pr = GitHubAppClient(
            prov_pr,
            transport=server_pr.api_transport,
            clock=server_pr.clock,
            sleep=server_pr.clock.sleep,
        )
        rec_pr = Reconciler(
            cli_pr,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=server_pr.clock,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_get_pr = rec_pr.client.get_pull_request
        advanced = {"done": False}

        def expire_token_before_pr1(repo: str, pr_number: int, **kw: Any) -> Any:
            if pr_number == 1 and not advanced["done"]:
                advanced["done"] = True
                # Advance past token refresh skew so PR #1 triggers token refresh #2 (HTTP 503).
                server_pr.clock.advance(50)
            return orig_get_pr(repo, pr_number, **kw)

        rec_pr.client.get_pull_request = expire_token_before_pr1  # type: ignore[method-assign]
        sweep_pr = rec_pr.poll_once()
        self.assertFalse(sweep_pr.halted)
        self.assertFalse(prov_pr.is_halted)
        by_pr = {item.pr_number: item for item in sweep_pr.repositories[0].pr_results}
        self.assertEqual(by_pr[1].status, "error")
        self.assertEqual(by_pr[1].error, "auth_unavailable")
        self.assertEqual(by_pr[2].status, "published")
        self.assertEqual(by_pr[2].verdict.state, "success")

        # 3. Permanent revocation (InstallationRevokedError) STILL halts the sweep immediately!
        rev_server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        rev_server.revoked = True
        rev_rec = self._make_reconciler(
            rev_server, profile_name="active", repos=("acme/first", "acme/second")
        )
        rev_sweep = rev_rec.poll_once()
        self.assertTrue(rev_sweep.halted)
        self.assertTrue(rev_rec.client.token_provider.is_halted)
        self.assertEqual(len(rev_sweep.repositories), 1)
        self.assertEqual(rev_sweep.repositories[0].status, "halted")

    def test_poll_once_force_refreshes_and_clears_stale_etag_consistently(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 1, head_sha=SHA_A, etag='W/"v1"')
        reconciler = self._make_reconciler(server, profile_name="shadow")

        # Initial sweep caches ETag W/"v1".
        sweep1 = reconciler.poll_once()
        self.assertEqual(sweep1.repositories[0].etag, 'W/"v1"')
        self.assertIn('W/"v1"', reconciler.checkpoint.etags.values())

        # Server advances to W/"v2"; forced sweep bypasses 304 and refreshes cached ETag to W/"v2".
        server.set_pr("acme/widget", 2, head_sha=SHA_B, etag='W/"v2"')
        sweep2 = reconciler.poll_once(force=True)
        self.assertFalse(sweep2.repositories[0].not_modified)
        self.assertEqual(sweep2.repositories[0].etag, 'W/"v2"')
        self.assertEqual(list(reconciler.checkpoint.etags.values()), ['W/"v2"'])

        # Subsequent normal sweep validates against fresh W/"v2" -> 304 Not Modified!
        sweep3 = reconciler.poll_once()
        self.assertTrue(sweep3.repositories[0].not_modified)
        self.assertEqual(sweep3.repositories[0].etag, 'W/"v2"')

        # Forced sweep returning no ETag clears any prior stale cached ETag.
        server.repo_etags["acme/widget"] = ""
        sweep4 = reconciler.poll_once(force=True)
        self.assertFalse(sweep4.repositories[0].not_modified)
        self.assertEqual(reconciler.checkpoint.etags, {})

    def test_checkpoint_evicts_closed_prs_and_enforces_bounded_retention(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 1, head_sha=SHA_A, etag='W/"e1"')
        server.set_pr("acme/widget", 2, head_sha=SHA_B, etag='W/"e1"')
        server.set_pr("acme/widget", 3, head_sha=SHA_C, etag='W/"e1"')
        reconciler = self._make_reconciler(server, profile_name="shadow")

        # Initial sweep populates open_prs_by_repo, pr_heads, and last_verdicts for PRs #1..#3.
        reconciler.poll_once()
        self.assertEqual(reconciler.checkpoint.open_prs_by_repo["acme/widget"], [1, 2, 3])
        self.assertIn("acme/widget#1", reconciler.checkpoint.pr_heads)
        self.assertIn("acme/widget#1", reconciler.checkpoint.last_verdicts)
        self.assertIn("acme/widget#2", reconciler.checkpoint.pr_heads)
        self.assertIn("acme/widget#2", reconciler.checkpoint.last_verdicts)

        # 1. Direct reconcile_pr() observing PR #1 closed MUST evict it from all 3 maps!
        server.set_pr("acme/widget", 1, head_sha=SHA_A, state="closed", etag='W/"e2"')
        closed_res = reconciler.reconcile_pr("acme/widget", 1, source="webhook")
        self.assertEqual(closed_res.status, "pr_closed")
        self.assertEqual(reconciler.checkpoint.open_prs_by_repo["acme/widget"], [2, 3])
        self.assertNotIn("acme/widget#1", reconciler.checkpoint.pr_heads)
        self.assertNotIn("acme/widget#1", reconciler.checkpoint.last_verdicts)

        # 2. Full poll_once() sweep where PR #2 is no longer open MUST prune PR #2 from all maps!
        server.set_pr("acme/widget", 2, head_sha=SHA_B, state="closed", etag='W/"e3"')
        reconciler.poll_once()
        self.assertEqual(reconciler.checkpoint.open_prs_by_repo["acme/widget"], [3])
        self.assertNotIn("acme/widget#2", reconciler.checkpoint.pr_heads)
        self.assertNotIn("acme/widget#2", reconciler.checkpoint.last_verdicts)
        self.assertIn("acme/widget#3", reconciler.checkpoint.pr_heads)
        self.assertIn("acme/widget#3", reconciler.checkpoint.last_verdicts)

        # 3. Defense-in-depth bounded retention cap evicts oldest PR entries cleanly.
        bounded_server = FakeGitHubServer(profile_name="shadow")
        for idx in range(1, 6):
            bounded_server.set_pr("acme/widget", idx, head_sha=f"{idx:040x}")
        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config,
            transport=bounded_server.auth_transport,
            signer=_dummy_signer,
            clock=bounded_server.clock,
        )
        client = GitHubAppClient(
            provider,
            transport=bounded_server.api_transport,
            clock=bounded_server.clock,
            sleep=bounded_server.clock.sleep,
        )
        bounded_reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=bounded_server.clock,
            max_checkpoint_pr_entries=3,
        )
        bounded_reconciler.poll_once()
        self.assertEqual(len(bounded_reconciler.checkpoint.pr_heads), 3)
        self.assertEqual(len(bounded_reconciler.checkpoint.last_verdicts), 3)
        # Oldest (#1, #2) evicted; newest (#3, #4, #5) retained.
        self.assertEqual(
            set(bounded_reconciler.checkpoint.pr_heads.keys()),
            {"acme/widget#3", "acme/widget#4", "acme/widget#5"},
        )

    def test_checkpoint_concurrent_reads_mutations_and_save_are_thread_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ckpt_path = Path(tmp) / "checkpoint.json"
            server = FakeGitHubServer(profile_name="shadow")
            for pr_num in range(1, 7):
                server.set_pr("acme/widget", pr_num, head_sha=f"{pr_num:040x}")
            config = _make_config(profile_name="shadow", repos=("acme/widget",))
            provider = InstallationTokenProvider(
                config,
                transport=server.auth_transport,
                signer=_dummy_signer,
                clock=server.clock,
            )
            client = GitHubAppClient(
                provider,
                transport=server.api_transport,
                clock=server.clock,
                sleep=server.clock.sleep,
            )
            reconciler = Reconciler(
                client,
                webhook_secret=WEBHOOK_HMAC_FIXTURE,
                checkpoint=ReconciliationCheckpoint(path=ckpt_path),
                clock=server.clock,
            )
            errors: list[BaseException] = []

            def poll_worker() -> None:
                try:
                    for _ in range(8):
                        reconciler.poll_once(force=True)
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            def toggle_worker() -> None:
                try:
                    for idx in range(25):
                        pr_id = (idx % 6) + 1
                        reconciler._remember_open_pr("acme/widget", pr_id)
                        reconciler._forget_open_pr("acme/widget", pr_id)
                        reconciler._remember_open_pr("acme/widget", pr_id)
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [
                threading.Thread(target=poll_worker),
                threading.Thread(target=toggle_worker),
                threading.Thread(target=toggle_worker),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10.0)

            self.assertEqual(errors, [])
            saved = json.loads(ckpt_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema"], "code_mower.githubAppCheckpoint.v1")


class CliServerAndPackagingTests(unittest.TestCase):
    def test_cli_profile_check_and_reconcile_once_exit_codes(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = code_mower_cli.main(["github-app", "profile-check", "--profile", "shadow", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["profile"]["name"], "shadow")
        self.assertFalse(data["profile"]["allows_merge"])
        self.assertEqual(data["addendum"]["contents_permission"], "none")

        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 8, head_sha=SHA_A, labels=("builder:codex", "claude-audit-done"))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        config = _make_config(
            profile_name="active", repos=("acme/widget",), allow_actions_read=True
        )
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)

        out = io.StringIO()
        with redirect_stdout(out):
            rc_once = github_app_cli.main(["reconcile", "--once", "--json"], reconciler=reconciler)
        self.assertEqual(rc_once, 0)
        sweep = json.loads(out.getvalue())
        self.assertFalse(sweep["halted"])
        self.assertEqual(sweep["repositories"][0]["pr_results"][0]["status"], "published")

        # When a PR encounters a non-auth API error (incomplete sweep), reconcile --once exits 1.
        server_err = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server_err.set_pr("acme/widget", 8, head_sha=SHA_A)
        server_err.pr_error_status[("acme/widget", 8)] = 500
        err_provider = InstallationTokenProvider(
            config, transport=server_err.auth_transport, signer=_dummy_signer, clock=server_err.clock
        )
        err_client = GitHubAppClient(
            err_provider,
            transport=server_err.api_transport,
            clock=server_err.clock,
            sleep=server_err.clock.sleep,
        )
        err_reconciler = Reconciler(
            err_client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_err.clock
        )
        out_err = io.StringIO()
        with redirect_stdout(out_err):
            rc_err = github_app_cli.main(
                ["reconcile", "--once", "--json"], reconciler=err_reconciler
            )
        self.assertEqual(rc_err, 1)
        err_payload = json.loads(out_err.getvalue())
        self.assertFalse(err_payload["halted"])
        self.assertEqual(err_payload["repositories"][0]["pr_results"][0]["status"], "error")

        # Repo-level transient 503 also returns exit code 1.
        server_err.repo_list_error_status["acme/widget"] = 503
        out_repo_err = io.StringIO()
        with redirect_stdout(out_repo_err):
            rc_repo_err = github_app_cli.main(
                ["reconcile", "--once", "--force", "--json"], reconciler=err_reconciler
            )
        self.assertEqual(rc_repo_err, 1)
        repo_err_payload = json.loads(out_repo_err.getvalue())
        self.assertEqual(repo_err_payload["repositories"][0]["status"], "error")

        # PR hitting status="head_moving" (exhausted HEAD-race retries) ALSO exits 1 and marks degraded.
        server_race = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server_race.set_pr("acme/widget", 88, head_sha=SHA_A)
        race_provider = InstallationTokenProvider(
            config, transport=server_race.auth_transport, signer=_dummy_signer, clock=server_race.clock
        )
        race_client = GitHubAppClient(
            race_provider,
            transport=server_race.api_transport,
            clock=server_race.clock,
            sleep=server_race.clock.sleep,
        )
        shas = [SHA_A, SHA_B, SHA_C, "d" * 40, "e" * 40]
        race_idx = {"i": 0}
        orig_get_pr = race_client.get_pull_request

        def perpetually_moving_pr(repo: str, pr_number: int, *, use_etag: bool = False) -> Any:
            sha = shas[min(race_idx["i"], len(shas) - 1)]
            race_idx["i"] += 1
            server_race.set_pr(repo, pr_number, head_sha=sha)
            return orig_get_pr(repo, pr_number, use_etag=use_etag)

        race_client.get_pull_request = perpetually_moving_pr  # type: ignore[method-assign]
        race_reconciler = Reconciler(
            race_client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_race.clock
        )
        out_race = io.StringIO()
        with redirect_stdout(out_race):
            rc_race = github_app_cli.main(
                ["reconcile", "--once", "--json"], reconciler=race_reconciler
            )
        self.assertEqual(rc_race, 1)
        race_payload = json.loads(out_race.getvalue())
        self.assertEqual(race_payload["repositories"][0]["pr_results"][0]["status"], "head_moving")

        race_idx["i"] = 0
        poll_status = github_app_cli.BackgroundPollStatus(clock=server_race.clock)
        err_stream = io.StringIO()
        github_app_cli.run_background_poll_cycle(race_reconciler, poll_status, err_stream=err_stream)
        self.assertTrue(poll_status.is_degraded)

        # When revoked, reconcile --once returns exit code 2 with owner_action.
        server.revoked = True
        provider.record_auth_failure(403, endpoint="/app/installations/789012/access_tokens")
        out_halted = io.StringIO()
        with redirect_stdout(out_halted):
            rc_halted = github_app_cli.main(
                ["reconcile", "--once", "--json"], reconciler=reconciler
            )
        self.assertEqual(rc_halted, 2)
        halted_payload = json.loads(out_halted.getvalue())
        self.assertTrue(halted_payload["halted"])
        self.assertIsNotNone(halted_payload["owner_action"])

    def test_http_webhook_server_healthz_and_signature_enforcement(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 4, head_sha=SHA_A)
        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0
        )
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            def _request(
                method: str,
                path: str,
                *,
                body: bytes | None = None,
                headers: dict[str, str] | None = None,
            ) -> tuple[int, dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    req_headers = dict(headers or {})
                    if body is not None:
                        req_headers.setdefault("Content-Length", str(len(body)))
                    conn.request(method, path, body=body, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    return resp.status, json.loads(raw.decode("utf-8"))
                finally:
                    conn.close()

            # Healthy /healthz -> 200
            status, health = _request("GET", "/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(health["status"], "ok")

            # Unsigned POST /webhook -> 401
            payload = json.dumps({"zen": "keep it simple"}).encode("utf-8")
            bad_status, _ = _request(
                "POST",
                "/webhook",
                body=payload,
                headers={
                    "X-Hub-Signature-256": "sha256=" + "0" * 64,
                    "X-GitHub-Delivery": "d-bad",
                    "X-GitHub-Event": "ping",
                },
            )
            self.assertEqual(bad_status, 401)

            # Valid signed ping -> 200
            good_status, body = _request(
                "POST",
                "/webhook",
                body=payload,
                headers={
                    "X-Hub-Signature-256": compute_webhook_signature(payload, WEBHOOK_HMAC_FIXTURE),
                    "X-GitHub-Delivery": "d-good",
                    "X-GitHub-Event": "ping",
                },
            )
            self.assertEqual(good_status, 200)
            self.assertEqual(body["status"], "ping_ok")

            # After revocation halt, /healthz returns 503 with owner_action.
            provider.record_auth_failure(403, endpoint="/app/installations/789012/access_tokens")
            halted_status, halted_health = _request("GET", "/healthz")
            self.assertEqual(halted_status, 503)
            self.assertEqual(halted_health["status"], "halted")
            self.assertIsNotNone(halted_health["owner_action"])
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_webhook_http_server_bounds_stalled_and_truncated_client_reads(self) -> None:
        import socket

        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 4, head_sha=SHA_A)
        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)

        with self.assertRaises(ValueError):
            github_app_cli.create_webhook_http_server(
                reconciler, host="127.0.0.1", port=0, request_timeout_seconds=0
            )
        with self.assertRaises(ValueError):
            github_app_cli.create_webhook_http_server(
                reconciler, host="127.0.0.1", port=0, request_timeout_seconds=float("nan")
            )

        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0, request_timeout_seconds=0.35
        )
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. Stalled POST /webhook client -> server times out with 408 Request Timeout.
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                sock.settimeout(5.0)
                sock.sendall(
                    b"POST /webhook HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Length: 100\r\n"
                    b"\r\n"
                    b'{"partial":'
                )
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw_resp = b"".join(chunks).decode("utf-8", errors="replace")
            self.assertIn("408", raw_resp.splitlines()[0])
            self.assertIn("request_timeout", raw_resp)

            # 2. Premature EOF (short read) -> server returns 400 Bad Request cleanly.
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                sock.settimeout(5.0)
                sock.sendall(
                    b"POST /webhook HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Length: 100\r\n"
                    b"\r\n"
                    b'{"short":1}'
                )
                sock.shutdown(socket.SHUT_WR)
                chunks = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                eof_resp = b"".join(chunks).decode("utf-8", errors="replace")
            self.assertIn("400", eof_resp.splitlines()[0])
            self.assertIn("incomplete_body", eof_resp)

            # 3. Server remains responsive immediately afterwards.
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/healthz")
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(body["status"], "ok")
            finally:
                conn.close()
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_serve_binds_port_before_starting_background_poller(self) -> None:
        from contextlib import redirect_stderr
        import socket

        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 22, head_sha=SHA_A, labels=("builder:codex",))
        config = _make_config(
            profile_name="active", repos=("acme/widget",), app_slug="code-mower-app"
        )
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        poll_calls = {"n": 0}
        orig_poll = reconciler.poll_once

        def counting_poll(*args: Any, **kwargs: Any) -> Any:
            poll_calls["n"] += 1
            return orig_poll(*args, **kwargs)

        reconciler.poll_once = counting_poll  # type: ignore[method-assign]

        # Occupy an ephemeral loopback port so serve's bind fails with EADDRINUSE.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy_port = blocker.getsockname()[1]

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = github_app_cli.main(
                    [
                        "serve",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(busy_port),
                        "--webhook-secret",
                        WEBHOOK_HMAC_FIXTURE,
                    ],
                    env={},
                    reconciler=reconciler,
                )
        self.assertEqual(rc, 2)
        self.assertIn("failed to bind", err_buf.getvalue().lower())
        self.assertEqual(poll_calls["n"], 0)
        self.assertEqual(server.posted_statuses, [])

    def test_package_manifest_and_dockerfile_invariants(self) -> None:
        targets = {target for _src, target, _kind in PACKAGE_FILES}
        for path in (ROOT / "src/code_mower/github_app").glob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            self.assertIn(rel, targets)
        self.assertIn("docs/github-app-setup.md", targets)
        self.assertIn("docker/gate.Dockerfile", targets)
        manifest_in = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn("include docker/gate.Dockerfile", manifest_in)

        dockerfile = (ROOT / "docker/gate.Dockerfile").read_text(encoding="utf-8")
        self.assertIn("USER 10001:10001", dockerfile)
        self.assertIn('ENTRYPOINT ["python", "-m", "code_mower.github_app"]', dockerfile)
        self.assertIn('CMD ["serve"]', dockerfile)
        self.assertNotIn('CMD ["serve", "--host"', dockerfile)
        self.assertIn('CMD ["python", "-m", "code_mower.github_app", "healthcheck", "--endpoint", "/livez"]', dockerfile)
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", dockerfile)
        self.assertIn(".[github-app]", dockerfile)

    def test_background_poll_failure_surfaces_degraded_on_healthz_and_recovers(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 6, head_sha=SHA_A)
        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        poll_status = github_app_cli.BackgroundPollStatus(clock=server.clock)

        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0, poll_status=poll_status
        )
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            def _get_healthz() -> tuple[int, dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/healthz")
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            # Before first background poll succeeds, /healthz MUST return 503 initializing!
            self.assertFalse(poll_status.is_healthy)
            self.assertTrue(poll_status.is_initializing)
            init_code, init_body = _get_healthz()
            self.assertEqual(init_code, 503)
            self.assertEqual(init_body["status"], "initializing")
            self.assertEqual(init_body["poll_loop"]["last_sweep_status"], "never_run")

            # Simulate an unexpected failure in background poll_once().
            real_poll = reconciler.poll_once

            def failing_poll() -> Any:
                raise RuntimeError("transient dns failure")

            reconciler.poll_once = failing_poll  # type: ignore[method-assign]
            err_buf = io.StringIO()
            github_app_cli.run_background_poll_cycle(reconciler, poll_status, err_stream=err_buf)
            self.assertIn("github_app_poll_error", err_buf.getvalue())
            self.assertIn("RuntimeError", err_buf.getvalue())
            self.assertFalse(poll_status.is_healthy)

            degraded_code, degraded_body = _get_healthz()
            self.assertEqual(degraded_code, 503)
            self.assertEqual(degraded_body["status"], "degraded")
            self.assertEqual(degraded_body["poll_loop"]["consecutive_failures"], 1)
            self.assertEqual(degraded_body["poll_loop"]["last_error_type"], "RuntimeError")

            # Subsequent healthy poll restores /healthz to 200 OK.
            reconciler.poll_once = real_poll  # type: ignore[method-assign]
            github_app_cli.run_background_poll_cycle(reconciler, poll_status, err_stream=err_buf)
            self.assertTrue(poll_status.is_healthy)
            ok_code, ok_body = _get_healthz()
            self.assertEqual(ok_code, 200)
            self.assertEqual(ok_body["status"], "ok")
            self.assertEqual(ok_body["poll_loop"]["consecutive_failures"], 0)
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_webhook_http_server_handles_token_exchange_rate_limit_503_and_forgets_delivery(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 9, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        rate_limited = {"active": True}

        def flapping_auth_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            if rate_limited["active"]:
                return _json_response(
                    403,
                    {"message": "You have exceeded a secondary rate limit."},
                    headers={"Retry-After": "42"},
                )
            return server.auth_transport(method, url, headers, body, timeout)

        config = _make_config(
            profile_name="active", repos=("acme/widget",), allow_actions_read=True
        )
        provider = InstallationTokenProvider(
            config, transport=flapping_auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0
        )
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = json.dumps(
                {
                    "action": "synchronize",
                    "repository": {"id": 101, "full_name": "acme/widget"},
                    "pull_request": {"number": 9, "head": {"sha": SHA_A}},
                }
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-token-rl-1",
                "X-Hub-Signature-256": compute_webhook_signature(payload, WEBHOOK_HMAC_FIXTURE),
            }

            def _post_webhook() -> tuple[int, dict[str, str], dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("POST", "/webhook", body=payload, headers=headers)
                    resp = conn.getresponse()
                    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                    return resp.status, resp_headers, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            # 1. Rate-limited token exchange returns structured HTTP 503 with Retry-After,
            #    does NOT halt provider, and forgets delivery_id so retry succeeds!
            status1, resp_headers1, body1 = _post_webhook()
            self.assertEqual(status1, 503)
            self.assertEqual(resp_headers1.get("retry-after"), "42")
            self.assertEqual(body1["error"], "rate_limited")
            self.assertTrue(body1["retryable"])
            self.assertEqual(body1["retry_after_seconds"], 42)
            self.assertFalse(provider.is_halted)
            self.assertEqual(len(reconciler.deduplicator), 0)

            # 2. Once rate limit clears and Retry-After deadline expires, retrying the exact
            #    same X-GitHub-Delivery succeeds!
            rate_limited["active"] = False
            server.clock.advance(43)
            status2, _resp_headers2, body2 = _post_webhook()
            self.assertEqual(status2, 200)
            self.assertEqual(body2["status"], "dispatched")
            self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_inline_webhook_surfaces_error_head_moving_and_halted_outcomes_as_503(self) -> None:
        # 1. Incomplete inline outcome ("error" from failing shared-HEAD peer) -> HTTP 503 + forget.
        server_err = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server_err.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_err.set_pr("acme/widget", 2, head_sha=SHA_A, labels=("builder:codex",))
        server_err.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server_err.add_attested_audit("acme/widget", SHA_A, lane="claude")
        server_err.pr_error_status[("acme/widget", 2)] = 500

        def _post_pr_webhook(
            reconciler: Reconciler,
            *,
            pr_number: int,
            delivery_id: str,
        ) -> tuple[int, dict[str, Any]]:
            http_server = github_app_cli.create_webhook_http_server(
                reconciler, host="127.0.0.1", port=0
            )
            port = http_server.server_address[1]
            thread = threading.Thread(target=http_server.serve_forever, daemon=True)
            thread.start()
            try:
                payload = json.dumps(
                    {
                        "action": "synchronize",
                        "repository": {"id": 101, "full_name": "acme/widget"},
                        "pull_request": {"number": pr_number, "head": {"sha": SHA_A}},
                    }
                ).encode("utf-8")
                headers = {
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": delivery_id,
                    "X-Hub-Signature-256": compute_webhook_signature(
                        payload, WEBHOOK_HMAC_FIXTURE
                    ),
                }
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("POST", "/webhook", body=payload, headers=headers)
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()
            finally:
                http_server.shutdown()
                http_server.server_close()
                thread.join(timeout=5.0)

        def _build_reconciler(srv: FakeGitHubServer) -> Reconciler:
            cfg = _make_config(
                profile_name="active",
                repos=("acme/widget",),
                allow_actions_read=srv.allow_actions_read,
            )
            prov = InstallationTokenProvider(
                cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock
            )
            cli = GitHubAppClient(
                prov, transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep
            )
            return Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=srv.clock)

        rec_err = _build_reconciler(server_err)
        st_err, body_err = _post_pr_webhook(rec_err, pr_number=1, delivery_id="deliv-inline-err")
        self.assertEqual(st_err, 503)
        self.assertEqual(body_err["error"], "dispatch_failed")
        self.assertTrue(body_err["retryable"])
        self.assertEqual(len(rec_err.deduplicator), 0)

        # 2. Incomplete inline outcome ("head_moving") -> HTTP 503 + forget.
        server_move = FakeGitHubServer(profile_name="active")
        server_move.set_pr("acme/widget", 3, head_sha=SHA_A, labels=("builder:codex",))
        rec_move = _build_reconciler(server_move)
        move_counter = {"n": 0}
        orig_get = rec_move.client.get_pull_request

        def always_advancing_pr(repo: str, pr_number: int, *, use_etag: bool = False) -> Any:
            move_counter["n"] += 1
            next_sha = f"{move_counter['n']:040x}"
            server_move.set_pr(repo, pr_number, head_sha=next_sha, labels=("builder:codex",))
            return orig_get(repo, pr_number, use_etag=use_etag)

        rec_move.client.get_pull_request = always_advancing_pr  # type: ignore[method-assign]
        st_move, body_move = _post_pr_webhook(
            rec_move, pr_number=3, delivery_id="deliv-inline-moving"
        )
        self.assertEqual(st_move, 503)
        self.assertEqual(body_move["error"], "dispatch_failed")
        self.assertTrue(body_move["retryable"])
        self.assertEqual(len(rec_move.deduplicator), 0)

        # 3. Halted inline outcome ("halted" on live revocation) -> HTTP 503 + owner_action + forget.
        server_halt = FakeGitHubServer(profile_name="active")
        server_halt.set_pr("acme/widget", 4, head_sha=SHA_A, labels=("builder:codex",))
        server_halt.revoked = True
        rec_halt = _build_reconciler(server_halt)
        st_halt, body_halt = _post_pr_webhook(
            rec_halt, pr_number=4, delivery_id="deliv-inline-halted"
        )
        self.assertEqual(st_halt, 503)
        self.assertEqual(body_halt["status"], "halted")
        self.assertIsNotNone(body_halt["owner_action"])
        self.assertEqual(len(rec_halt.deduplicator), 0)

    def test_webhook_http_server_returns_503_and_forgets_delivery_on_transient_502_token_exchange(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 11, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        transient_502 = {"active": True}

        def flapping_502_auth_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            if transient_502["active"]:
                return _json_response(502, {"message": "Bad Gateway"})
            return server.auth_transport(method, url, headers, body, timeout)

        config = _make_config(
            profile_name="active", repos=("acme/widget",), allow_actions_read=True
        )
        provider = InstallationTokenProvider(
            config,
            transport=flapping_502_auth_transport,
            signer=_dummy_signer,
            clock=server.clock,
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0
        )
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = json.dumps(
                {
                    "action": "synchronize",
                    "repository": {"id": 101, "full_name": "acme/widget"},
                    "pull_request": {"number": 11, "head": {"sha": SHA_A}},
                }
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-token-502-1",
                "X-Hub-Signature-256": compute_webhook_signature(payload, WEBHOOK_HMAC_FIXTURE),
            }

            def _post_webhook() -> tuple[int, dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("POST", "/webhook", body=payload, headers=headers)
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            status1, body1 = _post_webhook()
            self.assertEqual(status1, 503)
            self.assertEqual(body1["error"], "auth_unavailable")
            self.assertTrue(body1["retryable"])
            self.assertFalse(provider.is_halted)
            self.assertEqual(len(reconciler.deduplicator), 0)

            transient_502["active"] = False
            status2, body2 = _post_webhook()
            self.assertEqual(status2, 200)
            self.assertEqual(body2["status"], "dispatched")
            self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_cli_build_config_from_env_defaults_actions_read_false_and_supports_opt_in(
        self,
    ) -> None:
        base_env = {
            github_app_cli.ENV_APP_ID: "123456",
            github_app_cli.ENV_INSTALLATION_ID: "789012",
            github_app_cli.ENV_PRIVATE_KEY: "dummy-pem",
            github_app_cli.ENV_REPO_ALLOWLIST: "acme/widget",
        }
        cfg_default = github_app_cli.build_config_from_env(env=base_env)
        self.assertFalse(cfg_default.allow_actions_read)

        cfg_env = github_app_cli.build_config_from_env(
            env={**base_env, github_app_cli.ENV_ACTIONS_READ: "1"}
        )
        self.assertTrue(cfg_env.allow_actions_read)

        cfg_flag = github_app_cli.build_config_from_env(env=base_env, allow_actions_read=True)
        self.assertTrue(cfg_flag.allow_actions_read)

    def test_cli_app_slug_wiring_validation_and_cross_restart_reconcile_once_idempotence(
        self,
    ) -> None:
        from contextlib import redirect_stderr

        base_env = {
            github_app_cli.ENV_APP_ID: "123456",
            github_app_cli.ENV_INSTALLATION_ID: "789012",
            github_app_cli.ENV_PRIVATE_KEY: "dummy-pem",
            github_app_cli.ENV_REPO_ALLOWLIST: "acme/widget",
            github_app_cli.ENV_WEBHOOK_SIGNING_KEY: WEBHOOK_HMAC_FIXTURE,
        }

        # 1. Env var and CLI flag both wire app_slug into GitHubAppConfig and client status creator.
        parser = github_app_cli.build_parser()
        args_env = parser.parse_args(["reconcile", "--once"])
        rec_env = github_app_cli._build_reconciler_from_args(
            args_env,
            env={**base_env, github_app_cli.ENV_APP_SLUG: "Code-Mower-Gate"},
        )
        self.assertEqual(rec_env.client.token_provider.config.app_slug, "code-mower-gate")
        self.assertEqual(rec_env.client.status_creator_login, "code-mower-gate[bot]")

        args_flag = parser.parse_args(["serve", "--app-slug", "my-custom-app"])
        rec_flag = github_app_cli._build_reconciler_from_args(
            args_flag,
            env={**base_env, github_app_cli.ENV_APP_SLUG: "ignored-env-slug"},
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
        )
        self.assertEqual(rec_flag.client.token_provider.config.app_slug, "my-custom-app")
        self.assertEqual(rec_flag.client.status_creator_login, "my-custom-app[bot]")

        # 2. Active profile REQUIRES --app-slug / CODE_MOWER_GITHUB_APP_SLUG (exit code 2 when
        #    omitted), while shadow profile leaves it optional; invalid slugs also exit code 2.
        for bad_argv, bad_env in (
            (["reconcile", "--once", "--profile", "active"], base_env),
            (["serve", "--profile", "active"], base_env),
            (["reconcile", "--once", "--app-slug", "bad slug"], base_env),
            (["reconcile", "--once", "--app-slug", "evil/app"], base_env),
            (["serve"], {**base_env, github_app_cli.ENV_APP_SLUG: "bad slug"}),
        ):
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = github_app_cli.main(bad_argv, env=bad_env)
            self.assertEqual(rc, 2)
            self.assertIn("error:", err_buf.getvalue().lower())

        # Shadow profile works without app_slug; active profile succeeds with app_slug.
        self.assertIsNone(github_app_cli.build_config_from_env(env=base_env).app_slug)
        active_cfg = github_app_cli.build_config_from_env(
            env=base_env, profile_name="active", app_slug="code-mower-gate"
        )
        self.assertEqual(active_cfg.app_slug, "code-mower-gate")

        # 3. Cross-restart scheduled reconcile --once with app_slug configured publishes ONCE on
        #    run 1 and skips unchanged (zero duplicate POSTs) on fresh-process run 2!
        server = FakeGitHubServer(
            profile_name="active",
            allow_actions_read=False,
            app_bot_login="code-mower-gate[bot]",
        )
        server.set_pr("acme/widget", 19, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 190,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )

        def _fresh_cron_reconciler() -> Reconciler:
            cfg = _make_config(
                profile_name="active",
                repos=("acme/widget",),
                app_slug="code-mower-gate",
            )
            prov = InstallationTokenProvider(
                cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
            )
            cli = GitHubAppClient(
                prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
            )
            return Reconciler(
                cli,
                webhook_secret=WEBHOOK_HMAC_FIXTURE,
                clock=server.clock,
                trusted_audit_app_slugs=("dedicated-reviewer-app",),
            )

        out1 = io.StringIO()
        with redirect_stdout(out1):
            rc1 = github_app_cli.main(
                ["reconcile", "--once", "--json"], reconciler=_fresh_cron_reconciler()
            )
        self.assertEqual(rc1, 0)
        self.assertEqual(
            json.loads(out1.getvalue())["repositories"][0]["pr_results"][0]["status"],
            "published",
        )
        self.assertEqual(len(server.posted_statuses), 1)

        out2 = io.StringIO()
        with redirect_stdout(out2):
            rc2 = github_app_cli.main(
                ["reconcile", "--once", "--json"], reconciler=_fresh_cron_reconciler()
            )
        self.assertEqual(rc2, 0)
        self.assertEqual(
            json.loads(out2.getvalue())["repositories"][0]["pr_results"][0]["status"],
            "skipped_unchanged",
        )
        self.assertEqual(len(server.posted_statuses), 1)

    def test_cli_resolve_serve_port_precedence_and_validation(self) -> None:
        from contextlib import redirect_stderr

        self.assertEqual(github_app_cli.resolve_serve_port(None, env={}), 8080)
        self.assertEqual(github_app_cli.resolve_serve_port(None, env={"PORT": "9090"}), 9090)
        self.assertEqual(
            github_app_cli.resolve_serve_port(
                None,
                env={"PORT": "9090", github_app_cli.ENV_PORT: "8443"},
            ),
            8443,
        )
        self.assertEqual(
            github_app_cli.resolve_serve_port(
                7070,
                env={"PORT": "9090", github_app_cli.ENV_PORT: "8443"},
            ),
            7070,
        )

        base_env = {
            github_app_cli.ENV_APP_ID: "123456",
            github_app_cli.ENV_INSTALLATION_ID: "789012",
            github_app_cli.ENV_PRIVATE_KEY: "dummy-pem",
            github_app_cli.ENV_REPO_ALLOWLIST: "acme/widget",
            github_app_cli.ENV_WEBHOOK_SIGNING_KEY: WEBHOOK_HMAC_FIXTURE,
        }
        for bad_argv, bad_env in (
            (["serve"], {**base_env, github_app_cli.ENV_PORT: "not-a-port"}),
            (["serve"], {**base_env, "PORT": "0"}),
            (["serve"], {**base_env, github_app_cli.ENV_PORT: "70000"}),
            (["serve", "--port", "0"], base_env),
        ):
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = github_app_cli.main(bad_argv, env=bad_env)
            self.assertEqual(rc, 2)
            self.assertIn("error:", err_buf.getvalue().lower())

    def test_cli_healthcheck_port_resolution_and_probe(self) -> None:
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 1. Explicit --port in PID 1 cmdline overrides env vars.
            cmdline_space = tmp_dir / "cmdline_space"
            cmdline_space.write_bytes(
                b"\x00".join(
                    [
                        b"python",
                        b"-m",
                        b"code_mower.github_app",
                        b"serve",
                        b"--host",
                        b"0.0.0.0",
                        b"--port",
                        b"9090",
                    ]
                )
                + b"\x00"
            )
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    env={"PORT": "9000", github_app_cli.ENV_PORT: "8443"},
                    proc_cmdline_path=cmdline_space,
                ),
                9090,
            )

            # 2. Repeated --port=value flags pick the last value (matching argparse).
            cmdline_eq = tmp_dir / "cmdline_eq"
            cmdline_eq.write_bytes(
                b"\x00".join(
                    [
                        b"python",
                        b"-m",
                        b"code_mower.github_app",
                        b"serve",
                        b"--port=8080",
                        b"--port=9191",
                    ]
                )
            )
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    env={"PORT": "9000"},
                    proc_cmdline_path=cmdline_eq,
                ),
                9191,
            )

            # 3. Explicit cli_port overrides PID 1 cmdline.
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    7777,
                    env={"PORT": "9000"},
                    proc_cmdline_path=cmdline_eq,
                ),
                7777,
            )

            # 4. Cmdline without --port falls back to CODE_MOWER_GITHUB_APP_PORT -> PORT -> 8080.
            cmdline_default = tmp_dir / "cmdline_default"
            cmdline_default.write_bytes(
                b"\x00".join(
                    [b"python", b"-m", b"code_mower.github_app", b"serve", b"--host", b"0.0.0.0"]
                )
            )
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    env={"PORT": "9000", github_app_cli.ENV_PORT: "8443"},
                    proc_cmdline_path=cmdline_default,
                ),
                8443,
            )
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    env={"PORT": "9000"},
                    proc_cmdline_path=cmdline_default,
                ),
                9000,
            )
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    env={},
                    proc_cmdline_path=tmp_dir / "missing_cmdline",
                ),
                8080,
            )

            # 5. Invalid --port in PID 1 cmdline raises ValueError cleanly.
            cmdline_bad = tmp_dir / "cmdline_bad"
            cmdline_bad.write_bytes(b"python\x00serve\x00--port\x0070000\x00")
            with self.assertRaises(ValueError):
                github_app_cli.resolve_healthcheck_port(env={}, proc_cmdline_path=cmdline_bad)

        # 6. End-to-end healthcheck CLI subcommand against loopback server (200 -> 0, 503 -> 1).
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 4, head_sha=SHA_A)
        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0
        )
        ephemeral_port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertEqual(
                github_app_cli.main(["healthcheck", "--port", str(ephemeral_port)], env={}),
                0,
            )
            provider.record_auth_failure(403, endpoint="/app/installations/789012/access_tokens")
            self.assertEqual(
                github_app_cli.main(["healthcheck", "--port", str(ephemeral_port)], env={}),
                1,
            )
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                self.assertEqual(
                    github_app_cli.main(["healthcheck", "--port", "0"], env={}),
                    1,
                )
            self.assertIn("error:", err_buf.getvalue().lower())
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_healthcheck_state_file_and_docker_init_proc_scan(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            state_file = tmp_dir / "gate-healthcheck.json"
            fake_proc = tmp_dir / "proc"
            fake_proc.mkdir()

            # 1. Runtime state file with live PID != 1 takes precedence over env and /proc!
            self.assertTrue(
                github_app_cli._write_healthcheck_state(state_file, pid=4242, port=9090)
            )
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    env={
                        "PORT": "8080",
                        github_app_cli.ENV_PORT: "8443",
                        github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(state_file),
                    },
                    proc_root=fake_proc,
                    pid_alive=lambda pid: pid == 4242,
                ),
                9090,
            )

            # 2. Stale/dead PID in runtime state file is ignored cleanly!
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    env={
                        "PORT": "8080",
                        github_app_cli.ENV_PORT: "8443",
                        github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(state_file),
                    },
                    proc_root=fake_proc,
                    pid_alive=lambda _pid: False,
                ),
                8443,
            )

            # 3. Cleanup ignores files owned by another PID and removes files owned by self PID.
            github_app_cli._cleanup_healthcheck_state(state_file, pid=9999)
            self.assertTrue(state_file.exists())
            github_app_cli._cleanup_healthcheck_state(state_file, pid=4242)
            self.assertFalse(state_file.exists())

            # 4. Docker --init + --read-only fallback: PID 1 is /sbin/docker-init,
            #    PID 5 is an unrelated `code-mower board serve --port 7777` (MUST be ignored!),
            #    PID 7 is `python -m code_mower.github_app serve --port 9090`, state file absent!
            self.assertFalse(
                github_app_cli._is_github_app_serve_cmdline(
                    ["code-mower", "board", "serve", "--port", "7777"]
                )
            )
            self.assertTrue(
                github_app_cli._is_github_app_serve_cmdline(
                    ["python", "-m", "code_mower.github_app", "serve", "--port", "9090"]
                )
            )
            self.assertTrue(
                github_app_cli._is_github_app_serve_cmdline(
                    ["code-mower", "github-app", "serve", "--port", "9090"]
                )
            )
            (fake_proc / "1").mkdir()
            (fake_proc / "1" / "cmdline").write_bytes(b"/sbin/docker-init\x00--\x00")
            (fake_proc / "5").mkdir()
            (fake_proc / "5" / "cmdline").write_bytes(
                b"\x00".join([b"code-mower", b"board", b"serve", b"--port", b"7777"]) + b"\x00"
            )
            (fake_proc / "7").mkdir()
            (fake_proc / "7" / "cmdline").write_bytes(
                b"\x00".join(
                    [
                        b"python",
                        b"-m",
                        b"code_mower.github_app",
                        b"serve",
                        b"--host",
                        b"0.0.0.0",
                        b"--port",
                        b"9090",
                    ]
                )
                + b"\x00"
            )
            self.assertEqual(
                github_app_cli.resolve_healthcheck_port(
                    env={
                        "PORT": "8080",
                        github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(tmp_dir / "missing.json"),
                    },
                    proc_root=fake_proc,
                ),
                9090,
            )

            # 5. End-to-end serve writes the state file with live PID + bound port and removes it on exit!
            server_model = FakeGitHubServer(profile_name="shadow")
            server_model.set_pr("acme/widget", 23, head_sha=SHA_A, labels=("builder:codex",))
            cfg = _make_config(profile_name="shadow", repos=("acme/widget",))
            prov = InstallationTokenProvider(
                cfg,
                transport=server_model.auth_transport,
                signer=_dummy_signer,
                clock=server_model.clock,
            )
            cli_obj = GitHubAppClient(
                prov,
                transport=server_model.api_transport,
                clock=server_model.clock,
                sleep=server_model.clock.sleep,
            )
            rec = Reconciler(cli_obj, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_model.clock)
            serve_state_path = tmp_dir / "serve-live-state.json"
            observed_state: dict[str, Any] = {}
            real_create = github_app_cli.create_webhook_http_server

            def create_and_capture(*args: Any, **kwargs: Any) -> Any:
                srv = real_create(*args, **kwargs)

                def stop_immediately() -> None:
                    observed_state["exists_while_serving"] = serve_state_path.exists()
                    if serve_state_path.exists():
                        observed_state["payload"] = json.loads(
                            serve_state_path.read_text(encoding="utf-8")
                        )
                    observed_state["resolved_port"] = github_app_cli.resolve_healthcheck_port(
                        env={
                            github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(serve_state_path),
                            "PORT": "8080",
                        },
                        proc_root=tmp_dir / "no_proc",
                    )
                    raise KeyboardInterrupt

                srv.serve_forever = stop_immediately  # type: ignore[method-assign]
                return srv

            # Bind on an available ephemeral port by picking one first via a temporary socket.
            import socket

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
                probe_sock.bind(("127.0.0.1", 0))
                free_port = probe_sock.getsockname()[1]

            with mock.patch.object(
                github_app_cli, "create_webhook_http_server", side_effect=create_and_capture
            ):
                rc = github_app_cli.main(
                    [
                        "serve",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(free_port),
                        "--webhook-secret",
                        WEBHOOK_HMAC_FIXTURE,
                    ],
                    env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(serve_state_path)},
                    reconciler=rec,
                )
            self.assertEqual(rc, 0)
            self.assertTrue(observed_state.get("exists_while_serving"))
            self.assertEqual(
                observed_state.get("payload"),
                {"host": "127.0.0.1", "pid": os.getpid(), "port": free_port},
            )
            self.assertEqual(observed_state.get("resolved_port"), free_port)
            self.assertFalse(serve_state_path.exists())

            # 6. Read-only container rootfs (docker run --read-only): tempfile.gettempdir() raises
            #    FileNotFoundError AND writing the fallback /tmp path raises OSError -> BOTH serve
            #    startup/shutdown AND resolve_healthcheck_port() MUST fall back cleanly to /proc!
            def _stop_ro_serve(*args: Any, **kwargs: Any) -> Any:
                srv = real_create(*args, **kwargs)
                srv.serve_forever = mock.Mock(side_effect=KeyboardInterrupt)  # type: ignore[method-assign]
                return srv

            with (
                mock.patch.object(
                    github_app_cli.tempfile,
                    "gettempdir",
                    side_effect=FileNotFoundError("No usable temporary directory found"),
                ),
                mock.patch.object(
                    github_app_cli.tempfile,
                    "NamedTemporaryFile",
                    side_effect=OSError("Read-only file system"),
                ),
                mock.patch.object(
                    github_app_cli,
                    "create_webhook_http_server",
                    side_effect=_stop_ro_serve,
                ),
            ):
                fallback_path = github_app_cli.resolve_healthcheck_state_path(env={})
                self.assertEqual(fallback_path.parent, Path("/tmp"))
                self.assertTrue(
                    fallback_path.name.startswith(
                        f"{github_app_cli.DEFAULT_HEALTHCHECK_STATE_PREFIX}-"
                    )
                )
                self.assertEqual(fallback_path.suffix, ".json")
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_port(env={}, proc_root=fake_proc),
                    9090,
                )
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock2:
                    probe_sock2.bind(("127.0.0.1", 0))
                    ro_port = probe_sock2.getsockname()[1]
                rc_ro = github_app_cli.main(
                    [
                        "serve",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(ro_port),
                        "--webhook-secret",
                        WEBHOOK_HMAC_FIXTURE,
                    ],
                    env={},
                    reconciler=rec,
                )
                self.assertEqual(rc_ro, 0)

            # 7. Multi-instance shared-host isolation: two concurrent instances sharing the same
            #    tempdir get distinct namespaced state files, each resolves its own port, and when
            #    instance A stops, instance A does NOT fall back to sibling instance B!
            shared_tmp = tmp_dir / "shared_tmp"
            shared_tmp.mkdir()
            multi_proc = tmp_dir / "multi_proc"
            multi_proc.mkdir()
            env_a = {
                github_app_cli.ENV_APP_ID: "111",
                github_app_cli.ENV_INSTALLATION_ID: "1001",
                "PORT": "8081",
            }
            env_b = {
                github_app_cli.ENV_APP_ID: "222",
                github_app_cli.ENV_INSTALLATION_ID: "2002",
                "PORT": "8082",
            }
            with mock.patch.object(
                github_app_cli.tempfile, "gettempdir", return_value=str(shared_tmp)
            ):
                path_a = github_app_cli.resolve_healthcheck_state_path(env=env_a, pid=101)
                path_b = github_app_cli.resolve_healthcheck_state_path(env=env_b, pid=202)
                self.assertNotEqual(path_a, path_b)

                self.assertTrue(github_app_cli._write_healthcheck_state(path_a, pid=101, port=9081))
                self.assertTrue(github_app_cli._write_healthcheck_state(path_b, pid=202, port=9082))

                # Populate multi_proc with both sibling processes (including /proc/<pid>/environ).
                for pid_num, inst_env, bound_p in ((101, env_a, 9081), (202, env_b, 9082)):
                    pdir = multi_proc / str(pid_num)
                    pdir.mkdir()
                    (pdir / "cmdline").write_bytes(
                        b"\x00".join(
                            [
                                b"python",
                                b"-m",
                                b"code_mower.github_app",
                                b"serve",
                                b"--port",
                                str(bound_p).encode("ascii"),
                            ]
                        )
                    )
                    (pdir / "environ").write_bytes(
                        b"\x00".join(f"{k}={v}".encode("utf-8") for k, v in inst_env.items())
                    )

                live_pids = {101, 202}
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_port(
                        env=env_a,
                        proc_root=multi_proc,
                        pid_alive=lambda pid: pid in live_pids,
                    ),
                    9081,
                )
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_port(
                        env=env_b,
                        proc_root=multi_proc,
                        pid_alive=lambda pid: pid in live_pids,
                    ),
                    9082,
                )

                # Stop instance A (state cleaned up + PID 101 gone from /proc) while instance B
                # stays alive: instance A MUST fall back to its own configured PORT=8081, NEVER B's 9082!
                github_app_cli._cleanup_healthcheck_state(path_a, pid=101)
                shutil.rmtree(multi_proc / "101")
                live_pids.remove(101)
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_port(
                        env=env_a,
                        proc_root=multi_proc,
                        pid_alive=lambda pid: pid in live_pids,
                    ),
                    8081,
                )
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_port(
                        env=env_b,
                        proc_root=multi_proc,
                        pid_alive=lambda pid: pid in live_pids,
                    ),
                    9082,
                )

                # 8. Two concurrent CLI-configured instances with IDENTICAL env and different --port
                #    args write distinct per-PID state files (never overwriting each other!), default
                #    resolve_healthcheck_port() fails closed on ambiguity, and explicit --port or
                #    CODE_MOWER_GATE_HEALTHCHECK_STATE_PATH resolves cleanly!
                same_env = {github_app_cli.ENV_APP_ID: "333", "PORT": "8080"}
                path_cli_1 = github_app_cli.resolve_healthcheck_state_path(env=same_env, pid=501)
                path_cli_2 = github_app_cli.resolve_healthcheck_state_path(env=same_env, pid=502)
                self.assertNotEqual(path_cli_1, path_cli_2)
                self.assertTrue(
                    github_app_cli._write_healthcheck_state(path_cli_1, pid=501, port=9091)
                )
                self.assertTrue(
                    github_app_cli._write_healthcheck_state(path_cli_2, pid=502, port=9092)
                )
                # Neither overwrote the other!
                self.assertEqual(json.loads(path_cli_1.read_text(encoding="utf-8"))["port"], 9091)
                self.assertEqual(json.loads(path_cli_2.read_text(encoding="utf-8"))["port"], 9092)

                with self.assertRaises(ValueError):
                    github_app_cli.resolve_healthcheck_port(
                        env=same_env,
                        proc_root=tmp_dir / "no_proc",
                        pid_alive=lambda pid: pid in {501, 502},
                    )
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_port(
                        9091,
                        env=same_env,
                        proc_root=tmp_dir / "no_proc",
                        pid_alive=lambda pid: pid in {501, 502},
                    ),
                    9091,
                )
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_port(
                        env={
                            **same_env,
                            github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(path_cli_2),
                        },
                        proc_root=tmp_dir / "no_proc",
                        pid_alive=lambda pid: pid in {501, 502},
                    ),
                    9092,
                )

                # Ambiguity guard in /proc without readable environ when two serve PIDs exist:
                ambig_proc = tmp_dir / "ambig_proc"
                ambig_proc.mkdir()
                for pid_num, bound_p in ((301, 9181), (302, 9182)):
                    pdir = ambig_proc / str(pid_num)
                    pdir.mkdir()
                    (pdir / "cmdline").write_bytes(
                        b"\x00".join(
                            [b"python", b"-m", b"code_mower.github_app", b"serve", b"--port", str(bound_p).encode("ascii")]
                        )
                    )
                with self.assertRaises(ValueError):
                    github_app_cli.resolve_healthcheck_port(
                        env=env_a,
                        state_path=tmp_dir / "absent_state.json",
                        proc_root=ambig_proc,
                    )

            # 9. Checkpoint load() expands ~ consistently with save().
            fake_home = tmp_dir / "fake_home"
            fake_home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                tilde_path = Path("~/github-app-ckpt.json")
                ckpt_save = ReconciliationCheckpoint(
                    etags={"/repos/acme/widget/pulls": 'W/"tilde1"'},
                    path=tilde_path,
                )
                ckpt_save.save()
                self.assertTrue((fake_home / "github-app-ckpt.json").is_file())
                ckpt_loaded = ReconciliationCheckpoint.load(tilde_path)
                self.assertEqual(ckpt_loaded.path, fake_home / "github-app-ckpt.json")
                self.assertEqual(ckpt_loaded.etags, {"/repos/acme/widget/pulls": 'W/"tilde1"'})

    def test_cli_parses_and_wires_trusted_reviewer_identities_and_owner_logins(self) -> None:
        from contextlib import redirect_stderr

        base_env = {
            github_app_cli.ENV_APP_ID: "123456",
            github_app_cli.ENV_INSTALLATION_ID: "789012",
            github_app_cli.ENV_PRIVATE_KEY: "dummy-pem",
            github_app_cli.ENV_REPO_ALLOWLIST: "acme/widget",
            github_app_cli.ENV_WEBHOOK_SIGNING_KEY: WEBHOOK_HMAC_FIXTURE,
        }

        # 1. Env var parsing normalizes and wires directly into Reconciler!
        env_with_identities = {
            **base_env,
            github_app_cli.ENV_TRUSTED_AUDIT_APP_SLUGS: " Reviewer-App-A , reviewer-app-b ",
            github_app_cli.ENV_TRUSTED_AUDIT_CREATORS: "Reviewer-Bot[bot],other-bot[bot]",
            github_app_cli.ENV_OWNER_LOGINS: "OwnerOne, OwnerTwo",
        }
        parser = github_app_cli.build_parser()
        args_env = parser.parse_args(["reconcile", "--once"])
        rec_env = github_app_cli._build_reconciler_from_args(args_env, env=env_with_identities)
        self.assertEqual(rec_env.trusted_audit_app_slugs, ("reviewer-app-a", "reviewer-app-b"))
        self.assertEqual(rec_env.trusted_audit_creators, ("other-bot[bot]", "reviewer-bot[bot]"))
        self.assertEqual(rec_env.owner_logins, ("ownerone", "ownertwo"))

        # 2. Repeated + comma-separated CLI flags override env vars and wire into evaluator!
        args_cli = parser.parse_args(
            [
                "reconcile",
                "--once",
                "--trusted-audit-app-slug",
                "cli-app-1",
                "--trusted-audit-app-slug",
                "cli-app-2,cli-app-1",
                "--trusted-audit-creator",
                "cli-bot[bot]",
                "--owner-login",
                "CliOwner",
            ]
        )
        rec_cli = github_app_cli._build_reconciler_from_args(args_cli, env=env_with_identities)
        self.assertEqual(rec_cli.trusted_audit_app_slugs, ("cli-app-1", "cli-app-2"))
        self.assertEqual(rec_cli.trusted_audit_creators, ("cli-bot[bot]",))
        self.assertEqual(rec_cli.owner_logins, ("cliowner",))

        # Bound evaluator actually accepts cli-app-1 check runs!
        snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=73,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/cli-wire",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 730,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "cli-app-1"},
                },
            ),
        )
        self.assertEqual(rec_cli._evaluator(snap).state, "success")

        # 3. Forbidden github-actions / github-actions[bot] rejected at CLI startup (exit code 2)!
        for bad_argv, bad_env in (
            (["reconcile", "--once", "--trusted-audit-app-slug", "github-actions"], base_env),
            (
                ["reconcile", "--once", "--trusted-audit-creator", "github-actions[bot]"],
                base_env,
            ),
            (
                ["reconcile", "--once"],
                {**base_env, github_app_cli.ENV_TRUSTED_AUDIT_APP_SLUGS: "github-actions"},
            ),
            (
                ["serve", "--trusted-audit-creator", "GitHub-Actions[bot]"],
                base_env,
            ),
        ):
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = github_app_cli.main(bad_argv, env=bad_env)
            self.assertEqual(rc, 2)
            self.assertIn("forbidden", err_buf.getvalue().lower())

    def test_cli_handles_invalid_poll_interval_and_callback_url_with_exit_code_2(self) -> None:
        from contextlib import redirect_stderr

        base_env = {
            github_app_cli.ENV_APP_ID: "123456",
            github_app_cli.ENV_INSTALLATION_ID: "789012",
            github_app_cli.ENV_PRIVATE_KEY: "dummy-pem",
            github_app_cli.ENV_REPO_ALLOWLIST: "acme/widget",
            github_app_cli.ENV_WEBHOOK_SIGNING_KEY: WEBHOOK_HMAC_FIXTURE,
        }

        # 1. Empty / non-numeric CODE_MOWER_GITHUB_APP_POLL_INTERVAL_SECONDS -> exit code 2!
        for bad_interval in ("", "   ", "not-a-number", "12.5"):
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = github_app_cli.main(
                    ["serve"],
                    env={**base_env, github_app_cli.ENV_POLL_INTERVAL: bad_interval},
                )
            self.assertEqual(rc, 2)
            self.assertIn("error:", err_buf.getvalue().lower())

        # 2. Malformed / non-HTTPS callback URL in both reconcile and serve -> exit code 2!
        for bad_argv, bad_env in (
            (["reconcile", "--once", "--callback-url", "http://insecure.example.com/hook"], base_env),
            (
                ["reconcile", "--once"],
                {**base_env, github_app_cli.ENV_CALLBACK_URL: "ftp://invalid.example.com/hook"},
            ),
            (["serve", "--callback-url", "http://insecure.example.com/hook"], base_env),
        ):
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = github_app_cli.main(bad_argv, env=bad_env)
            self.assertEqual(rc, 2)
            self.assertIn("error:", err_buf.getvalue().lower())

    def test_healthcheck_aligns_with_configured_bind_host_ipv4_wildcard_and_ipv6(self) -> None:
        import socket
        from contextlib import redirect_stderr
        from unittest import mock

        # 1. Wildcard and IPv6 host normalization + URL formatting.
        self.assertEqual(github_app_cli.normalize_healthcheck_host("0.0.0.0"), "127.0.0.1")
        self.assertEqual(github_app_cli.normalize_healthcheck_host(""), "127.0.0.1")
        self.assertEqual(github_app_cli.normalize_healthcheck_host("::"), "::1")
        self.assertEqual(github_app_cli.normalize_healthcheck_host("[::]"), "::1")
        self.assertEqual(github_app_cli.normalize_healthcheck_host("fd00::1"), "fd00::1")
        self.assertEqual(github_app_cli.normalize_healthcheck_host("[fd00::1]"), "fd00::1")
        self.assertEqual(github_app_cli.normalize_healthcheck_host("127.0.0.2"), "127.0.0.2")
        self.assertEqual(github_app_cli.normalize_healthcheck_host("10.0.0.5"), "10.0.0.5")

        self.assertEqual(
            github_app_cli.format_healthcheck_url("0.0.0.0", 9090),
            "http://127.0.0.1:9090/healthz",
        )
        self.assertEqual(
            github_app_cli.format_healthcheck_url("", 9090),
            "http://127.0.0.1:9090/healthz",
        )
        self.assertEqual(
            github_app_cli.format_healthcheck_url("::", 9090),
            "http://[::1]:9090/healthz",
        )
        self.assertEqual(
            github_app_cli.format_healthcheck_url("fd00::1", 9090),
            "http://[fd00::1]:9090/healthz",
        )
        self.assertEqual(
            github_app_cli.format_healthcheck_url("10.0.0.5", 9090),
            "http://10.0.0.5:9090/healthz",
        )
        self.assertEqual(
            github_app_cli.format_healthcheck_url("127.0.0.2", 9090),
            "http://127.0.0.2:9090/healthz",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 2. Per-PID state file resolution for specific IPv4, wildcard IPv4, IPv6 wildcard,
            #    and explicit IPv6 hosts.
            for idx, (bound_host, expected_host, expected_url) in enumerate(
                (
                    ("127.0.0.2", "127.0.0.2", "http://127.0.0.2:9090/healthz"),
                    ("0.0.0.0", "127.0.0.1", "http://127.0.0.1:9090/healthz"),
                    ("", "127.0.0.1", "http://127.0.0.1:9090/healthz"),
                    ("::", "::1", "http://[::1]:9090/healthz"),
                    ("fd00::1", "fd00::1", "http://[fd00::1]:9090/healthz"),
                    ("10.0.0.5", "10.0.0.5", "http://10.0.0.5:9090/healthz"),
                )
            ):
                state_file = tmp_dir / f"state-{idx}.json"
                self.assertTrue(
                    github_app_cli._write_healthcheck_state(
                        state_file, pid=7000 + idx, host=bound_host, port=9090
                    )
                )
                target = github_app_cli.resolve_healthcheck_target(
                    env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(state_file)},
                    proc_root=tmp_dir / "missing_proc",
                    pid_alive=lambda pid, expected_pid=7000 + idx: pid == expected_pid,
                )
                self.assertEqual(target, (expected_host, 9090))
                self.assertEqual(
                    github_app_cli.format_healthcheck_url(*target),
                    expected_url,
                )

            # 3. /proc fallback scanning parses --host / --host=<val> alongside --port for
            #    specific IPv4, wildcard IPv4 (0.0.0.0 and empty ""), IPv6 wildcard (::), and
            #    explicit IPv6 (fd00::1).
            proc_cases = (
                (
                    [b"python", b"-m", b"code_mower.github_app", b"serve", b"--host", b"127.0.0.2", b"--port", b"9090"],
                    {},
                    ("127.0.0.2", 9090),
                    "http://127.0.0.2:9090/healthz",
                ),
                (
                    [b"python", b"-m", b"code_mower.github_app", b"serve", b"--host=0.0.0.0", b"--port=9090"],
                    {},
                    ("127.0.0.1", 9090),
                    "http://127.0.0.1:9090/healthz",
                ),
                (
                    [b"python", b"-m", b"code_mower.github_app", b"serve", b"--host", b"", b"--port", b"9090"],
                    {},
                    ("127.0.0.1", 9090),
                    "http://127.0.0.1:9090/healthz",
                ),
                (
                    [b"python", b"-m", b"code_mower.github_app", b"serve", b"--host", b"::", b"--port", b"9090"],
                    {},
                    ("::1", 9090),
                    "http://[::1]:9090/healthz",
                ),
                (
                    [b"python", b"-m", b"code_mower.github_app", b"serve", b"--host=fd00::1", b"--port=9090"],
                    {},
                    ("fd00::1", 9090),
                    "http://[fd00::1]:9090/healthz",
                ),
                (
                    [b"python", b"-m", b"code_mower.github_app", b"serve", b"--host=127.0.0.2"],
                    {"PORT": "9123"},
                    ("127.0.0.2", 9123),
                    "http://127.0.0.2:9123/healthz",
                ),
                (
                    [b"python", b"-m", b"code_mower.github_app", b"serve", b"--port=9090"],
                    {github_app_cli.ENV_HOST: "10.0.0.5"},
                    ("10.0.0.5", 9090),
                    "http://10.0.0.5:9090/healthz",
                ),
            )
            for idx, (argv_bytes, case_env, expected_target, expected_url) in enumerate(proc_cases):
                proc_dir = tmp_dir / f"proc-{idx}"
                (proc_dir / "42").mkdir(parents=True)
                (proc_dir / "42" / "cmdline").write_bytes(b"\x00".join(argv_bytes) + b"\x00")
                resolved = github_app_cli.resolve_healthcheck_target(
                    env={
                        **case_env,
                        github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(tmp_dir / "absent.json"),
                    },
                    proc_root=proc_dir,
                )
                self.assertEqual(resolved, expected_target)
                self.assertEqual(github_app_cli.format_healthcheck_url(*resolved), expected_url)

            # 4. Env var CODE_MOWER_GITHUB_APP_HOST fallback and CLI --host override precedence.
            self.assertEqual(
                github_app_cli.resolve_healthcheck_target(
                    env={
                        github_app_cli.ENV_HOST: "127.0.0.2",
                        github_app_cli.ENV_PORT: "9090",
                        github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(tmp_dir / "absent.json"),
                    },
                    proc_root=tmp_dir / "missing_proc",
                ),
                ("127.0.0.2", 9090),
            )
            self.assertEqual(
                github_app_cli.resolve_healthcheck_target(
                    cli_host="10.0.0.9",
                    cli_port=9091,
                    env={github_app_cli.ENV_HOST: "127.0.0.2", github_app_cli.ENV_PORT: "9090"},
                    proc_root=tmp_dir / "missing_proc",
                ),
                ("10.0.0.9", 9091),
            )

            # 5. End-to-end serve --host 127.0.0.2 --port 9090 stores bound host in per-PID state
            #    and healthcheck resolves + probes that exact host (not hardcoded 127.0.0.1).
            server_model = FakeGitHubServer(profile_name="shadow")
            server_model.set_pr("acme/widget", 25, head_sha=SHA_A, labels=("builder:codex",))
            cfg = _make_config(profile_name="shadow", repos=("acme/widget",))
            prov = InstallationTokenProvider(
                cfg,
                transport=server_model.auth_transport,
                signer=_dummy_signer,
                clock=server_model.clock,
            )
            cli_obj = GitHubAppClient(
                prov,
                transport=server_model.api_transport,
                clock=server_model.clock,
                sleep=server_model.clock.sleep,
            )
            rec = Reconciler(cli_obj, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_model.clock)
            serve_state_path = tmp_dir / "serve-host-state.json"
            observed: dict[str, Any] = {}

            class _FakeBoundServer:
                def __init__(self, host: str, port: int) -> None:
                    self.server_address = (host, port)

                def serve_forever(self) -> None:
                    observed["payload"] = json.loads(serve_state_path.read_text(encoding="utf-8"))
                    observed["target"] = github_app_cli.resolve_healthcheck_target(
                        env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(serve_state_path)},
                        proc_root=tmp_dir / "missing_proc",
                    )
                    with mock.patch.object(
                        github_app_cli, "run_healthcheck_probe", return_value=True
                    ) as probe_mock:
                        observed["hc_rc"] = github_app_cli.main(
                            ["healthcheck"],
                            env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(serve_state_path)},
                        )
                        observed["probe_kwargs"] = probe_mock.call_args.kwargs
                    raise KeyboardInterrupt

                def server_close(self) -> None:
                    return

            def _fake_create_server(_rec: Any, *, host: str, port: int, **_kw: Any) -> Any:
                observed["bind_args"] = (host, port)
                return _FakeBoundServer(host, port)

            with mock.patch.object(
                github_app_cli, "create_webhook_http_server", side_effect=_fake_create_server
            ):
                rc = github_app_cli.main(
                    [
                        "serve",
                        "--host",
                        "127.0.0.2",
                        "--port",
                        "9090",
                        "--webhook-secret",
                        WEBHOOK_HMAC_FIXTURE,
                    ],
                    env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(serve_state_path)},
                    reconciler=rec,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(observed["bind_args"], ("127.0.0.2", 9090))
            self.assertEqual(
                observed["payload"],
                {"host": "127.0.0.2", "pid": os.getpid(), "port": 9090},
            )
            self.assertEqual(observed["target"], ("127.0.0.2", 9090))
            self.assertEqual(observed["hc_rc"], 0)
            self.assertEqual(observed["probe_kwargs"]["host"], "127.0.0.2")
            self.assertEqual(observed["probe_kwargs"]["port"], 9090)
            self.assertFalse(serve_state_path.exists())

            # 6. Multi-instance disambiguation by --host and --port on shared env.
            shared_tmp = tmp_dir / "shared_host_tmp"
            shared_tmp.mkdir()
            same_env = {github_app_cli.ENV_APP_ID: "444"}
            with mock.patch.object(
                github_app_cli.tempfile, "gettempdir", return_value=str(shared_tmp)
            ):
                p1 = github_app_cli.resolve_healthcheck_state_path(env=same_env, pid=601)
                p2 = github_app_cli.resolve_healthcheck_state_path(env=same_env, pid=602)
                self.assertTrue(
                    github_app_cli._write_healthcheck_state(p1, pid=601, host="127.0.0.2", port=9091)
                )
                self.assertTrue(
                    github_app_cli._write_healthcheck_state(p2, pid=602, host="127.0.0.3", port=9092)
                )
                with self.assertRaises(ValueError):
                    github_app_cli.resolve_healthcheck_target(
                        env=same_env,
                        proc_root=tmp_dir / "missing_proc",
                        pid_alive=lambda pid: pid in {601, 602},
                    )
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_target(
                        cli_host="127.0.0.2",
                        env=same_env,
                        proc_root=tmp_dir / "missing_proc",
                        pid_alive=lambda pid: pid in {601, 602},
                    ),
                    ("127.0.0.2", 9091),
                )
                self.assertEqual(
                    github_app_cli.resolve_healthcheck_target(
                        cli_port=9092,
                        env=same_env,
                        proc_root=tmp_dir / "missing_proc",
                        pid_alive=lambda pid: pid in {601, 602},
                    ),
                    ("127.0.0.3", 9092),
                )

            # 7. Real IPv6 loopback bind + probe if IPv6 loopback is supported on this runner.
            if socket.has_ipv6:
                try:
                    v6_server = github_app_cli.create_webhook_http_server(
                        rec, host="::1", port=0
                    )
                except OSError:
                    v6_server = None
                if v6_server is not None:
                    v6_port = int(v6_server.server_address[1])
                    v6_thread = threading.Thread(target=v6_server.serve_forever, daemon=True)
                    v6_thread.start()
                    try:
                        v6_state = tmp_dir / "v6-state.json"
                        self.assertTrue(
                            github_app_cli._write_healthcheck_state(
                                v6_state, pid=os.getpid(), host="::", port=v6_port
                            )
                        )
                        self.assertEqual(
                            github_app_cli.main(
                                ["healthcheck"],
                                env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(v6_state)},
                            ),
                            0,
                        )
                    finally:
                        v6_server.shutdown()
                        v6_server.server_close()
                        v6_thread.join(timeout=5.0)

            # 8. Malformed --host fails closed with exit code 1.
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                self.assertEqual(
                    github_app_cli.main(
                        ["healthcheck", "--host", "bad host/evil", "--port", "8080"],
                        env={},
                    ),
                    1,
                )
            self.assertIn("error:", err_buf.getvalue().lower())

    def test_serve_sigterm_graceful_shutdown_and_dockerfile_host_env(self) -> None:
        import signal
        import socket
        from unittest import mock

        # 1. Dockerfile default CMD does not hardcode --host so CODE_MOWER_GITHUB_APP_HOST works.
        dockerfile = (ROOT / "docker/gate.Dockerfile").read_text(encoding="utf-8")
        self.assertIn('CMD ["serve"]', dockerfile)
        self.assertNotIn("--host", dockerfile.splitlines()[-1])

        # 2. Real serve() installs SIGTERM handler, triggers server.shutdown() off-thread on
        #    SIGTERM, stops polling, cleans up the per-PID healthcheck state file, restores the
        #    previous SIGTERM handler, and exits 0.
        sigterm = getattr(signal, "SIGTERM", None)
        if sigterm is None:
            self.skipTest("SIGTERM not available on this platform")

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "sigterm-state.json"
            server_model = FakeGitHubServer(profile_name="shadow")
            server_model.set_pr("acme/widget", 26, head_sha=SHA_A, labels=("builder:codex",))
            cfg = _make_config(profile_name="shadow", repos=("acme/widget",))
            prov = InstallationTokenProvider(
                cfg,
                transport=server_model.auth_transport,
                signer=_dummy_signer,
                clock=server_model.clock,
            )
            cli_obj = GitHubAppClient(
                prov,
                transport=server_model.api_transport,
                clock=server_model.clock,
                sleep=server_model.clock.sleep,
            )
            rec = Reconciler(cli_obj, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_model.clock)

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
                probe_sock.bind(("127.0.0.1", 0))
                free_port = probe_sock.getsockname()[1]

            prev_handler = signal.getsignal(sigterm)
            observed: dict[str, Any] = {}
            real_create = github_app_cli.create_webhook_http_server

            def _create_and_trigger_sigterm(*args: Any, **kwargs: Any) -> Any:
                srv = real_create(*args, **kwargs)
                orig_serve_forever = srv.serve_forever
                orig_shutdown = srv.shutdown

                def _tracked_shutdown() -> None:
                    observed["shutdown_thread"] = threading.current_thread().name
                    observed["shutdown_off_main_thread"] = (
                        threading.current_thread() is not threading.main_thread()
                    )
                    orig_shutdown()

                def _serve_then_sigterm(*s_args: Any, **s_kwargs: Any) -> None:
                    def _send_sigterm() -> None:
                        deadline = time.monotonic() + 5.0
                        while not state_file.exists() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        observed["state_existed_before_sigterm"] = state_file.exists()
                        observed["registered_handler"] = signal.getsignal(sigterm)
                        os.kill(os.getpid(), sigterm)

                    threading.Thread(target=_send_sigterm, daemon=True).start()
                    orig_serve_forever(*s_args, **s_kwargs)

                srv.shutdown = _tracked_shutdown  # type: ignore[method-assign]
                srv.serve_forever = _serve_then_sigterm  # type: ignore[method-assign]
                return srv

            with mock.patch.object(
                github_app_cli,
                "create_webhook_http_server",
                side_effect=_create_and_trigger_sigterm,
            ):
                rc = github_app_cli.main(
                    ["serve", "--webhook-secret", WEBHOOK_HMAC_FIXTURE],
                    env={
                        github_app_cli.ENV_HOST: "127.0.0.1",
                        github_app_cli.ENV_PORT: str(free_port),
                        github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(state_file),
                    },
                    reconciler=rec,
                )

            self.assertEqual(rc, 0)
            self.assertTrue(observed.get("state_existed_before_sigterm"))
            self.assertTrue(observed.get("shutdown_off_main_thread"))
            self.assertNotEqual(observed.get("registered_handler"), prev_handler)
            self.assertEqual(signal.getsignal(sigterm), prev_handler)
            self.assertFalse(state_file.exists())

    def test_healthcheck_preserves_scoped_ipv6_link_local_scope_id(self) -> None:
        from unittest import mock

        # 1. RFC 6874 URL escaping & bracketed/raw scoped IPv6 normalization.
        self.assertEqual(github_app_cli.normalize_healthcheck_host("fe80::1%eth0"), "fe80::1%eth0")
        self.assertEqual(
            github_app_cli.normalize_healthcheck_host("[fe80::1%25eth0]"),
            "fe80::1%eth0",
        )
        self.assertEqual(
            github_app_cli.format_healthcheck_url("fe80::1%eth0", 9090),
            "http://[fe80::1%25eth0]:9090/healthz",
        )
        self.assertEqual(
            github_app_cli.format_healthcheck_url("fe80::1%4", 9090),
            "http://[fe80::1%254]:9090/healthz",
        )
        with self.assertRaises(ValueError):
            github_app_cli.normalize_healthcheck_host("fe80::1%")

        # 2. _format_bound_host preserves 4-tuple scope_id via if_indextoname or numeric fallback.
        with mock.patch.object(github_app_cli.socket, "if_indextoname", return_value="eth0"):
            self.assertEqual(
                github_app_cli._format_bound_host(("fe80::1", 9090, 0, 4)),
                "fe80::1%eth0",
            )
        with mock.patch.object(
            github_app_cli.socket, "if_indextoname", side_effect=OSError("no such interface")
        ):
            self.assertEqual(
                github_app_cli._format_bound_host(("fe80::1", 9090, 0, 4)),
                "fe80::1%4",
            )
        # Non-scoped IPv6 (scope_id == 0) remains bare without a '%' suffix.
        self.assertEqual(github_app_cli._format_bound_host(("::1", 9090, 0, 0)), "::1")

        # 3. End-to-end serve() with 4-tuple ("fe80::1", 9090, 0, 4) records scoped host in
        #    state file and healthcheck resolves & probes that exact scoped IPv6 address.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            state_file = tmp_dir / "scoped-v6-state.json"
            server_model = FakeGitHubServer(profile_name="shadow")
            server_model.set_pr("acme/widget", 27, head_sha=SHA_A, labels=("builder:codex",))
            cfg = _make_config(profile_name="shadow", repos=("acme/widget",))
            prov = InstallationTokenProvider(
                cfg,
                transport=server_model.auth_transport,
                signer=_dummy_signer,
                clock=server_model.clock,
            )
            cli_obj = GitHubAppClient(
                prov,
                transport=server_model.api_transport,
                clock=server_model.clock,
                sleep=server_model.clock.sleep,
            )
            rec = Reconciler(cli_obj, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_model.clock)
            observed: dict[str, Any] = {}

            class _FakeScopedV6Server:
                def __init__(self) -> None:
                    self.server_address = ("fe80::1", 9090, 0, 4)

                def serve_forever(self) -> None:
                    observed["payload"] = json.loads(state_file.read_text(encoding="utf-8"))
                    observed["target"] = github_app_cli.resolve_healthcheck_target(
                        env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(state_file)},
                        proc_root=tmp_dir / "missing_proc",
                    )
                    with mock.patch.object(
                        github_app_cli, "run_healthcheck_probe", return_value=True
                    ) as probe_mock:
                        observed["hc_rc"] = github_app_cli.main(
                            ["healthcheck"],
                            env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(state_file)},
                        )
                        observed["probe_kwargs"] = probe_mock.call_args.kwargs
                    raise KeyboardInterrupt

                def server_close(self) -> None:
                    return

            with (
                mock.patch.object(
                    github_app_cli.socket,
                    "if_indextoname",
                    side_effect=OSError("no such interface"),
                ),
                mock.patch.object(
                    github_app_cli,
                    "create_webhook_http_server",
                    return_value=_FakeScopedV6Server(),
                ),
            ):
                rc = github_app_cli.main(
                    [
                        "serve",
                        "--host",
                        "fe80::1%4",
                        "--port",
                        "9090",
                        "--webhook-secret",
                        WEBHOOK_HMAC_FIXTURE,
                    ],
                    env={github_app_cli.ENV_HEALTHCHECK_STATE_PATH: str(state_file)},
                    reconciler=rec,
                )

            self.assertEqual(rc, 0)
            self.assertEqual(
                observed["payload"],
                {"host": "fe80::1%4", "pid": os.getpid(), "port": 9090},
            )
            self.assertEqual(observed["target"], ("fe80::1%4", 9090))
            self.assertEqual(
                github_app_cli.format_healthcheck_url(*observed["target"]),
                "http://[fe80::1%254]:9090/healthz",
            )
            self.assertEqual(observed["hc_rc"], 0)
            self.assertEqual(observed["probe_kwargs"]["host"], "fe80::1%4")
            self.assertEqual(observed["probe_kwargs"]["port"], 9090)
            self.assertFalse(state_file.exists())

    def test_livez_readyz_per_repo_isolation_and_boot_retry_backoff(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/ok-repo", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/bad-repo", 2, head_sha=SHA_B, labels=("builder:codex",))
        server.repo_list_error_status["acme/bad-repo"] = 502
        cfg = _make_config(profile_name="shadow", repos=("acme/ok-repo", "acme/bad-repo"))
        prov = InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep)
        rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        poll_status = github_app_cli.BackgroundPollStatus(clock=server.clock)
        http_server = github_app_cli.create_webhook_http_server(rec, host="127.0.0.1", port=0, poll_status=poll_status)
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            def _get(path: str) -> tuple[int, dict[str, Any]]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", path)
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            self.assertEqual(_get("/livez")[0], 200)
            self.assertEqual(github_app_cli.main(["healthcheck", "--port", str(port)], env={}), 0)
            self.assertEqual(_get("/readyz")[0], 503)
            self.assertEqual(github_app_cli.main(["healthcheck", "--port", str(port), "--endpoint", "/readyz"], env={}), 1)
            err_buf = io.StringIO()
            for expected_delay in (5, 15, 30, 120):
                github_app_cli.run_background_poll_cycle(rec, poll_status, err_stream=err_buf)
                self.assertEqual(poll_status.next_retry_delay_seconds(120), expected_delay)
            code_r, body_r = _get("/readyz")
            self.assertEqual((code_r, body_r["status"]), (200, "degraded"))
            self.assertEqual(_get("/healthz")[0], 503)
            self.assertNotIn("acme/ok-repo", json.dumps(body_r))
            self.assertEqual(body_r["repositories"][github_app_cli.repo_health_key("acme/ok-repo")]["status"], "ok")
            self.assertEqual(body_r["repositories"][github_app_cli.repo_health_key("acme/bad-repo")]["status"], "degraded")
            self.assertEqual(poll_status.next_retry_delay_seconds(120, rate_limit_interval_seconds=600), 600)
            poll_status.record_error("GitHubAppRateLimitError", rate_limited=True)
            self.assertEqual(poll_status.next_retry_delay_seconds(120), 120)
            server.repo_list_error_status.pop("acme/bad-repo")
            github_app_cli.run_background_poll_cycle(rec, poll_status, err_stream=err_buf)
            self.assertNotIn("repositories", _get("/livez")[1])
            self.assertNotIn("repositories", _get("/healthz")[1])
            self.assertEqual((_get("/readyz")[1]["status"], poll_status.next_retry_delay_seconds(120)), ("ok", 120))
            # All-deferred rate-limited sweep (even alongside an empty 0-PR repo) must NOT report /readyz 200.
            from code_mower.github_app.reconciler import PollSweepReport, PrReconcileResult, RepoPollResult
            deferred_report = PollSweepReport(
                schema="code_mower.githubAppPollSweep.v1", profile="shadow", observed_at="2026-12-14T00:00:00Z", halted=False,
                repositories=(
                    RepoPollResult(repo="acme/empty-repo", status="reconciled", not_modified=False, etag=None, open_pr_count=0, pr_results=()),
                    RepoPollResult(repo="acme/ok-repo", status="reconciled", not_modified=False, etag=None, open_pr_count=1, pr_results=(PrReconcileResult(repo="acme/ok-repo", pr_number=1, head_sha=SHA_A, source="poll", profile="shadow", status="deferred_rate_limit"),)),
                ),
            )
            poll_status.record_sweep_report(deferred_report)
            self.assertEqual((_get("/readyz")[0], _get("/readyz")[1]["poll_loop"]["last_sweep_status"]), (503, "deferred"))
            self.assertEqual(poll_status.next_retry_delay_seconds(120), 120)
            # Partially deferred repo must report degraded on /readyz while keeping resident poll_status healthy.
            partial_deferred_report = PollSweepReport(
                schema="code_mower.githubAppPollSweep.v1", profile="shadow", observed_at="2026-12-14T00:00:00Z", halted=False,
                repositories=(RepoPollResult(repo="acme/ok-repo", status="reconciled", not_modified=False, etag=None, open_pr_count=2, pr_results=(
                    PrReconcileResult(repo="acme/ok-repo", pr_number=1, head_sha=SHA_A, source="poll", profile="shadow", status="shadow_observed"),
                    PrReconcileResult(repo="acme/ok-repo", pr_number=2, head_sha=SHA_B, source="poll", profile="shadow", status="deferred_rate_limit"),
                )),),
            )
            poll_status.record_sweep_report(partial_deferred_report)
            code_pd, body_pd = _get("/readyz")
            self.assertEqual((code_pd, body_pd["status"], body_pd["poll_loop"]["last_sweep_status"]), (200, "degraded", "partial_deferred"))
            self.assertEqual(body_pd["repositories"][github_app_cli.repo_health_key("acme/ok-repo")]["status"], "degraded")
            self.assertEqual(body_pd["repositories"][github_app_cli.repo_health_key("acme/ok-repo")]["last_error"], "deferred_rate_limit")
            self.assertTrue(poll_status.is_healthy)
            self.assertFalse(poll_status.is_degraded)
            # Empty 0-PR repo or cached-only skipped_fresh repo alongside failed work must NOT mask readiness as 200.
            all_failed_report = PollSweepReport(
                schema="code_mower.githubAppPollSweep.v1", profile="shadow", observed_at="2026-12-14T00:00:00Z", halted=False,
                repositories=(
                    RepoPollResult(repo="acme/empty-repo", status="reconciled", not_modified=False, etag=None, open_pr_count=0, pr_results=()),
                    RepoPollResult(repo="acme/cached-repo", status="reconciled", not_modified=True, etag=None, open_pr_count=1, pr_results=(PrReconcileResult(repo="acme/cached-repo", pr_number=9, head_sha=SHA_A, source="poll", profile="shadow", status="skipped_fresh"),)),
                    RepoPollResult(repo="acme/bad-repo", status="error", not_modified=False, etag=None, open_pr_count=0, error="HTTP 502"),
                ),
            )
            poll_status.record_sweep_report(all_failed_report)
            self.assertEqual((_get("/readyz")[0], _get("/readyz")[1]["poll_loop"]["last_sweep_status"]), (503, "error"))
            # Revocation halt flips /livez, /healthz, /readyz to 503.
            prov.record_auth_failure(403, endpoint="/app/installations/789012/access_tokens")
            self.assertEqual(_get("/livez")[0], 503)
            self.assertEqual(github_app_cli.main(["healthcheck", "--port", str(port)], env={}), 1)
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_per_repo_publish_mode_and_shadow_context_single_writer(self) -> None:
        self.assertEqual(parse_repo_allowlist_modes("acme/a,acme/b", profile=PROFILE_ACTIVE)[1], {"acme/a": "active", "acme/b": "active"})
        self.assertEqual(parse_repo_allowlist_modes("acme/a:active,acme/b", profile=PROFILE_ACTIVE)[1], {"acme/a": "active", "acme/b": "shadow"})
        for bad in (
            {"raw_allowlist": "acme/a:active", "profile": PROFILE_SHADOW},
            {"raw_allowlist": "acme/a", "profile": PROFILE_SHADOW, "shadow_context": GATE_SHADOW_STATUS_CONTEXT},
            {"raw_allowlist": "acme/a", "profile": PROFILE_ACTIVE, "shadow_context": GATE_SHADOW_STATUS_CONTEXT},
            {"raw_allowlist": "acme/a", "profile": PROFILE_ACTIVE, "shadow_context": GATE_STATUS_CONTEXT},
            {"raw_allowlist": "acme/a", "profile": PROFILE_ACTIVE, "shadow_context": "ci/custom"},
            {"raw_allowlist": "acme/a", "profile": PROFILE_ACTIVE, "active_repos_csv": "acme/other"},
            {"raw_allowlist": "acme/a:shadow", "profile": PROFILE_ACTIVE, "active_repos_csv": "acme/a"},
        ):
            self.assertRaises(PermissionProfileError, parse_repo_allowlist_modes, **bad)
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        for repo, pr_num in (("acme/live", 10), ("acme/obs", 11)):
            server.set_pr(repo, pr_num, head_sha=SHA_A, labels=("builder:codex",))
            server.set_checks(repo, SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}])
            server.add_attested_audit(repo, SHA_A, lane="claude")
        cfg = _make_config(profile_name="active", repos=("acme/live", "acme/obs"), allow_actions_read=True, app_slug="code-mower-app")
        prov = InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep)
        for bad_ctx in ("ci/other", GATE_SHADOW_STATUS_CONTEXT):
            self.assertRaises(PermissionProfileError, cli.publish_commit_status_idempotent, "acme/live", SHA_A, state="success", description="x", context=bad_ctx)
        rec_ro = Reconciler(cli, clock=server.clock, repo_modes={"acme/live": "active", "acme/obs": "shadow"})
        self.assertEqual(rec_ro.reconcile_pr("acme/obs", 11).status, "shadow_observed")
        self.assertEqual(server.posted_statuses, [])
        self.assertEqual(rec_ro.reconcile_pr("acme/live", 10).publish_result.context, GATE_STATUS_CONTEXT)
        cli_sc = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, shadow_status_context=GATE_SHADOW_STATUS_CONTEXT)
        rec_sc = Reconciler(cli_sc, clock=server.clock, repo_modes={"acme/live": "active", "acme/obs": "shadow"}, shadow_status_context=GATE_SHADOW_STATUS_CONTEXT)
        res_s = rec_sc.reconcile_pr("acme/obs", 11)
        self.assertEqual((res_s.status, res_s.publish_result.context), ("published", GATE_SHADOW_STATUS_CONTEXT))
        self.assertEqual(rec_sc.reconcile_pr("acme/obs", 11).status, "skipped_unchanged")
        rec_cli = github_app_cli._build_reconciler_from_args(github_app_cli.build_parser().parse_args(["reconcile", "--once"]), env={
            github_app_cli.ENV_APP_ID: "123", github_app_cli.ENV_INSTALLATION_ID: "456", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem",
            github_app_cli.ENV_APP_SLUG: "cm-gate", github_app_cli.ENV_PROFILE: "active", github_app_cli.ENV_REPO_ALLOWLIST: "acme/live,acme/obs",
            github_app_cli.ENV_ACTIVE_REPOS: "acme/live", github_app_cli.ENV_SHADOW_CONTEXT: GATE_SHADOW_STATUS_CONTEXT,
            github_app_cli.ENV_GATE_OVERRIDE_LABEL: "",
        })
        self.assertEqual((rec_cli.repo_modes, rec_cli.shadow_status_context, rec_cli._gate_override_label), ({"acme/live": "active", "acme/obs": "shadow"}, GATE_SHADOW_STATUS_CONTEXT, ""))

    def test_policy_parity_internal_checks_filter_and_exact_head_gate_override(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 880, head_sha=SHA_A, labels=("builder:codex",))
        server.files[("acme/widget", 880)] = [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 2, "deletions": 1}]
        server.workflow_runs[("acme/widget", 777)] = {
            "id": 777, "path": ".github/workflows/codex-clear-stale.yml", "event": "pull_request_target",
            "head_branch": "feat/pr-880", "head_sha": SHA_A, "check_suite_id": 7770,
            "repository": {"id": 101, "full_name": "acme/widget"},
            "head_repository": {"id": 101, "full_name": "acme/widget"},
            "pull_requests": [{"number": 880, "base": {"ref": "main", "repo": {"id": 101}}, "head": {"ref": "feat/pr-880", "sha": SHA_A}}],
        }
        server.workflow_runs[("acme/widget", 775)] = {**server.workflow_runs[("acme/widget", 777)], "id": 775, "path": ".github/workflows/code-mower-gate.yml", "check_suite_id": 7750}
        internal_pending = [
            {"name": n, "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}, "check_suite": {"id": 7770}, "details_url": "https://github.com/acme/widget/actions/runs/777/job/1"}
            for n in ("clear-stale", "clear-stale-on-push", "audit-label-cleanup", "gate-health", "antigravity-shadow", "prepare shadow audit", "shadow audit (antigravity)", "code-mower-agent-pr-labeler", "codex-clear-stale")
        ] + [{"name": "publish Code Mower gate status", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}, "check_suite": {"id": 7750}, "details_url": "https://github.com/acme/widget/actions/runs/775/job/1"}]
        server.set_checks("acme/widget", SHA_A, [{"name": "clear-stale", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}, "check_suite": {"id": 7770}, "details_url": "https://github.com/acme/widget/actions/runs/777/job/1"}])
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        cfg = _make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=True, app_slug="code-mower-app")
        prov = InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep)
        rec = Reconciler(cli, clock=server.clock, owner_logins=("repo-owner",))
        # Housekeeping-named github-actions checks (verified or without Actions metadata) must NEVER
        # satisfy affirmative CI, while verified non-Code-Mower CI workflows preserve passing CI.
        self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_missing",))
        server.set_checks("acme/widget", SHA_A, [{"name": "clear-stale", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
        self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_missing",))
        server.set_checks("acme/widget", SHA_A, [{"name": "gate-health", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
        self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_missing",))
        server.workflow_runs[("acme/widget", 776)] = {
            "id": 776, "path": ".github/workflows/ci.yml", "event": "pull_request",
            "head_branch": "feat/pr-880", "head_sha": SHA_A, "check_suite_id": 7760,
            "repository": {"id": 101, "full_name": "acme/widget"},
        }
        server.set_checks("acme/widget", SHA_A, [{"name": "gate-health", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}, "check_suite": {"id": 7760}, "details_url": "https://github.com/acme/widget/actions/runs/776/job/1"}])
        self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("protected_path_owner_approval_required",))
        # Unverified pending or failing housekeeping check must NOT be suppressed; verified Code Mower workflow IS ignored.
        server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, {"name": "clear-stale", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}}])
        self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_pending",))
        # Non-default-branch push, fork workflow_run, non-default base pull_request_target, and cross-repo URL must NOT suppress failing CI.
        server.workflow_runs[("acme/widget", 778)] = {
            "id": 778, "path": ".github/workflows/codex-clear-stale.yml", "event": "push",
            "head_branch": "feat/pr-880", "head_sha": SHA_A, "repository": {"id": 101, "full_name": "acme/widget"}, "head_repository": {"id": 101},
        }
        server.workflow_runs[("acme/widget", 779)] = {
            "id": 779, "path": ".github/workflows/codex-clear-stale.yml", "event": "workflow_run",
            "head_branch": "main", "head_sha": SHA_A, "repository": {"id": 101, "full_name": "acme/widget"},
            "head_repository": {"id": 999, "full_name": "fork/widget"},
        }
        server.workflow_runs[("acme/widget", 780)] = {
            "id": 780, "path": ".github/workflows/codex-clear-stale.yml", "event": "pull_request_target",
            "head_branch": "feat/pr-880", "head_sha": SHA_A, "repository": {"id": 101, "full_name": "acme/widget"},
            "head_repository": {"id": 101, "full_name": "acme/widget"},
            "pull_requests": [{"number": 880, "base": {"ref": "release/1.0", "repo": {"id": 101}}, "head": {"ref": "feat/pr-880", "sha": SHA_A}}],
        }
        for bad_url in (
            "https://github.com/acme/widget/actions/runs/778/job/1",
            "https://github.com/acme/widget/actions/runs/779/job/1",
            "https://github.com/acme/widget/actions/runs/780/job/1",
            "https://github.com/other/repo/actions/runs/777/job/1",
        ):
            server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, {"name": "clear-stale", "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}, "details_url": bad_url}])
            self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_failed",))
        # Tight polling quota (<= sweep reconciliation reserve above webhook reserve) skips uncached housekeeping lookups.
        server.workflow_runs[("acme/widget", 781)] = {
            "id": 781, "path": ".github/workflows/codex-clear-stale.yml", "event": "pull_request_target",
            "head_branch": "feat/pr-880", "head_sha": SHA_A, "check_suite_id": 9001,
            "repository": {"id": 101, "full_name": "acme/widget"},
            "head_repository": {"id": 101, "full_name": "acme/widget"},
            "pull_requests": [{"number": 880, "base": {"ref": "main", "repo": {"id": 101}}, "head": {"ref": "feat/pr-880", "sha": SHA_A}}],
        }
        orig_tr = server.api_transport
        def _tight_rl_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
            resp = orig_tr(method, url, headers, body, timeout)
            hdrs = dict(resp.headers)
            hdrs.update({"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "550", "x-ratelimit-reset": str(int(server.clock() + 1800))})
            return RawHttpResponse(status=resp.status, headers=hdrs, body=resp.body)
        cli_tight = GitHubAppClient(prov, transport=_tight_rl_transport, clock=server.clock, sleep=server.clock.sleep)
        rec_tight = Reconciler(cli_tight, clock=server.clock, owner_logins=("repo-owner",))
        rec_tight._checkpoint.open_prs_by_repo["acme/widget"] = list(range(1, 11))
        server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, {"name": "clear-stale", "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}, "check_suite": {"id": 9001}, "details_url": "https://github.com/acme/widget/actions/runs/781/job/1"}])
        self.assertEqual(rec_tight.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_failed",))
        self.assertNotIn(("acme/widget", 781), rec_tight._workflow_meta_cache)
        # Mismatched or missing check_suite_id must NOT suppress failing CI even when run URL matches.
        for bad_suite in ({"id": 9999}, None):
            chk = {"name": "clear-stale", "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}, "details_url": "https://github.com/acme/widget/actions/runs/781/job/1"}
            if bad_suite is not None:
                chk["check_suite"] = bad_suite
            server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, chk])
            self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_failed",))
        # Uninventoried allowlisted repos also reserve quota so cold sweeps don't starve later repos.
        cfg_multi = _make_config(profile_name="active", repos=("acme/widget", "acme/uninventoried-a", "acme/uninventoried-b"), allow_actions_read=True, app_slug="code-mower-app")
        prov_multi = InstallationTokenProvider(cfg_multi, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        def _multi_tight_rl(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
            resp = orig_tr(method, url, headers, body, timeout)
            hdrs = dict(resp.headers)
            hdrs.update({"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "520", "x-ratelimit-reset": str(int(server.clock() + 1800))})
            return RawHttpResponse(status=resp.status, headers=hdrs, body=resp.body)
        rec_multi = Reconciler(GitHubAppClient(prov_multi, transport=_multi_tight_rl, clock=server.clock, sleep=server.clock.sleep), clock=server.clock, owner_logins=("repo-owner",))
        rec_multi._checkpoint.open_prs_by_repo["acme/widget"] = [880]
        server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, {"name": "clear-stale", "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}, "check_suite": {"id": 9001}, "details_url": "https://github.com/acme/widget/actions/runs/781/job/1"}])
        self.assertEqual(rec_multi.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_failed",))
        self.assertNotIn(("acme/widget", 781), rec_multi._workflow_meta_cache)
        # Earlier 404 workflow run lookups must not starve verification of a live housekeeping run,
        # are negative-cached with TTL so eventual consistency retries succeed, and transient 502s do not abort reconciliation.
        missing_404_checks = [
            {"name": "clear-stale", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}, "check_suite": {"id": 8900 + i}, "details_url": f"https://github.com/acme/widget/actions/runs/{990 + i}/job/1"}
            for i in range(5)
        ]
        server.set_checks("acme/widget", SHA_A, [*missing_404_checks, {"name": "build", "status": "completed", "conclusion": "success"}, {"name": "clear-stale", "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}, "check_suite": {"id": 7770}, "details_url": "https://github.com/acme/widget/actions/runs/777/job/1"}, *internal_pending])
        self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("protected_path_owner_approval_required",))
        self.assertIn(("acme/widget", 990), rec._workflow_meta_cache)
        self.assertIsNone(rec._workflow_meta_cache[("acme/widget", 990)][0])
        server.workflow_runs[("acme/widget", 990)] = {
            "id": 990, "path": ".github/workflows/ci.yml", "event": "pull_request",
            "head_branch": "feat/pr-880", "head_sha": SHA_A, "check_suite_id": 8900,
            "repository": {"id": 101, "full_name": "acme/widget"},
        }
        server.clock.advance(65.0)
        server.set_checks("acme/widget", SHA_A, [{"name": "clear-stale", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}, "check_suite": {"id": 8900}, "details_url": "https://github.com/acme/widget/actions/runs/990/job/1"}])
        self.assertEqual(rec.reconcile_pr("acme/widget", 880).verdict.reasons, ("protected_path_owner_approval_required",))
        def _err_wf_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
            if "/actions/runs/995" in url:
                return RawHttpResponse(status=502, headers={}, body=b'{"message":"bad gateway"}')
            return orig_tr(method, url, headers, body, timeout)
        rec_wf_err = Reconciler(GitHubAppClient(prov, transport=_err_wf_transport, clock=server.clock, sleep=server.clock.sleep), clock=server.clock, owner_logins=("repo-owner",))
        server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, {"name": "clear-stale", "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}, "check_suite": {"id": 8995}, "details_url": "https://github.com/acme/widget/actions/runs/995/job/1"}])
        self.assertEqual(rec_wf_err.reconcile_pr("acme/widget", 880).verdict.reasons, ("ci_failed",))
        server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, {"name": "clear-stale", "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}, "check_suite": {"id": 7770}, "details_url": "https://github.com/acme/widget/actions/runs/777/job/1"}, *internal_pending])
        for bad_tl in (
            [{"event": "committed", "sha": SHA_A}, {"event": "committed", "sha": SHA_B}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "repo-owner"}}],
            [{"event": "committed", "sha": SHA_A}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "intruder"}}],
            [{"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "repo-owner"}}, {"event": "committed", "sha": SHA_A}],
        ):
            self.assertFalse(has_exact_head_owner_gate_override(bad_tl, labels=("gate:override",), head_sha=SHA_A, owner_logins=("repo-owner",)))
        self.assertTrue(has_exact_head_owner_gate_override([{"event": "committed", "sha": SHA_A}, {"event": "head_ref_restored"}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "repo-owner"}}], labels=("gate:override",), head_sha=SHA_A, owner_logins=("repo-owner",), pr_author="other-dev"))
        self.assertFalse(has_exact_head_owner_gate_override([{"event": "committed", "sha": SHA_A}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "repo-owner"}}], labels=("gate:override",), head_sha=SHA_A, owner_logins=("repo-owner",), pr_author="repo-owner"))
        server.set_pr("acme/widget", 880, head_sha=SHA_A, labels=("builder:codex", "gate:override"))
        server.reviews[("acme/widget", 880)] = [{"id": 1, "user": {"login": "repo-owner"}, "state": "APPROVED", "commit_id": SHA_A, "submitted_at": "2026-12-07T00:01:00Z"}]
        server.timelines[("acme/widget", 880)] = [{"event": "committed", "sha": SHA_A}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "intruder"}}]
        res_bad_ov = rec.reconcile_pr("acme/widget", 880)
        self.assertEqual((res_bad_ov.status, res_bad_ov.verdict.state), ("published", "failure"))
        server.reviews.pop(("acme/widget", 880))
        server.timelines[("acme/widget", 880)] = [{"event": "committed", "sha": SHA_A}, {"event": "labeled", "label": {"name": "gate:override"}, "actor": {"login": "repo-owner"}}]
        self.assertEqual((rec.reconcile_pr("acme/widget", 880).verdict.state, rec.reconcile_pr("acme/widget", 880).verdict.reasons), ("success", ("gate_passed",)))

    def test_housekeeping_lookup_prioritizes_non_passing_runs_over_newer_passing_runs(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 881, head_sha=SHA_A, labels=("builder:codex",))
        server.files[("acme/widget", 881)] = [{"filename": "src/app.py", "status": "modified", "additions": 2, "deletions": 1}]
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")

        def _wf(rid: int, path: str, *, event: str = "pull_request_target", suite: int | None = None) -> dict[str, Any]:
            return {
                "id": rid, "path": path, "event": event,
                "head_branch": "feat/pr-881", "head_sha": SHA_A, "check_suite_id": suite if suite is not None else rid * 10,
                "repository": {"id": 101, "full_name": "acme/widget"},
                "head_repository": {"id": 101, "full_name": "acme/widget"},
                "pull_requests": [{"number": 881, "base": {"ref": "main", "repo": {"id": 101}}, "head": {"ref": "feat/pr-881", "sha": SHA_A}}],
            }

        def _chk(name: str, rid: int, *, status: str = "completed", conclusion: str | None = "success", suite: int | None = None, job: int = 1) -> dict[str, Any]:
            return {
                "name": name, "status": status, "conclusion": conclusion,
                "app": {"slug": "github-actions"}, "check_suite": {"id": suite if suite is not None else rid * 10},
                "details_url": f"https://github.com/acme/widget/actions/runs/{rid}/job/{job}",
            }

        for rid in range(2001, 2007):
            server.workflow_runs[("acme/widget", rid)] = _wf(rid, ".github/workflows/code-mower-gate.yml")
        server.workflow_runs[("acme/widget", 1999)] = _wf(1999, ".github/workflows/code-mower-gate.yml")
        server.workflow_runs[("acme/widget", 1998)] = _wf(1998, ".github/workflows/code-mower-agent-pr-labeler.yml")
        server.workflow_runs[("acme/widget", 1997)] = _wf(1997, ".github/workflows/codex-clear-stale.yml")
        newer_passing = [_chk("publish Code Mower gate status", rid) for rid in range(2001, 2007)]
        server.set_checks("acme/widget", SHA_A, [
            {"name": "build", "status": "completed", "conclusion": "success"},
            *newer_passing,
            _chk("publish Code Mower gate status", 1999, conclusion="cancelled"),
            # Passing job listed before failing job on the same run ID must still prioritize run 1998.
            _chk("label", 1998, conclusion="success", job=1),
            _chk("label", 1998, conclusion="failure", job=2),
            _chk("clear-stale", 1997, status="in_progress", conclusion=None),
        ])

        cfg = _make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=True, app_slug="code-mower-app")
        prov = InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        rec = Reconciler(GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep), clock=server.clock)
        res = rec.reconcile_pr("acme/widget", 881)
        self.assertEqual((res.verdict.state, res.verdict.reasons), ("success", ("gate_passed",)))
        self.assertEqual(len(rec._workflow_meta_cache), 5)
        for expected_rid in (1999, 1998, 1997, 2006, 2005):
            self.assertIn(("acme/widget", expected_rid), rec._workflow_meta_cache)
        self.assertNotIn(("acme/widget", 2001), rec._workflow_meta_cache)

        # Failing/cancelled housekeeping runs are also prioritized ahead of >4 newer pending runs.
        rec_prio = Reconciler(GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep), clock=server.clock)
        newer_pending = [_chk("publish Code Mower gate status", rid, status="in_progress", conclusion=None) for rid in range(2002, 2007)]
        server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, *newer_pending, _chk("publish Code Mower gate status", 1999, conclusion="cancelled")])
        self.assertEqual(rec_prio.reconcile_pr("acme/widget", 881).verdict.reasons, ("ci_pending",))
        self.assertIn(("acme/widget", 1999), rec_prio._workflow_meta_cache)
        self.assertNotIn(("acme/widget", 2002), rec_prio._workflow_meta_cache)

        # Untrusted/non-housekeeping failures must still fail closed even when prioritized ahead of newer passing runs.
        server.workflow_runs[("acme/widget", 1996)] = _wf(1996, ".github/workflows/ci.yml")
        server.workflow_runs[("acme/widget", 1995)] = _wf(1995, ".github/workflows/codex-clear-stale.yml", event="push")
        for bad_chk in (
            _chk("label", 1996, conclusion="failure"),
            _chk("clear-stale", 1995, conclusion="failure"),
            _chk("publish Code Mower gate status", 1999, conclusion="cancelled", suite=999999),
        ):
            rec_bad = Reconciler(GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep), clock=server.clock)
            server.set_checks("acme/widget", SHA_A, [{"name": "build", "status": "completed", "conclusion": "success"}, *newer_passing, bad_chk])
            self.assertEqual(rec_bad.reconcile_pr("acme/widget", 881).verdict.reasons, ("ci_failed",))

    def test_webhook_suppresses_self_echo_status_and_non_terminal_ci_events(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 901, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks("acme/widget", SHA_A, [{"name": "ci/build", "status": "completed", "conclusion": "success"}])
        server.add_audit_status("acme/widget", SHA_A, lane="claude", creator="trusted-auditor[bot]")

        api_calls: list[str] = []

        def counting_api_transport(method: str, url: str, headers: Any, body: Any, timeout: float) -> RawHttpResponse:
            api_calls.append(f"{method} {url}")
            return server.api_transport(method, url, headers, body, timeout)

        def counting_auth_transport(method: str, url: str, headers: Any, body: Any, timeout: float) -> RawHttpResponse:
            api_calls.append(f"AUTH {method} {url}")
            return server.auth_transport(method, url, headers, body, timeout)

        cfg = _make_config(
            profile_name="active",
            repos=("acme/widget",),
            allow_actions_read=False,
            app_slug="code-mower-app",
        )
        prov = InstallationTokenProvider(cfg, transport=counting_auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=counting_api_transport, clock=server.clock, sleep=server.clock.sleep)
        rec = Reconciler(
            cli,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=server.clock,
            trusted_audit_creators=("trusted-auditor[bot]",),
        )

        def signed_headers(body: bytes, *, delivery_id: str, event_type: str) -> dict[str, str]:
            return {
                "X-Hub-Signature-256": compute_webhook_signature(body, WEBHOOK_HMAC_FIXTURE),
                "X-GitHub-Delivery": delivery_id,
                "X-GitHub-Event": event_type,
            }

        # Verify bounded metadata extraction for status and check_run webhooks.
        raw_status = json.dumps({"sha": SHA_A, "context": "code-mower/gate", "sender": {"login": "code-mower-app[bot]"}, "repository": {"id": 101, "full_name": "acme/widget"}}).encode()
        ev_status = parse_webhook_event(signed_headers(raw_status, delivery_id="meta-st", event_type="status"), raw_status, secret=WEBHOOK_HMAC_FIXTURE)
        self.assertEqual((ev_status.status_context, ev_status.check_run_name, ev_status.check_run_status, ev_status.check_run_app_slug), ("code-mower/gate", "", "", ""))
        self.assertEqual(ev_status.to_dict()["status_context"], "code-mower/gate")

        raw_cr = json.dumps({"action": "created", "repository": {"id": 101, "full_name": "acme/widget"}, "check_run": {"head_sha": SHA_A, "name": "code-mower/audit/codex", "status": "IN_PROGRESS", "app": {"slug": "Code-Mower-App"}}}).encode()
        ev_cr = parse_webhook_event(signed_headers(raw_cr, delivery_id="meta-cr", event_type="check_run"), raw_cr, secret=WEBHOOK_HMAC_FIXTURE)
        self.assertEqual((ev_cr.status_context, ev_cr.check_run_name, ev_cr.check_run_status, ev_cr.check_run_app_slug), ("", "code-mower/audit/codex", "in_progress", "code-mower-app"))
        self.assertEqual((ev_cr.to_dict()["check_run_name"], ev_cr.to_dict()["check_run_status"], ev_cr.to_dict()["check_run_app_slug"]), ("code-mower/audit/codex", "in_progress", "code-mower-app"))

        raw_bad = json.dumps({"action": "created", "repository": {"id": 101, "full_name": "acme/widget"}, "check_run": {"head_sha": SHA_A, "name": "x" * 257, "status": "bad\nstatus", "app": {"slug": "y" * 65}}}).encode()
        ev_bad = parse_webhook_event(signed_headers(raw_bad, delivery_id="meta-bad", event_type="check_run"), raw_bad, secret=WEBHOOK_HMAC_FIXTURE)
        self.assertEqual((ev_bad.check_run_name, ev_bad.check_run_status, ev_bad.check_run_app_slug), ("", "", ""))

        def send(delivery_id: str, event_type: str, payload: dict[str, Any]) -> Any:
            raw = json.dumps({"repository": {"id": 101, "full_name": "acme/widget"}, **payload}).encode("utf-8")
            return rec.handle_webhook(signed_headers(raw, delivery_id=delivery_id, event_type=event_type), raw)

        # 1. Verified self-echo gate statuses & own-app completed audit check_run created -> ignored_self_echo (0 calls).
        for idx, ctx in enumerate(("code-mower/gate", "CODE-MOWER/GATE", "code-mower/gate-shadow"), start=1):
            res = send(f"d-echo-{idx}", "status", {"sha": SHA_A, "context": ctx, "state": "pending", "sender": {"login": "Code-Mower-App[bot]"}})
            self.assertEqual(res.status, "ignored_self_echo")
        res_own_cr = send(
            "d-echo-cr",
            "check_run",
            {"action": "created", "check_run": {"head_sha": SHA_A, "name": "code-mower/audit/codex", "status": "completed", "app": {"slug": "code-mower-app"}}},
        )
        self.assertEqual(res_own_cr.status, "ignored_self_echo")
        self.assertEqual(api_calls, [])

        # 2. Stateless non-terminal internal/UI events -> ignored_non_terminal_event (0 calls).
        ignored_cases = (
            ("check_run", {"action": "requested_action", "check_run": {"head_sha": SHA_A, "name": "ci/build", "status": "completed"}}),
            ("check_run", {"action": "created", "check_run": {"head_sha": SHA_A, "name": "code-mower/gate", "status": "queued"}}),
            ("check_run", {"action": "created", "check_run": {"head_sha": SHA_A, "name": f"Local audit pr=901 comment=12 digest={'0' * 64}", "status": "in_progress"}}),
        )
        for idx, (ev_type, pl) in enumerate(ignored_cases, start=1):
            res = send(f"d-nonterm-{idx}", ev_type, pl)
            self.assertEqual(res.status, "ignored_non_terminal_event", f"failed on {ev_type} {pl}")
        self.assertEqual(api_calls, [])

        # 3. HTTP webhook server returns HTTP 200 for ignored_self_echo and ignored_non_terminal_event.
        http_server = github_app_cli.create_webhook_http_server(rec, host="127.0.0.1", port=0)
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            http_cases = (
                ("d-http-echo", "status", {"sha": SHA_A, "context": "code-mower/gate", "state": "success", "sender": {"login": "code-mower-app[bot]"}}, "ignored_self_echo"),
                ("d-http-nonterm", "check_run", {"action": "requested_action", "check_run": {"head_sha": SHA_A, "name": "ci/build", "status": "completed"}}, "ignored_non_terminal_event"),
            )
            for did, ev_type, pl, expected_status in http_cases:
                raw = json.dumps({"repository": {"id": 101, "full_name": "acme/widget"}, **pl}).encode("utf-8")
                hdrs = {"Content-Type": "application/json", **signed_headers(raw, delivery_id=did, event_type=ev_type)}
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("POST", "/webhook", body=raw, headers=hdrs)
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual((resp.status, data["status"]), (200, expected_status))
                finally:
                    conn.close()
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)
        self.assertEqual(api_calls, [])

        # 4. Forged/unverified gate statuses, external statuses, CI start/rerun signals, external audit reruns/completions,
        # external check_run created, and terminal completed events MUST dispatch normally (fail closed).
        dispatched_cases = (
            ("status", {"sha": SHA_A, "context": "code-mower/gate", "state": "success", "sender": {"login": "intruder"}}),
            ("status", {"sha": SHA_A, "context": "code-mower/gate", "state": "success"}),
            ("status", {"sha": SHA_A, "context": "ci/build", "state": "success", "sender": {"login": "ci-bot"}}),
            ("status", {"sha": SHA_A, "context": "code-mower/audit/codex", "state": "success", "sender": {"login": "trusted-auditor[bot]"}}),
            ("workflow_run", {"action": "requested", "workflow_run": {"head_sha": SHA_A}}),
            ("workflow_run", {"action": "in_progress", "workflow_run": {"head_sha": SHA_A}}),
            ("workflow_run", {"action": "completed", "workflow_run": {"head_sha": SHA_A}}),
            ("check_suite", {"action": "requested", "check_suite": {"head_sha": SHA_A}}),
            ("check_suite", {"action": "rerequested", "check_suite": {"head_sha": SHA_A}}),
            ("check_suite", {"action": "completed", "check_suite": {"head_sha": SHA_A}}),
            ("check_run", {"action": "rerequested", "check_run": {"head_sha": SHA_A, "name": "ci/build", "status": "queued"}}),
            ("check_run", {"action": "rerequested", "check_run": {"head_sha": SHA_A, "name": "code-mower/audit/codex", "status": "queued", "app": {"slug": "dedicated-reviewer-app"}}}),
            ("check_run", {"action": "completed", "check_run": {"head_sha": SHA_A, "name": "ci/build", "status": "completed"}}),
            ("check_run", {"action": "completed", "check_run": {"head_sha": SHA_A, "name": "code-mower/audit/codex", "status": "completed", "app": {"slug": "dedicated-reviewer-app"}}}),
            ("check_run", {"action": "created", "check_run": {"head_sha": SHA_A, "name": "code-mower/audit/codex", "status": "queued", "app": {"slug": "dedicated-reviewer-app"}}}),
            ("check_run", {"action": "created", "check_run": {"head_sha": SHA_A, "name": "code-mower/audit/codex", "status": "completed", "app": {"slug": "dedicated-reviewer-app"}}}),
            ("check_run", {"action": "created", "check_run": {"head_sha": SHA_A, "name": "ci/build", "status": "queued"}}),
        )
        for idx, (ev_type, pl) in enumerate(dispatched_cases, start=1):
            before = len(api_calls)
            res = send(f"d-dispatch-{idx}", ev_type, pl)
            self.assertEqual(res.status, "dispatched", f"expected dispatch for {ev_type} {pl}")
            self.assertGreater(len(api_calls), before)

        # 5. Without configured app_slug / status_creator_login, self-echo checks fail closed (dispatch).
        cfg_no_slug = _make_config(profile_name="active", repos=("acme/widget",), allow_actions_read=False, app_slug=None)
        prov_no_slug = InstallationTokenProvider(cfg_no_slug, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli_no_slug = GitHubAppClient(prov_no_slug, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep)
        rec_no_slug = Reconciler(cli_no_slug, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        raw_unverified = json.dumps({"repository": {"id": 101, "full_name": "acme/widget"}, "sha": SHA_A, "context": "code-mower/gate", "state": "success", "sender": {"login": "code-mower-app[bot]"}}).encode()
        self.assertEqual(
            rec_no_slug.handle_webhook(signed_headers(raw_unverified, delivery_id="d-noslug", event_type="status"), raw_unverified).status,
            "dispatched",
        )


if __name__ == "__main__":
    unittest.main()
