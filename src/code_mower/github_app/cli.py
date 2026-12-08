"""CLI and resident HTTP webhook + polling server for the Code Mower GitHub App.

Entrypoints:
- ``code-mower github-app reconcile --once``: deterministic single-shot polling
  reconciliation sweep (DB-free, ephemeral, zero disk persistence by default).
- ``code-mower github-app serve``: resident HTTP webhook receiver (``/webhook``,
  ``/healthz``) paired with mandatory periodic polling reconciliation.
- ``code-mower github-app profile-check``: inspect least-privilege profile
  permissions and ADR #1146 DB-free addendum metadata.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TextIO

from .auth import (
    DEFAULT_API_BASE_URL,
    GitHubAppAuthError,
    GitHubAppConfig,
    GitHubAppRateLimitError,
    InstallationPermissionError,
    InstallationRevokedError,
    InstallationTokenProvider,
    MutationsHaltedError,
    RepositoryAllowlist,
    RepositoryNotAllowedError,
)
from .client import GitHubAPIError, GitHubAppClient, RateLimitExceededError
from .dispatcher import HttpCallbackTaskDispatcher, TaskDispatcher, TaskDispatchError
from .profiles import (
    DB_FREE_POST_BOUNDED_STATUS_ADDENDUM,
    PermissionProfileError,
    get_profile,
)
from .reconciler import (
    PollSweepReport,
    Reconciler,
    ReconciliationCheckpoint,
    validate_trusted_audit_identities,
)
from .webhook import MAX_WEBHOOK_BYTES, WebhookPayloadError, WebhookVerificationError

ENV_APP_ID = "CODE_MOWER_GITHUB_APP_ID"
ENV_APP_SLUG = "CODE_MOWER_GITHUB_APP_SLUG"
ENV_INSTALLATION_ID = "CODE_MOWER_GITHUB_APP_INSTALLATION_ID"
ENV_PRIVATE_KEY = "CODE_MOWER_GITHUB_APP_PRIVATE_KEY"
ENV_PRIVATE_KEY_FILE = "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE"
ENV_WEBHOOK_SIGNING_KEY = "CODE_MOWER_GITHUB_APP_WEBHOOK_SECRET"
ENV_PROFILE = "CODE_MOWER_GITHUB_APP_PROFILE"
ENV_REPO_ALLOWLIST = "CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST"
ENV_API_BASE_URL = "CODE_MOWER_GITHUB_APP_API_BASE_URL"
ENV_POLL_INTERVAL = "CODE_MOWER_GITHUB_APP_POLL_INTERVAL_SECONDS"
ENV_PORT = "CODE_MOWER_GITHUB_APP_PORT"
ENV_CLOUD_PORT = "PORT"
ENV_CALLBACK_URL = "CODE_MOWER_GITHUB_APP_CALLBACK_URL"
ENV_ACTIONS_READ = "CODE_MOWER_GITHUB_APP_ACTIONS_READ"
ENV_TRUSTED_AUDIT_APP_SLUGS = "CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_APP_SLUGS"
ENV_TRUSTED_AUDIT_CREATORS = "CODE_MOWER_GITHUB_APP_TRUSTED_AUDIT_CREATORS"
ENV_OWNER_LOGINS = "CODE_MOWER_GITHUB_APP_OWNER_LOGINS"


def resolve_serve_port(
    cli_port: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve and validate the HTTP serving port from CLI flag, env vars, or default 8080."""

    source = env if env is not None else os.environ
    if cli_port is not None:
        port = cli_port
        label = "--port"
    else:
        raw_app_port = source.get(ENV_PORT)
        raw_cloud_port = source.get(ENV_CLOUD_PORT)
        if raw_app_port is not None and raw_app_port != "":
            raw_port = raw_app_port
            label = ENV_PORT
        elif raw_cloud_port is not None and raw_cloud_port != "":
            raw_port = raw_cloud_port
            label = ENV_CLOUD_PORT
        else:
            return 8080
        try:
            port = int(str(raw_port).strip())
        except ValueError as exc:
            raise ValueError(
                f"invalid {label}; expected an integer port between 1 and 65535"
            ) from exc
    if type(port) is not int or not (1 <= port <= 65535):
        raise ValueError(f"invalid {label}; expected an integer port between 1 and 65535")
    return port


