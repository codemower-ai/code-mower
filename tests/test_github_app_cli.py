"""CLI, HTTP server, and packaging unit tests for the GitHub App service."""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from tests._github_app_test_helpers import (
    ROOT,
    SHA_A,
    SHA_B,
    SHA_C,
    WEBHOOK_HMAC_FIXTURE,
    FakeGitHubServer,
    _dummy_signer,
    _json_response,
    _make_config,
)

from code_mower import cli as code_mower_cli
from code_mower.github_app import (
    GATE_SHADOW_STATUS_CONTEXT,
    GATE_STATUS_CONTEXT,
    PROFILE_ACTIVE,
    PROFILE_SHADOW,
    ChangedFileMetadata,
    GitHubAppClient,
    InstallationTokenProvider,
    PermissionProfileError,
    PullRequestSnapshot,
    RawHttpResponse,
    Reconciler,
    ReconciliationCheckpoint,
    cli as github_app_cli,
    compute_webhook_signature,
    has_exact_head_owner_gate_override,
    parse_repo_allowlist_modes,
    parse_webhook_event,
)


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
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",))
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
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",))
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

    def test_readyz_stays_healthy_when_only_open_pr_is_contract_error_quarantined(self) -> None:
        from code_mower import builder_lineage
        from code_mower.github_app.reconciler import PollSweepReport, PrReconcileResult, RepoPollResult
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/only-repo", 7, head_sha=SHA_A, labels=("builder:codex",))
        cfg = _make_config(profile_name="shadow", repos=("acme/only-repo",))
        prov = InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep)
        rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
        rec.reconcile_pr = lambda *_a, **_kw: (_ for _ in ()).throw(builder_lineage.ContractError("bad CODE_MOWER_BUILDER trailer"))  # type: ignore[method-assign]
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

            out_buf, err_buf = io.StringIO(), io.StringIO()
            with self.assertLogs("code_mower.github_app.poller", level="WARNING"):
                github_app_cli.run_background_poll_cycle(rec, poll_status, out_stream=out_buf, err_stream=err_buf)
            code_q, body_q = _get("/readyz")
            self.assertEqual((code_q, body_q["status"], _get("/healthz")[0], poll_status.is_healthy, poll_status.is_ready, poll_status.has_degraded_repos, body_q["poll_loop"]["quarantined_prs"], body_q["repositories"][github_app_cli.repo_health_key("acme/only-repo")]["status"], body_q["repositories"][github_app_cli.repo_health_key("acme/only-repo")]["quarantined_prs"], err_buf.getvalue()), (200, "ok", 200, True, True, False, 1, "ok", 1, ""))
            self.assertNotIn("acme/only-repo", json.dumps(body_q))
            # One-shot `reconcile --once` still exits non-zero when a PR is quarantined, while resident /readyz stays healthy.
            with self.assertLogs("code_mower.github_app.poller", level="WARNING"), redirect_stdout(io.StringIO()):
                rc_once = github_app_cli.main(["reconcile", "--once"], reconciler=rec, env={})
            self.assertEqual(rc_once, 1)
            # Quarantined PR must NOT mask a real API failure on another repo or the same repo.
            quarantined_plus_api_err = PollSweepReport(
                schema="code_mower.githubAppPollSweep.v1", profile="shadow", observed_at="2026-12-14T00:00:00Z", halted=False,
                repositories=(
                    RepoPollResult(repo="acme/only-repo", status="reconciled", not_modified=False, etag=None, open_pr_count=1, pr_results=(PrReconcileResult(repo="acme/only-repo", pr_number=7, head_sha=SHA_A, source="poll", profile="shadow", status="quarantined", error="lineage_contract_error"),)),
                    RepoPollResult(repo="acme/bad-repo", status="error", not_modified=False, etag=None, open_pr_count=0, error="HTTP 502"),
                ),
            )
            self.assertEqual(poll_status.record_sweep_report(quarantined_plus_api_err)[0], "error")
            self.assertEqual((_get("/readyz")[0], _get("/readyz")[1]["status"], _get("/readyz")[1]["poll_loop"]["quarantined_prs"]), (503, "degraded", 1))
            same_repo_mixed = PollSweepReport(
                schema="code_mower.githubAppPollSweep.v1", profile="shadow", observed_at="2026-12-14T00:00:00Z", halted=False,
                repositories=(RepoPollResult(repo="acme/only-repo", status="reconciled", not_modified=False, etag=None, open_pr_count=2, pr_results=(
                    PrReconcileResult(repo="acme/only-repo", pr_number=7, head_sha=SHA_A, source="poll", profile="shadow", status="quarantined", error="lineage_contract_error"),
                    PrReconcileResult(repo="acme/only-repo", pr_number=8, head_sha=SHA_B, source="poll", profile="shadow", status="error", error="HTTP 502"),
                )),),
            )
            self.assertEqual(poll_status.record_sweep_report(same_repo_mixed)[0], "error")
            self.assertEqual((_get("/readyz")[0], _get("/readyz")[1]["status"], _get("/readyz")[1]["repositories"][github_app_cli.repo_health_key("acme/only-repo")]["status"]), (503, "degraded", "degraded"))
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
        rec = Reconciler(cli, clock=server.clock, owner_logins=("repo-owner",), trusted_audit_app_slugs=("code-mower-app",))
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
        rec = Reconciler(GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep), clock=server.clock, trusted_audit_app_slugs=("code-mower-app",))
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
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")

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
            trusted_audit_app_slugs=("code-mower-app",),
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
