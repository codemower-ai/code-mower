"""Permission profile and webhook/dispatcher unit tests for the DB-free GitHub App service (#1088 / ADR #1146)."""

from __future__ import annotations

import http.client
import json
import threading
import unittest
from typing import Any

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests._github_app_test_helpers import (
    HAS_CRYPTOGRAPHY as HAS_CRYPTOGRAPHY,
    HAS_OPENSSL as HAS_OPENSSL,
    ROOT as ROOT,
    SHA_A as SHA_A,
    SHA_B as SHA_B,
    SHA_C as SHA_C,
    WEBHOOK_HMAC_FIXTURE as WEBHOOK_HMAC_FIXTURE,
    FakeClock as FakeClock,
    FakeGitHubServer as FakeGitHubServer,
    _b64url_decode as _b64url_decode,
    _dummy_signer as _dummy_signer,
    _generate_ephemeral_rsa_pair as _generate_ephemeral_rsa_pair,
    _json_response as _json_response,
    _make_config as _make_config,
    _token_response as _token_response,
    _verify_rs256_signature as _verify_rs256_signature,
)

from code_mower.github_app import (
    DB_FREE_POST_BOUNDED_STATUS_ADDENDUM,
    DB_FREE_PR_OPS_ADDENDUM,
    DENIED_OPERATIONS,
    FORBIDDEN_PERMISSIONS,
    GATE_STATUS_CONTEXT,
    PROFILE_ACTIVE,
    PROFILE_ACTIVE_PR_OPS,
    PROFILE_SHADOW,
    GitHubAppAuthError,
    GitHubAppClient,
    HttpCallbackTaskDispatcher,
    InlineTaskDispatcher,
    InstallationTokenProvider,
    PermissionProfile,
    PermissionProfileError,
    RawHttpResponse,
    Reconciler,
    ReconciliationTask,
    TaskDispatchError,
    WebhookPayloadError,
    WebhookVerificationError,
    cli as github_app_cli,
    compute_webhook_signature,
    parse_webhook_event,
    validate_granted_permissions,
    verify_webhook_signature,
)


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

    def test_v4_zero_legacy_exports_and_helper_surface(self) -> None:
        import tests._github_app_test_helpers as helpers
        from code_mower import github_app

        self.assertIs(github_app.Reconciler, Reconciler)
        self.assertFalse(hasattr(github_app, "DEFAULT_TRUSTED_AUDIT_AUTHORS"))
        self.assertFalse(hasattr(helpers, "_make_publication_run"))
        self.assertFalse(hasattr(FakeGitHubServer, "add_audit_publication_comment"))
        self.assertFalse(hasattr(FakeGitHubServer, "add_audit_status"))


if __name__ == "__main__":
    unittest.main()