def _extract_cmdline_port(argv_tokens: Sequence[str]) -> int | None:
    """Extract the effective ``--port`` CLI override from a tokenized command line."""

    found: str | None = None
    idx = 0
    total = len(argv_tokens)
    while idx < total:
        token = argv_tokens[idx]
        if token == "--":
            break
        if token == "--port":
            if idx + 1 < total:
                found = argv_tokens[idx + 1]
                idx += 2
                continue
        elif token.startswith("--port="):
            found = token.split("=", 1)[1]
        idx += 1
    if found is None:
        return None
    parsed = int(found.strip())
    if not (1 <= parsed <= 65535):
        raise ValueError(f"invalid --port in process cmdline: {found!r}")
    return parsed


def resolve_healthcheck_port(
    cli_port: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
    proc_cmdline_path: str | Path = "/proc/1/cmdline",
) -> int:
    """Resolve the active serving port for container healthchecks.

    Precedence:
    1. Explicit ``cli_port`` argument passed to ``healthcheck --port``.
    2. Explicit ``--port`` argument in PID 1's ``/proc/1/cmdline`` (when readable).
    3. ``CODE_MOWER_GITHUB_APP_PORT`` -> ``PORT`` -> default ``8080``.
    """

    if cli_port is not None:
        return resolve_serve_port(cli_port, env=env)
    try:
        raw_cmdline = Path(proc_cmdline_path).read_bytes()
    except OSError:
        raw_cmdline = b""
    if raw_cmdline:
        tokens = [
            chunk.decode("utf-8", errors="ignore")
            for chunk in raw_cmdline.split(b"\x00")
            if chunk
        ]
        cmdline_port = _extract_cmdline_port(tokens)
        if cmdline_port is not None:
            return cmdline_port
    return resolve_serve_port(None, env=env)


def run_healthcheck_probe(
    *,
    host: str = "127.0.0.1",
    port: int,
    timeout: float = 3.0,
) -> bool:
    """Probe ``GET /healthz`` on the local serving port; return True iff HTTP 200."""

    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/healthz")
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _parse_csv_or_repeated(
    cli_values: Sequence[str] | None,
    env_value: str,
) -> tuple[str, ...]:
    raw_items: list[str] = []
    if cli_values is not None:
        for entry in cli_values:
            raw_items.extend(str(entry).split(","))
    elif env_value:
        raw_items.extend(str(env_value).split(","))
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        normalized = item.strip().lower()
        if normalized and normalized not in seen:
            seen.add(normalized)
            cleaned.append(normalized)
    return tuple(cleaned)


def resolve_reconciler_identities(
    *,
    env: Mapping[str, str] | None = None,
    trusted_audit_app_slugs: Sequence[str] | None = None,
    trusted_audit_creators: Sequence[str] | None = None,
    owner_logins: Sequence[str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Resolve and validate trusted reviewer identities and owner logins from CLI/env."""

    source = env if env is not None else os.environ
    slugs = _parse_csv_or_repeated(
        trusted_audit_app_slugs,
        source.get(ENV_TRUSTED_AUDIT_APP_SLUGS, ""),
    )
    creators = _parse_csv_or_repeated(
        trusted_audit_creators,
        source.get(ENV_TRUSTED_AUDIT_CREATORS, ""),
    )
    owners = _parse_csv_or_repeated(
        owner_logins,
        source.get(ENV_OWNER_LOGINS, ""),
    )
    validate_trusted_audit_identities(
        trusted_audit_app_slugs=slugs,
        trusted_audit_creators=creators,
    )
    return slugs, creators, owners


def _load_private_key_pem(
    *,
    env: Mapping[str, str],
    private_key_file: str | None = None,
) -> str:
    file_path = private_key_file or env.get(ENV_PRIVATE_KEY_FILE, "").strip()
    if file_path:
        try:
            return Path(file_path).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise GitHubAppAuthError(
                f"unable to read GitHub App private key file: {file_path}"
            ) from exc
    inline = env.get(ENV_PRIVATE_KEY, "")
    if inline.strip():
        return inline
    raise GitHubAppAuthError(
        f"missing GitHub App private key; set {ENV_PRIVATE_KEY} or {ENV_PRIVATE_KEY_FILE}"
    )


def build_config_from_env(
    *,
    env: Mapping[str, str] | None = None,
    app_id: str | None = None,
    app_slug: str | None = None,
    installation_id: int | None = None,
    private_key_file: str | None = None,
    profile_name: str | None = None,
    repo_allowlist_csv: str | None = None,
    api_base_url: str | None = None,
    allow_checks_write: bool = False,
    allow_actions_read: bool | None = None,
) -> GitHubAppConfig:
    """Build a validated GitHubAppConfig without reading any personal user PAT."""

    source = env if env is not None else os.environ
    resolved_app_id = (app_id or source.get(ENV_APP_ID, "")).strip()
    if not resolved_app_id:
        raise GitHubAppAuthError(f"missing GitHub App ID; set {ENV_APP_ID} or pass --app-id")

    if installation_id is not None:
        resolved_install_id = installation_id
    else:
        raw_install = source.get(ENV_INSTALLATION_ID, "").strip()
        try:
            resolved_install_id = int(raw_install)
        except ValueError as exc:
            raise GitHubAppAuthError(
                f"invalid or missing {ENV_INSTALLATION_ID}; expected a positive integer"
            ) from exc

    resolved_profile_name = (profile_name or source.get(ENV_PROFILE, "shadow")).strip()
    profile = get_profile(resolved_profile_name)

    raw_allowlist = (
        repo_allowlist_csv
        if repo_allowlist_csv is not None
        else source.get(ENV_REPO_ALLOWLIST, "")
    )
    allowlist = RepositoryAllowlist.from_csv(raw_allowlist)

    private_key_pem = _load_private_key_pem(env=source, private_key_file=private_key_file)
    resolved_api_base = (
        api_base_url or source.get(ENV_API_BASE_URL, DEFAULT_API_BASE_URL)
    ).strip()

    resolved_actions_read = (
        allow_actions_read
        if allow_actions_read is not None
        else source.get(ENV_ACTIONS_READ, "").strip().lower() in {"1", "true", "yes", "on"}
    )
    resolved_app_slug = app_slug if app_slug is not None else source.get(ENV_APP_SLUG)

    config = GitHubAppConfig(
        app_id=resolved_app_id,
        installation_id=resolved_install_id,
        private_key_pem=private_key_pem,
        repository_allowlist=allowlist,
        profile=profile,
        api_base_url=resolved_api_base,
        allow_checks_write=allow_checks_write,
        allow_actions_read=resolved_actions_read,
        app_slug=resolved_app_slug,
    )
    if config.profile.mutations_enabled and not config.app_slug:
        raise GitHubAppAuthError(
            f"missing GitHub App slug for active profile; set {ENV_APP_SLUG} or pass "
            "--app-slug for cross-restart commit-status idempotence"
        )
    return config


def _utc_iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


class BackgroundPollStatus:
    """Thread-safe metadata-only health state for the resident polling loop."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._last_sweep_status: str = "never_run"
        self._last_attempt_at: str | None = None
        self._last_success_at: str | None = None
        self._last_error_at: str | None = None
        self._last_error_type: str | None = None
        self._consecutive_failures: int = 0

    @property
    def is_initializing(self) -> bool:
        with self._lock:
            return self._last_sweep_status == "never_run"

    @property
    def is_degraded(self) -> bool:
        with self._lock:
            return self._consecutive_failures > 0

    @property
    def is_healthy(self) -> bool:
        with self._lock:
            return self._last_sweep_status == "ok" and self._consecutive_failures == 0

    def record_success(self) -> None:
        now = _utc_iso(self._clock())
        with self._lock:
            self._last_sweep_status = "ok"
            self._last_attempt_at = now
            self._last_success_at = now
            self._last_error_type = None
            self._consecutive_failures = 0

    def record_halted(self) -> None:
        now = _utc_iso(self._clock())
        with self._lock:
            self._last_sweep_status = "halted"
            self._last_attempt_at = now

    def record_error(self, error_type: str) -> int:
        now = _utc_iso(self._clock())
        cleaned = str(error_type or "UnknownError").strip()[:64]
        with self._lock:
            self._last_sweep_status = "error"
            self._last_attempt_at = now
            self._last_error_at = now
            self._last_error_type = cleaned
            self._consecutive_failures += 1
            return self._consecutive_failures

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "last_sweep_status": self._last_sweep_status,
                "last_attempt_at": self._last_attempt_at,
                "last_success_at": self._last_success_at,
                "last_error_at": self._last_error_at,
                "last_error_type": self._last_error_type,
                "consecutive_failures": self._consecutive_failures,
            }


_INCOMPLETE_PR_STATUSES = frozenset({"error", "head_moving"})


def _report_is_incomplete(report: PollSweepReport) -> bool:
    return any(
        repo.status == "error"
        or any(pr.status in _INCOMPLETE_PR_STATUSES for pr in repo.pr_results)
        for repo in report.repositories
    )


def run_background_poll_cycle(
    reconciler: Reconciler,
    poll_status: BackgroundPollStatus,
    *,
    err_stream: TextIO | None = None,
) -> None:
    """Execute one background polling sweep and record structured failure status."""

    target_err = err_stream if err_stream is not None else sys.stderr
    try:
        report = reconciler.poll_once()
    except Exception as exc:
        error_type = type(exc).__name__
        failures = poll_status.record_error(error_type)
        print(
            json.dumps(
                {
                    "event": "github_app_poll_error",
                    "error_type": error_type,
                    "consecutive_failures": failures,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=target_err,
        )
        return

    if report.halted:
        poll_status.record_halted()
        return

    if _report_is_incomplete(report):
        failures = poll_status.record_error("PartialSweepError")
        print(
            json.dumps(
                {
                    "event": "github_app_poll_partial_error",
                    "error_type": "PartialSweepError",
                    "consecutive_failures": failures,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=target_err,
        )
        return

    poll_status.record_success()


DEFAULT_WEBHOOK_REQUEST_TIMEOUT_SECONDS = 15.0


def create_webhook_http_server(
    reconciler: Reconciler,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    poll_status: BackgroundPollStatus | None = None,
    request_timeout_seconds: float = DEFAULT_WEBHOOK_REQUEST_TIMEOUT_SECONDS,
) -> ThreadingHTTPServer:
    """Create a stdlib ThreadingHTTPServer handling ``/healthz`` and ``/webhook``."""

    if not math.isfinite(request_timeout_seconds) or request_timeout_seconds <= 0:
        raise ValueError(
            f"request_timeout_seconds must be a finite positive number: {request_timeout_seconds!r}"
        )

    class _WebhookHandler(BaseHTTPRequestHandler):
        timeout = float(request_timeout_seconds)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Metadata-only silence in default server handler; never log raw headers/bodies.
            return

        def _read_bounded_body(self, content_length: int) -> bytes:
            """Read exact ``content_length`` bytes within ``request_timeout_seconds``."""

            if content_length == 0:
                return b""
            deadline = time.monotonic() + self.timeout
            chunks: list[bytes] = []
            remaining = content_length
            read_chunk = getattr(self.rfile, "read1", self.rfile.read)
            while remaining > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("webhook request body read deadline exceeded")
                self.connection.settimeout(left)
                chunk = read_chunk(min(remaining, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            self.connection.settimeout(self.timeout)
            return b"".join(chunks)

        def _send_json(
            self,
            status: int,
            payload: Mapping[str, Any],
            *,
            extra_headers: Mapping[str, str] | None = None,
        ) -> None:
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            if extra_headers:
                for header_name, header_val in extra_headers.items():
                    self.send_header(header_name, header_val)
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":
                halted = reconciler.client.token_provider.is_halted
                owner_action = reconciler.client.token_provider.owner_action
                if halted:
                    health_status = "halted"
                    http_status = 503
                elif poll_status is not None and poll_status.is_initializing:
                    health_status = "initializing"
                    http_status = 503
                elif poll_status is not None and (
                    poll_status.is_degraded or not poll_status.is_healthy
                ):
                    health_status = "degraded"
                    http_status = 503
                else:
                    health_status = "ok"
                    http_status = 200
                body: dict[str, Any] = {
                    "schema": "code_mower.githubAppHealth.v1",
                    "status": health_status,
                    "profile": reconciler.client.profile.name,
                    "allowlist_count": len(reconciler.client.allowlist.repositories),
                    "owner_action": owner_action.to_dict() if owner_action else None,
                }
                if poll_status is not None:
                    body["poll_loop"] = poll_status.to_dict()
                self._send_json(http_status, body)
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/webhook":
                self._send_json(404, {"error": "not_found"})
                return
            raw_len = self.headers.get("Content-Length", "")
            try:
                content_length = int(raw_len)
            except ValueError:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            if content_length < 0 or content_length > MAX_WEBHOOK_BYTES:
                self._send_json(413, {"error": "payload_too_large"})
                return

            try:
                raw_body = self._read_bounded_body(content_length)
            except TimeoutError:
                self.close_connection = True
                try:
                    self.connection.settimeout(min(self.timeout, 5.0))
                    self._send_json(408, {"error": "request_timeout"})
                except OSError:
                    pass
                return
            except OSError:
                self.close_connection = True
                return
            if len(raw_body) < content_length:
                self.close_connection = True
                try:
                    self._send_json(400, {"error": "incomplete_body"})
                except OSError:
                    pass
                return
            header_map = {k: v for k, v in self.headers.items()}
            try:
                result = reconciler.handle_webhook(header_map, raw_body)
            except WebhookVerificationError:
                self._send_json(401, {"error": "invalid_signature"})
                return
            except WebhookPayloadError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except GitHubAppRateLimitError as exc:
                extra_headers: dict[str, str] = {}
                payload: dict[str, Any] = {
                    "error": "rate_limited",
                    "retryable": True,
                    "upstream_status": exc.http_status,
                }
                if exc.retry_after_seconds is not None and exc.retry_after_seconds > 0:
                    retry_after_int = max(1, int(math.ceil(exc.retry_after_seconds)))
                    extra_headers["Retry-After"] = str(retry_after_int)
                    payload["retry_after_seconds"] = retry_after_int
                self._send_json(503, payload, extra_headers=extra_headers)
                return
            except (
                InstallationRevokedError,
                InstallationPermissionError,
                MutationsHaltedError,
            ) as exc:
                self._send_json(
                    503,
                    {
                        "status": "halted",
                        "owner_action": exc.diagnostic.to_dict(),
                    },
                )
                return
            except GitHubAppAuthError:
                self._send_json(503, {"error": "auth_unavailable", "retryable": True})
                return
            except (TaskDispatchError, GitHubAPIError) as exc:
                extra_headers = {}
                payload = {"error": "dispatch_failed", "retryable": True}
                if isinstance(exc, RateLimitExceededError) and exc.retry_after_seconds > 0:
                    retry_after_int = max(1, int(math.ceil(exc.retry_after_seconds)))
                    extra_headers["Retry-After"] = str(retry_after_int)
                    payload["error"] = "rate_limited"
                    payload["retry_after_seconds"] = retry_after_int
                self._send_json(503, payload, extra_headers=extra_headers)
                return

            status_code = 503 if result.status == "halted" else 200
            self._send_json(status_code, result.to_dict())

    return ThreadingHTTPServer((host, port), _WebhookHandler)


def _add_common_app_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--app-id", default=None, help=f"GitHub App ID (env: {ENV_APP_ID})")
    parser.add_argument(
        "--app-slug",
        default=None,
        help=(
            "GitHub App URL slug (e.g. code-mower-gate) used to derive <app-slug>[bot] "
            "for cross-restart commit-status idempotence in active mode "
            f"(env: {ENV_APP_SLUG})"
        ),
    )
    parser.add_argument(
        "--installation-id",
        type=int,
        default=None,
        help=f"GitHub App installation ID (env: {ENV_INSTALLATION_ID})",
    )
    parser.add_argument(
        "--private-key-file",
        default=None,
        help=f"Path to GitHub App PEM private key (env: {ENV_PRIVATE_KEY_FILE})",
    )
    parser.add_argument(
        "--profile",
        choices=("shadow", "active"),
        default=None,
        help=f"Permission posture: shadow (read-only) or active (env: {ENV_PROFILE})",
    )
    parser.add_argument(
        "--repo-allowlist",
        default=None,
        help=f"Comma-separated owner/repo allowlist (env: {ENV_REPO_ALLOWLIST})",
    )
    parser.add_argument(
        "--api-base-url",
        default=None,
        help=f"GitHub API base URL (env: {ENV_API_BASE_URL})",
    )
    parser.add_argument(
        "--checkpoint-file",
        default=None,
        help="Optional metadata-only JSON checkpoint path (omitted for zero-disk mode)",
    )
    parser.add_argument(
        "--callback-url",
        default=None,
        help=f"Optional HTTPS callback URL for pluggable task dispatch (env: {ENV_CALLBACK_URL})",
    )
    parser.add_argument(
        "--actions-read",
        action="store_true",
        default=None,
        help=(
            "Opt in to optional actions: read for attesting legacy local-audit-publication.yml "
            f"workflow comments via /actions/runs/{{run_id}} (env: {ENV_ACTIONS_READ})"
        ),
    )
    parser.add_argument(
        "--trusted-audit-app-slug",
        action="append",
        default=None,
        help=(
            "Dedicated external reviewer GitHub App slug(s) trusted for code-mower/audit/<lane> "
            "check runs via app.slug (repeatable or comma-separated; github-actions forbidden; "
            "commit statuses require --trusted-audit-creator; "
            f"env: {ENV_TRUSTED_AUDIT_APP_SLUGS})"
        ),
    )
    parser.add_argument(
        "--trusted-audit-creator",
        action="append",
        default=None,
        help=(
            "Dedicated external reviewer bot login(s) trusted for code-mower/audit/<lane> "
            "commit statuses via creator.login (repeatable or comma-separated; "
            f"github-actions[bot] forbidden; env: {ENV_TRUSTED_AUDIT_CREATORS})"
        ),
    )
    parser.add_argument(
        "--owner-login",
        action="append",
        default=None,
        help=(
            "Repository owner GitHub login(s) whose exact-HEAD APPROVED PR review unblocks "
            "protected-path and test-integrity guardrails (repeatable or comma-separated; "
            f"env: {ENV_OWNER_LOGINS})"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-mower github-app",
        description="DB-free GitHub App service credentials and deterministic event reconciliation.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    reconcile_parser = subparsers.add_parser(
        "reconcile",
        help="Run polling-first reconciliation over allowlisted repositories.",
    )
    _add_common_app_args(reconcile_parser)
    reconcile_parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single deterministic polling reconciliation pass and exit.",
    )
    reconcile_parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass cached ETag on this sweep to force full open-PR evaluation.",
    )
    reconcile_parser.add_argument(
        "--repo",
        action="append",
        default=None,
        help="Optional subset repository (must be in allowlist). May be repeated.",
    )
    reconcile_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    serve_parser = subparsers.add_parser(
        "serve",
        help="Run resident webhook receiver with mandatory periodic polling sweeps.",
    )
    _add_common_app_args(serve_parser)
    serve_parser.add_argument("--host", default="0.0.0.0", help="HTTP bind host.")
    serve_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"HTTP bind port (env: {ENV_PORT} or {ENV_CLOUD_PORT}, default: 8080).",
    )
    serve_parser.add_argument(
        "--poll-interval-seconds",
        type=int,
        default=None,
        help=f"Periodic polling sweep interval in seconds (env: {ENV_POLL_INTERVAL}, default: 120).",
    )
    serve_parser.add_argument(
        "--webhook-secret",
        default=None,
        help=f"GitHub webhook HMAC secret (env: {ENV_WEBHOOK_SIGNING_KEY}).",
    )

    profile_parser = subparsers.add_parser(
        "profile-check",
        help="Print least-privilege profile permissions and ADR #1146 addendum.",
    )
    profile_parser.add_argument(
        "--profile",
        choices=("shadow", "active"),
        default="shadow",
        help="Profile to inspect.",
    )
    profile_parser.add_argument("--json", action="store_true", help="Emit JSON output.")

    health_parser = subparsers.add_parser(
        "healthcheck",
        help="Probe the local /healthz endpoint on the active serving port.",
    )
    health_parser.add_argument("--host", default="127.0.0.1", help="Healthcheck target host.")
    health_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Optional explicit port (defaults to PID 1 --port, env port, or 8080).",
    )
    health_parser.add_argument(
        "--timeout",
        type=float,
        default=3.0,
        help="Probe timeout in seconds (default: 3.0).",
    )

    return parser


def _build_reconciler_from_args(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str] | None = None,
    webhook_secret: str | None = None,
) -> Reconciler:
    source = env if env is not None else os.environ
    config = build_config_from_env(
        env=source,
        app_id=args.app_id,
        app_slug=args.app_slug,
        installation_id=args.installation_id,
        private_key_file=args.private_key_file,
        profile_name=args.profile,
        repo_allowlist_csv=args.repo_allowlist,
        api_base_url=args.api_base_url,
        allow_actions_read=True if args.actions_read else None,
    )
    trusted_app_slugs, trusted_creators, owner_logins = resolve_reconciler_identities(
        env=source,
        trusted_audit_app_slugs=args.trusted_audit_app_slug,
        trusted_audit_creators=args.trusted_audit_creator,
        owner_logins=args.owner_login,
    )
    token_provider = InstallationTokenProvider(config)
    client = GitHubAppClient(token_provider)
    checkpoint = (
        ReconciliationCheckpoint.load(Path(args.checkpoint_file))
        if args.checkpoint_file
        else ReconciliationCheckpoint()
    )
    callback_url = (args.callback_url or source.get(ENV_CALLBACK_URL, "")).strip()
    dispatcher: TaskDispatcher | None = (
        HttpCallbackTaskDispatcher(callback_url) if callback_url else None
    )
    return Reconciler(
        client,
        webhook_secret=webhook_secret,
        dispatcher=dispatcher,
        checkpoint=checkpoint,
        trusted_audit_app_slugs=trusted_app_slugs,
        trusted_audit_creators=trusted_creators,
        owner_logins=owner_logins,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    reconciler: Reconciler | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    source = env if env is not None else os.environ

    if args.subcommand == "healthcheck":
        try:
            probe_port = resolve_healthcheck_port(args.port, env=source)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        healthy = run_healthcheck_probe(
            host=args.host,
            port=probe_port,
            timeout=max(0.1, float(args.timeout)),
        )
        return 0 if healthy else 1

    if args.subcommand == "profile-check":
        profile = get_profile(args.profile)
        report = {
            "schema": "code_mower.githubAppProfileCheck.v1",
            "profile": profile.to_dict(),
            "addendum": dict(DB_FREE_POST_BOUNDED_STATUS_ADDENDUM),
        }
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(f"profile: {profile.name} (mutations_enabled={profile.mutations_enabled})")
            print(f"required_permissions: {dict(profile.required_permissions)}")
            print(f"allowed_mutations: {sorted(profile.allowed_mutations)}")
            print(f"allows_merge: {profile.allows_merge}")
        return 0

    if args.subcommand == "reconcile":
        if not args.once:
            print(
                "error: reconcile requires --once for deterministic single-shot execution "
                "(use 'serve' for resident polling + webhooks)",
                file=sys.stderr,
            )
            return 2
        try:
            active_reconciler = reconciler or _build_reconciler_from_args(args, env=source)
            report = active_reconciler.poll_once(repos=args.repo, force=args.force)
        except (
            GitHubAppAuthError,
            PermissionProfileError,
            RepositoryNotAllowedError,
            TaskDispatchError,
            ValueError,
        ) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        payload = report.to_dict()
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(
                f"github-app reconcile --once: profile={report.profile} "
                f"repos={len(report.repositories)} halted={report.halted}"
            )
            if report.owner_action is not None:
                print(f"owner_action: {report.owner_action.owner_action}", file=sys.stderr)
        if report.halted:
            return 2
        if _report_is_incomplete(report):
            return 1
        return 0

    if args.subcommand == "serve":
        secret = (args.webhook_secret or source.get(ENV_WEBHOOK_SIGNING_KEY, "")).strip()
        if not secret:
            print(
                f"error: missing webhook secret; set {ENV_WEBHOOK_SIGNING_KEY} or pass --webhook-secret",
                file=sys.stderr,
            )
            return 2
        raw_poll_interval = (
            str(args.poll_interval_seconds)
            if args.poll_interval_seconds is not None
            else source.get(ENV_POLL_INTERVAL, "120")
        )
        try:
            poll_interval = int(raw_poll_interval.strip())
        except ValueError:
            print(
                f"error: invalid {ENV_POLL_INTERVAL}; expected an integer >= 10",
                file=sys.stderr,
            )
            return 2
        if poll_interval < 10:
            print("error: --poll-interval-seconds must be >= 10", file=sys.stderr)
            return 2
        try:
            serve_port = resolve_serve_port(args.port, env=source)
            active_reconciler = reconciler or _build_reconciler_from_args(
                args,
                env=source,
                webhook_secret=secret,
            )
        except (
            GitHubAppAuthError,
            PermissionProfileError,
            RepositoryNotAllowedError,
            TaskDispatchError,
            ValueError,
        ) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        stop_event = threading.Event()
        poll_status = BackgroundPollStatus()
        try:
            server = create_webhook_http_server(
                active_reconciler,
                host=args.host,
                port=serve_port,
                poll_status=poll_status,
            )
        except OSError as exc:
            print(
                f"error: failed to bind webhook server on {args.host}:{serve_port}: {exc}",
                file=sys.stderr,
            )
            return 2

        def _poll_loop() -> None:
            while not stop_event.is_set():
                run_background_poll_cycle(active_reconciler, poll_status)
                stop_event.wait(poll_interval)

        poller = threading.Thread(target=_poll_loop, name="github-app-poller", daemon=True)
        poller.start()

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop_event.set()
            server.server_close()
        return 0

    return 2
