"""GitHub App service credentials: RS256 JWT minting, token cache, and revocation halt.

Zero personal access tokens (PATs) are read or accepted. Authentication uses
only GitHub App RS256 JWTs exchanged for short-lived installation access tokens
cached in memory and proactively refreshed before expiry.

On revocation, suspension, or 401/403/404 credential failures, mutations halt
immediately and surface one deduplicated owner-action diagnostic.
"""

from __future__ import annotations

import base64
import email.utils
import hashlib
import http.client
import json
import math
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from .profiles import (
    PROFILE_SHADOW,
    PermissionProfile,
    is_owner_wildcard,
    is_valid_repo_allowlist_entry,
    is_valid_repo_slug,
    validate_granted_permissions,
)

GITHUB_API_VERSION = "2022-11-28"
DEFAULT_API_BASE_URL = "https://api.github.com"
MIN_JWT_TTL_SECONDS = 60
MAX_JWT_TTL_SECONDS = 600
DEFAULT_JWT_TTL_SECONDS = 540
DEFAULT_JWT_CLOCK_SKEW_SECONDS = 60
DEFAULT_REFRESH_SKEW_SECONDS = 300
DEFAULT_AUTH_SECONDARY_RATE_LIMIT_SECONDS = 60.0
MAX_PRIVATE_KEY_BYTES = 32_768
MAX_AUTH_RESPONSE_BYTES = 1_048_576
DEFAULT_CLONE_TOKEN_TIMEOUT_SECONDS = 5.0
# Ephemeral single-repo tokens (worker clone and auto-merge) are minted uncached per repo.
# Control-plane get_token() NEVER requests contents: write (and omits contents unless explicitly
# opted into allow_contents_read on active_pr_ops); installations lacking single-repo permissions
# fail soft here without halting control-plane operations.
_WORKER_CLONE_REQUEST_PERMISSIONS: Mapping[str, str] = MappingProxyType(
    {"contents": "read", "pull_requests": "read"}
)
_WORKER_CLONE_ALLOWED_PERMISSIONS: Mapping[str, str] = MappingProxyType(
    {"contents": "read", "pull_requests": "read", "metadata": "read"}
)
_AUTO_MERGE_REQUEST_PERMISSIONS: Mapping[str, str] = MappingProxyType(
    {"contents": "write", "pull_requests": "write", "metadata": "read"}
)
_AUTO_MERGE_REQUIRED_PERMISSIONS: Mapping[str, str] = MappingProxyType(
    {"contents": "write", "pull_requests": "write"}
)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_APP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_APP_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?(?:\[bot\])?$")
# Built dynamically so static secret-pattern scanners do not false-positive on the parser.
_PEM_HEADER_RE = re.compile(
    r"-----" + r"BEGIN (?:RSA )?PRIVATE KEY" + r"-----",
)
_PEM_FOOTER_RE = re.compile(
    r"-----" + r"END (?:RSA )?PRIVATE KEY" + r"-----",
)


class GitHubAppAuthError(RuntimeError):
    """Base error for GitHub App credential and authorization failures."""


class GitHubAppRateLimitError(GitHubAppAuthError):
    """Raised when GitHub rate-limits installation token exchange (transient, non-halting)."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int,
        retry_after_seconds: float | None = None,
        installation_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.retry_after_seconds = retry_after_seconds
        self.installation_id = installation_id


class RepositoryNotAllowedError(GitHubAppAuthError):
    """Raised when an operation targets a repository outside the owner allowlist."""


class InstallationPermissionError(GitHubAppAuthError):
    """Raised when installation token permissions violate the configured profile."""

    def __init__(self, message: str, *, diagnostic: OwnerActionDiagnostic) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic


class InstallationRevokedError(GitHubAppAuthError):
    """Raised when installation credentials are revoked, suspended, or rejected."""

    def __init__(self, message: str, *, diagnostic: OwnerActionDiagnostic) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic


class MutationsHaltedError(GitHubAppAuthError):
    """Raised when a mutation or token fetch is attempted after a fail-closed halt."""

    def __init__(self, diagnostic: OwnerActionDiagnostic) -> None:
        super().__init__(
            f"GitHub App mutations halted ({diagnostic.reason}): {diagnostic.owner_action}"
        )
        self.diagnostic = diagnostic


@dataclass(frozen=True)
class OwnerActionDiagnostic:
    """Single bounded, metadata-only owner-action diagnostic (no tokens or secrets)."""

    reason: str
    app_id: str
    installation_id: int
    owner_action: str
    observed_at: str
    dedupe_key: str
    http_status: int | None = None
    endpoint: str = ""
    schema: str = "code_mower.githubAppOwnerAction.v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "reason": self.reason,
            "app_id": self.app_id,
            "installation_id": self.installation_id,
            "http_status": self.http_status,
            "endpoint": self.endpoint,
            "owner_action": self.owner_action,
            "observed_at": self.observed_at,
            "dedupe_key": self.dedupe_key,
        }


def _utc_iso(timestamp: float) -> str:
    return (
        datetime.fromtimestamp(timestamp, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_github_timestamp(raw: str) -> datetime:
    text = str(raw or "").strip()
    if not text:
        raise GitHubAppAuthError("installation token response missing expires_at timestamp")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GitHubAppAuthError("installation token expires_at timestamp is invalid") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _validate_api_base_url(url: str) -> str:
    cleaned = str(url or "").strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme == "https" and parsed.netloc:
        return cleaned
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
        return cleaned
    raise GitHubAppAuthError(
        "GitHub API base URL must use https (or localhost for local testing)"
    )


def normalize_repo_slug(repo: str) -> str:
    """Validate and normalize a concrete ``owner/repo`` repository slug."""

    raw = str(repo or "")
    if not is_valid_repo_slug(raw):
        raise RepositoryNotAllowedError(f"invalid repository slug: {repo!r}")
    return raw.strip().lower()


def normalize_repo_allowlist_entry(entry: str) -> str:
    """Validate and normalize a concrete ``owner/repo`` slug or ``owner/*`` wildcard."""

    raw = str(entry or "")
    if not is_valid_repo_allowlist_entry(raw):
        raise RepositoryNotAllowedError(f"invalid repository allowlist entry: {entry!r}")
    return raw.strip().lower()


@dataclass(frozen=True)
class RepositoryAllowlist:
    """Explicit owner-controlled repository allowlist (fail closed when empty)."""

    repositories: tuple[str, ...]

    def __post_init__(self) -> None:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in self.repositories:
            entry = normalize_repo_allowlist_entry(raw)
            if entry not in seen:
                seen.add(entry)
                normalized.append(entry)
        if not normalized:
            raise RepositoryNotAllowedError(
                "repository_allowlist must contain at least one owner/repo or owner/* entry"
            )
        object.__setattr__(self, "repositories", tuple(normalized))

    @classmethod
    def from_csv(cls, raw: str) -> RepositoryAllowlist:
        entries = tuple(item.strip() for item in str(raw or "").split(",") if item.strip())
        return cls(entries)

    @property
    def concrete_repositories(self) -> tuple[str, ...]:
        return tuple(e for e in self.repositories if not is_owner_wildcard(e))

    @property
    def wildcard_owners(self) -> frozenset[str]:
        return frozenset(e.split("/", 1)[0] for e in self.repositories if is_owner_wildcard(e))

    @property
    def has_wildcards(self) -> bool:
        return any(is_owner_wildcard(e) for e in self.repositories)

    def contains(self, repo: str) -> bool:
        try:
            slug = normalize_repo_slug(repo)
        except RepositoryNotAllowedError:
            return False
        return slug in self.repositories or slug.split("/", 1)[0] in self.wildcard_owners

    def matches_via_wildcard(self, repo: str) -> bool:
        """Return True iff ``repo`` is allowed solely through an ``owner/*`` wildcard entry."""
        try:
            slug = normalize_repo_slug(repo)
        except RepositoryNotAllowedError:
            return False
        return slug not in self.repositories and slug.split("/", 1)[0] in self.wildcard_owners

    def assert_allowed(self, repo: str) -> str:
        slug = normalize_repo_slug(repo)
        if not (slug in self.repositories or slug.split("/", 1)[0] in self.wildcard_owners):
            raise RepositoryNotAllowedError(f"repository {slug!r} is outside the configured allowlist")
        return slug

    def assert_allowed_entry(self, entry: str) -> str:
        normalized = normalize_repo_allowlist_entry(entry)
        if is_owner_wildcard(normalized):
            if normalized not in self.repositories:
                raise RepositoryNotAllowedError(f"repository wildcard {normalized!r} is outside the configured allowlist")
            return normalized
        return self.assert_allowed(normalized)

    def single_owner(self) -> str | None:
        owners = {entry.split("/", 1)[0] for entry in self.repositories}
        return next(iter(owners)) if len(owners) == 1 else None

    def single_owner_repo_names(self) -> tuple[str, ...] | None:
        """Return short repo names when all allowlisted repos are concrete and share one owner."""
        if self.has_wildcards or self.single_owner() is None:
            return None
        return tuple(slug.split("/", 1)[1] for slug in self.repositories)


class RS256Signer(Protocol):
    """Callable signing interface for RS256 JWT signing (PEM, KMS, or test double)."""

    def __call__(self, signing_input: bytes) -> bytes: ...


def _validate_pem_key(private_key_pem: str) -> bytes:
    if not isinstance(private_key_pem, str) or not private_key_pem.strip():
        raise GitHubAppAuthError("GitHub App private key PEM is missing or empty")
    normalized = private_key_pem.replace("\\n", "\n").strip() + "\n"
    raw = normalized.encode("utf-8")
    if len(raw) > MAX_PRIVATE_KEY_BYTES:
        raise GitHubAppAuthError("GitHub App private key exceeds maximum permitted size")
    if not (_PEM_HEADER_RE.search(normalized) and _PEM_FOOTER_RE.search(normalized)):
        raise GitHubAppAuthError("GitHub App private key must be a valid RSA/PKCS#8 PEM block")
    return raw


def _sign_rs256_cryptography(signing_input: bytes, pem_bytes: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    try:
        key = serialization.load_pem_private_key(pem_bytes, password=None)
    except Exception as exc:  # pragma: no cover - defensive crypto error boundary
        raise GitHubAppAuthError("failed to parse GitHub App PEM private key") from exc
    if not isinstance(key, rsa.RSAPrivateKey):
        raise GitHubAppAuthError("GitHub App private key must be an RSA key for RS256")
    try:
        return key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    except Exception as exc:  # pragma: no cover - defensive crypto error boundary
        raise GitHubAppAuthError("RS256 signing with cryptography backend failed") from exc


def _sign_rs256_openssl(signing_input: bytes, pem_bytes: bytes, *, timeout_seconds: float = 15.0) -> bytes:
    """Zero-disk RS256 signing via POSIX /dev/fd anonymous pipe to openssl.

    Starts ``openssl`` before feeding ``pem_bytes`` through a daemon writer
    thread so pipe-buffer limits can never deadlock even on small OS pipes.
    """

    if os.name != "posix":
        raise GitHubAppAuthError(
            "openssl pipe signing requires POSIX; install code-mower[github-app] for cryptography"
        )
    read_fd, write_fd = os.pipe()
    end = time.monotonic() + max(0.01, float(timeout_seconds))
    writer_thread: threading.Thread | None = None
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            ["openssl", "dgst", "-sha256", "-sign", f"/dev/fd/{read_fd}"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(read_fd,),
        )
        # Close parent's copy of the read end now that child inherited it.
        os.close(read_fd)
        read_fd = -1

        fd_to_write = write_fd
        write_fd = -1

        def _feed_key() -> None:
            try:
                written = 0
                view = memoryview(pem_bytes)
                while written < len(pem_bytes):
                    chunk = os.write(fd_to_write, view[written:])
                    if chunk <= 0:
                        break
                    written += chunk
            except OSError:
                # Child may exit early on invalid PEM; return code check below handles failure.
                pass
            finally:
                try:
                    os.close(fd_to_write)
                except OSError:
                    pass

        writer_thread = threading.Thread(target=_feed_key, name="openssl-key-feeder", daemon=True)
        writer_thread.start()

        stdout, _stderr = proc.communicate(input=signing_input, timeout=max(0.01, end - time.monotonic()))
    except FileNotFoundError as exc:
        raise GitHubAppAuthError(
            "neither 'cryptography' nor 'openssl' is available for RS256 JWT signing; "
            "install code-mower[github-app]"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        if proc is not None:
            proc.kill()
            try:
                proc.communicate(timeout=max(0.01, min(0.05, end - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
        raise GitHubAppAuthError("openssl RS256 signing timed out") from exc
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        if read_fd >= 0:
            os.close(read_fd)
        if writer_thread is not None:
            writer_thread.join(timeout=max(0.01, min(0.1, end - time.monotonic())))

    if proc is None or proc.returncode != 0 or not stdout:
        raise GitHubAppAuthError("openssl RS256 signing failed for GitHub App private key")
    return stdout


def sign_rs256(
    signing_input: bytes,
    private_key_pem: str,
    *,
    backend: str = "auto",
    timeout_seconds: float = 15.0,
) -> bytes:
    """Sign ``signing_input`` with RS256 using cryptography (preferred) or zero-disk openssl."""

    pem_bytes = _validate_pem_key(private_key_pem)
    selected = str(backend or "auto").strip().lower()
    if selected not in {"auto", "cryptography", "openssl"}:
        raise GitHubAppAuthError(f"unsupported RS256 signing backend: {backend!r}")

    if selected in {"auto", "cryptography"}:
        try:
            return _sign_rs256_cryptography(signing_input, pem_bytes)
        except ModuleNotFoundError:
            if selected == "cryptography":
                raise GitHubAppAuthError(
                    "cryptography package is not installed; install code-mower[github-app]"
                ) from None

    return _sign_rs256_openssl(signing_input, pem_bytes, timeout_seconds=timeout_seconds)


def mint_app_jwt(
    app_id: str,
    private_key_pem: str = "",
    *,
    now: int | float | None = None,
    ttl_seconds: int = DEFAULT_JWT_TTL_SECONDS,
    clock_skew_seconds: int = DEFAULT_JWT_CLOCK_SKEW_SECONDS,
    signer: RS256Signer | None = None,
    backend: str = "auto",
    timeout_seconds: float = 15.0,
) -> str:
    """Mint a GitHub App RS256 JWT compliant with GitHub's 10-minute ceiling."""

    cleaned_app_id = str(app_id or "").strip()
    if not _APP_ID_RE.match(cleaned_app_id):
        raise GitHubAppAuthError(f"invalid GitHub App ID: {app_id!r}")
    if (
        type(ttl_seconds) is not int
        or not MIN_JWT_TTL_SECONDS <= ttl_seconds <= MAX_JWT_TTL_SECONDS
    ):
        raise GitHubAppAuthError(
            f"jwt_ttl_seconds must be an integer between {MIN_JWT_TTL_SECONDS} "
            f"and {MAX_JWT_TTL_SECONDS}"
        )
    if type(clock_skew_seconds) is not int or not 0 <= clock_skew_seconds <= 120:
        raise GitHubAppAuthError("clock_skew_seconds must be an integer between 0 and 120")

    current_ts = int(time.time() if now is None else now)
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {
        "iat": current_ts - clock_skew_seconds,
        "exp": current_ts + ttl_seconds,
        "iss": cleaned_app_id,
    }
    header_b64 = _b64url_encode(
        json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    payload_b64 = _b64url_encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

    if signer is not None:
        signature = signer(signing_input)
        if not isinstance(signature, (bytes, bytearray)) or not signature:
            raise GitHubAppAuthError("custom RS256 signer returned an empty signature")
        sig_bytes = bytes(signature)
    else:
        sig_bytes = sign_rs256(signing_input, private_key_pem, backend=backend, timeout_seconds=timeout_seconds)

    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig_bytes)}"


@dataclass(frozen=True, repr=False)
class InstallationToken:
    """Short-lived GitHub App installation access token (held in memory only)."""

    token: str = field(repr=False)
    expires_at: datetime
    permissions: Mapping[str, str]
    repository_selection: str = "selected"
    repositories: tuple[str, ...] = ()
    installation_id: int | None = None

    def is_expiring(self, *, now: datetime, refresh_skew_seconds: int) -> bool:
        remaining = (self.expires_at - now).total_seconds()
        return remaining <= refresh_skew_seconds

    def __repr__(self) -> str:
        return (
            f"InstallationToken(expires_at={self.expires_at.isoformat()!r}, "
            f"permissions={dict(self.permissions)!r}, "
            f"repository_selection={self.repository_selection!r})"
        )


@dataclass(frozen=True)
class RawHttpResponse:
    """Minimal transport response used by auth and API clients."""

    status: int
    headers: Mapping[str, str]
    body: bytes


HttpTransport = Callable[[str, str, Mapping[str, str], bytes | None, float], RawHttpResponse]


class _RejectRedirectsHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler that never follows HTTP 3xx responses."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        del req, fp, code, msg, headers, newurl
        return None


class _DeadlineSock:
    """Socket wrapper tightening SO_RCVTIMEO/SO_SNDTIMEO to an absolute monotonic deadline."""
    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock, self._deadline, self._io_refs, self._closed = sock, deadline, 0, False
    def _tighten(self) -> None:
        if (rem := self._deadline - time.monotonic()) <= 0: raise TimeoutError("deadline exceeded")  # noqa: E701
        self._sock.settimeout(rem)
    def recv(self, n: int, *a: Any) -> bytes: self._tighten(); return self._sock.recv(n, *a)  # noqa: E702, E704
    def recv_into(self, buf: Any, *a: Any) -> int: self._tighten(); return self._sock.recv_into(buf, *a)  # noqa: E702, E704
    def send(self, data: Any, *a: Any) -> int: self._tighten(); return self._sock.send(data, *a)  # noqa: E702, E704
    def sendall(self, data: Any, *a: Any) -> None:
        view = memoryview(data)
        while view:
            self._tighten()
            if (n := self._sock.send(view, *a)) <= 0: raise OSError("socket send returned 0")  # noqa: E701
            view = view[n:]
    def makefile(self, *a: Any, **kw: Any) -> Any: return socket.socket.makefile(self, *a, **kw)  # type: ignore[arg-type]  # noqa: E704
    def _decref_socketios(self) -> None:
        if self._io_refs > 0: self._io_refs -= 1  # noqa: E701
        if self._closed and self._io_refs <= 0: self._sock.close()  # noqa: E701
    def close(self) -> None:
        self._closed = True
        if self._io_refs <= 0: self._sock.close()  # noqa: E701
    def __getattr__(self, name: str) -> Any: return getattr(self._sock, name)  # noqa: E704


_DNS_SLOTS = threading.BoundedSemaphore(4)
def _resolve_addrs_deadline(host: str, port: int, deadline: float, *, monotonic: Callable[[], float] = time.monotonic) -> list[Any]:
    if (rem := deadline - monotonic()) <= 0: raise TimeoutError("deadline exceeded")  # noqa: E701
    if not _DNS_SLOTS.acquire(timeout=rem): raise TimeoutError("DNS resolution pool saturated")  # noqa: E701
    done, box = threading.Event(), []
    def _lookup() -> None:
        try: box.append((socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM), None))  # noqa: E701
        except BaseException as exc: box.append((None, exc))  # noqa: E701
        finally: done.set(); _DNS_SLOTS.release()  # noqa: E701, E702
    try: threading.Thread(target=_lookup, name="cm-auth-dns", daemon=True).start()  # noqa: E701
    except BaseException: _DNS_SLOTS.release(); raise  # noqa: E701, E702
    if (rem := deadline - monotonic()) <= 0 or not done.wait(timeout=rem): raise TimeoutError("DNS resolution exceeded deadline")  # noqa: E701
    if deadline - monotonic() <= 0: raise TimeoutError("deadline exceeded")  # noqa: E701
    addrs, err = box[0]
    if err is not None: raise err  # noqa: E701
    return addrs
def _connect_tcp_deadline(host: str, port: int, deadline: float, source_address: Any = None, *, monotonic: Callable[[], float] = time.monotonic) -> socket.socket:
    last_err: OSError | None = None
    for af, socktype, proto, _canon, sa in _resolve_addrs_deadline(host, port, deadline, monotonic=monotonic):
        if (rem := deadline - monotonic()) <= 0: raise TimeoutError("deadline exceeded")  # noqa: E701
        sock: socket.socket | None = None
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(rem)
            if source_address: sock.bind(source_address)  # noqa: E701
            sock.connect(sa)
            if deadline - monotonic() <= 0: sock.close(); raise TimeoutError("deadline exceeded")  # noqa: E701, E702
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None: sock.close()  # noqa: E701
    raise last_err if last_err is not None else OSError("getaddrinfo returns an empty list")


def _open_no_redirect(request: urllib.request.Request, *, timeout: float, deadline: float | None = None) -> Any:
    """Open an HTTP request without following redirects, bounded by an absolute deadline."""
    eff_deadline = (time.monotonic() + max(0.01, float(timeout))) if deadline is None else deadline
    class _HTTPConn(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = _DeadlineSock(_connect_tcp_deadline(self.host, self.port, eff_deadline, self.source_address), eff_deadline)
            if self._tunnel_host: self._tunnel()  # noqa: E701
    class _HTTPSConn(http.client.HTTPSConnection):
        def connect(self) -> None:
            raw: Any = _connect_tcp_deadline(self.host, self.port, eff_deadline, self.source_address)
            try:
                if self._tunnel_host:
                    self.sock = _DeadlineSock(raw, eff_deadline); self._tunnel(); raw = self.sock._sock  # noqa: E702
                if (rem := eff_deadline - time.monotonic()) <= 0: raise TimeoutError("deadline exceeded")  # noqa: E701
                raw.settimeout(rem)
                raw = self._context.wrap_socket(raw, server_hostname=self._tunnel_host or self.host, do_handshake_on_connect=False)
                if (rem := eff_deadline - time.monotonic()) <= 0: raise TimeoutError("deadline exceeded")  # noqa: E701
                raw.settimeout(rem); raw.do_handshake()  # noqa: E702
                if eff_deadline - time.monotonic() <= 0: raise TimeoutError("deadline exceeded")  # noqa: E701
                self.sock = _DeadlineSock(raw, eff_deadline)
            except BaseException:
                raw.close(); self.sock = None; raise  # noqa: E702
    class _HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request) -> Any: return self.do_open(_HTTPConn, req)  # noqa: E704
    class _HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> Any: return self.do_open(_HTTPSConn, req, context=self._context)  # noqa: E704
    return urllib.request.build_opener(_HTTPHandler(), _HTTPSHandler(), _RejectRedirectsHandler()).open(request, timeout=max(0.01, eff_deadline - time.monotonic()))


def _read_bounded_deadline(stream: Any, *, max_bytes: int, deadline: float, monotonic: Callable[[], float] = time.monotonic) -> bytes:
    buf, fp = bytearray(), getattr(stream, "fp", None)
    raw_sock = getattr(getattr(fp, "raw", None) or getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
    read_fn = getattr(stream, "read1", None) or (getattr(fp, "read1", None) if isinstance(stream, urllib.error.HTTPError) else None) or stream.read
    while len(buf) < max_bytes:
        if (rem := deadline - monotonic()) <= 0: raise GitHubAppAuthError("GitHub auth transport exceeded timeout budget")  # noqa: E701
        if raw_sock is not None:
            with suppress(Exception): raw_sock.settimeout(rem)  # noqa: E701
        chunk = read_fn(min(8192, max_bytes - len(buf)))
        if deadline - monotonic() <= 0: raise GitHubAppAuthError("GitHub auth transport exceeded timeout budget")  # noqa: E701
        if not chunk: break  # noqa: E701
        buf.extend(chunk)
    return bytes(buf)


def default_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> RawHttpResponse:
    """Stdlib urllib transport with fail-closed redirect rejection and bounded reads."""

    request = urllib.request.Request(
        url,
        data=body,
        headers=dict(headers),
        method=method,
    )
    eff_timeout = max(0.01, float(timeout))
    deadline = time.monotonic() + eff_timeout
    try:
        with _open_no_redirect(request, timeout=eff_timeout, deadline=deadline) as response:
            raw = _read_bounded_deadline(response, max_bytes=MAX_AUTH_RESPONSE_BYTES + 1, deadline=deadline)
            if len(raw) > MAX_AUTH_RESPONSE_BYTES:
                raise GitHubAppAuthError("GitHub auth response exceeded byte limit")
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            return RawHttpResponse(status=int(response.status), headers=resp_headers, body=raw)
    except urllib.error.HTTPError as exc:
        try:
            raw = _read_bounded_deadline(exc, max_bytes=MAX_AUTH_RESPONSE_BYTES, deadline=deadline)
            resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return RawHttpResponse(status=int(exc.code), headers=resp_headers, body=raw)
        except (TimeoutError, OSError, http.client.HTTPException) as read_exc:
            raise GitHubAppAuthError(
                f"GitHub auth transport read error: {type(read_exc).__name__}"
            ) from read_exc
        finally:
            exc.close()
    except urllib.error.URLError as exc:
        raise GitHubAppAuthError(f"GitHub auth transport error: {exc.reason}") from exc
    except (TimeoutError, OSError, http.client.HTTPException) as exc:
        raise GitHubAppAuthError(f"GitHub auth transport error: {type(exc).__name__}") from exc


@dataclass(frozen=True, repr=False)
class GitHubAppConfig:
    """Configuration for a GitHub App installation service identity."""

    app_id: str
    installation_id: int | None = None
    private_key_pem: str = field(default="", repr=False)
    repository_allowlist: RepositoryAllowlist = field(default=None)  # type: ignore[assignment]
    profile: PermissionProfile = PROFILE_SHADOW
    api_base_url: str = DEFAULT_API_BASE_URL
    jwt_ttl_seconds: int = DEFAULT_JWT_TTL_SECONDS
    refresh_skew_seconds: int = DEFAULT_REFRESH_SKEW_SECONDS
    allow_checks_write: bool = False
    allow_actions_read: bool = False
    signing_backend: str = "auto"
    app_slug: str | None = None
    installation_ids: tuple[int, ...] = ()
    repo_installations: Mapping[str, int] = field(default_factory=dict)
    allow_worker_clone_tokens: bool = False
    allow_contents_read: bool = False
    allow_auto_merge: bool = False

    def __post_init__(self) -> None:
        cleaned_app_id = str(self.app_id or "").strip()
        if not _APP_ID_RE.match(cleaned_app_id):
            raise GitHubAppAuthError(f"invalid GitHub App ID: {self.app_id!r}")
        object.__setattr__(self, "app_id", cleaned_app_id)
        if not isinstance(self.repository_allowlist, RepositoryAllowlist):
            raise RepositoryNotAllowedError("repository_allowlist must be a RepositoryAllowlist")
        if self.installation_id is not None and (type(self.installation_id) is not int or self.installation_id <= 0):
            raise GitHubAppAuthError("installation_id must be a positive integer")
        if any(type(i) is not int or i <= 0 for i in (*self.installation_ids, *self.repo_installations.values())):
            raise GitHubAppAuthError("installation_ids and repo_installations must contain only positive integers")
        object.__setattr__(self, "installation_ids", tuple(dict.fromkeys(self.installation_ids)))
        object.__setattr__(self, "repo_installations", MappingProxyType({self.repository_allowlist.assert_allowed(r): v for r, v in self.repo_installations.items()}))
        if (
            type(self.jwt_ttl_seconds) is not int
            or not MIN_JWT_TTL_SECONDS <= self.jwt_ttl_seconds <= MAX_JWT_TTL_SECONDS
        ):
            raise GitHubAppAuthError("jwt_ttl_seconds must be between 60 and 600")
        if type(self.refresh_skew_seconds) is not int or not 0 <= self.refresh_skew_seconds <= 1800:
            raise GitHubAppAuthError("refresh_skew_seconds must be between 0 and 1800")
        if type(self.allow_worker_clone_tokens) is not bool:
            raise GitHubAppAuthError("allow_worker_clone_tokens must be a boolean")
        if self.allow_worker_clone_tokens and self.profile.name != "active_pr_ops":
            raise GitHubAppAuthError("allow_worker_clone_tokens requires profile 'active_pr_ops'")
        if type(self.allow_contents_read) is not bool:
            raise GitHubAppAuthError("allow_contents_read must be a boolean")
        if self.allow_contents_read and self.profile.name != "active_pr_ops":
            raise GitHubAppAuthError("allow_contents_read requires profile 'active_pr_ops'")
        if type(self.allow_auto_merge) is not bool:
            raise GitHubAppAuthError("allow_auto_merge must be a boolean")
        if self.allow_auto_merge and self.profile.name != "active_pr_ops":
            raise GitHubAppAuthError("allow_auto_merge requires profile 'active_pr_ops'")
        object.__setattr__(self, "api_base_url", _validate_api_base_url(self.api_base_url))
        cleaned_slug: str | None = None
        if self.app_slug is not None:
            raw_slug = str(self.app_slug)
            if raw_slug.strip():
                if any(ch.isspace() for ch in raw_slug):
                    raise GitHubAppAuthError(
                        f"invalid GitHub App slug (must not contain whitespace): {self.app_slug!r}"
                    )
                lowered_slug = raw_slug.lower()
                if not _APP_SLUG_RE.match(lowered_slug):
                    raise GitHubAppAuthError(f"invalid GitHub App slug: {self.app_slug!r}")
                cleaned_slug = lowered_slug
        object.__setattr__(self, "app_slug", cleaned_slug)

    def __repr__(self) -> str:
        return (
            f"GitHubAppConfig(app_id={self.app_id!r}, installation_id={self.installation_id!r}, "
            f"profile={self.profile.name!r}, repos={self.repository_allowlist.repositories!r})"
        )


def _is_auth_rate_limit_response(
    status: int,
    headers: Mapping[str, str],
    body: bytes,
) -> bool:
    """Return True when a token-exchange 403/429 response is transient rate limiting."""

    if status == 429:
        return True
    if status != 403:
        return False
    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    if lowered.get("retry-after"):
        return True
    if lowered.get("x-ratelimit-remaining") == "0":
        return True
    snippet = body[:1024].decode("utf-8", errors="ignore").lower()
    return "rate limit" in snippet or "secondary rate limit" in snippet


def _parse_auth_retry_after_seconds(
    headers: Mapping[str, str],
    *,
    now: float,
) -> float | None:
    """Extract Retry-After (or X-RateLimit-Reset delta) seconds from rate-limit headers."""

    lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    raw_retry = lowered.get("retry-after")
    if raw_retry:
        try:
            return max(0.0, float(raw_retry))
        except ValueError:
            try:
                parsed = email.utils.parsedate_to_datetime(raw_retry)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return max(0.0, parsed.timestamp() - now)
            except (TypeError, ValueError):
                pass
    if lowered.get("x-ratelimit-remaining") == "0":
        raw_reset = lowered.get("x-ratelimit-reset")
        if raw_reset:
            try:
                return max(0.0, float(raw_reset) - now)
            except ValueError:
                pass
    return None


def _build_owner_action_diagnostic(
    *,
    reason: str,
    app_id: str,
    installation_id: int,
    http_status: int | None,
    endpoint: str,
    owner_action: str,
    now_ts: float,
) -> OwnerActionDiagnostic:
    dedupe_material = f"{app_id}:{installation_id}:{reason}:{http_status or ''}" + (f":{endpoint}" if installation_id == 0 else "")
    dedupe_key = "ghapp-" + hashlib.sha256(dedupe_material.encode("utf-8")).hexdigest()[:16]
    return OwnerActionDiagnostic(
        reason=reason,
        app_id=app_id,
        installation_id=installation_id,
        http_status=http_status,
        endpoint=endpoint,
        owner_action=owner_action,
        observed_at=_utc_iso(now_ts),
        dedupe_key=dedupe_key,
    )


@dataclass
class _InstallationSlot:
    installation_id: int
    cached: InstallationToken | None = None
    cached_scope: tuple[str, ...] | None = None
    halted: bool = False
    owner_action: OwnerActionDiagnostic | None = None
    rate_limit_until: float | None = None
    clone_rate_limit_until: float | None = None
    exchange_lock: threading.Lock = field(default_factory=threading.Lock)


class InstallationTokenProvider:
    """In-memory installation token manager with proactive refresh and fail-closed halt."""

    def __init__(
        self,
        config: GitHubAppConfig,
        *,
        transport: HttpTransport | None = None,
        signer: RS256Signer | None = None,
        clock: Callable[[], float] | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._config = config
        self._transport = transport or default_http_transport
        self._signer = signer
        self._clock = clock or time.time
        self._monotonic = clock if clock is not None else time.monotonic
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._slots: dict[int, _InstallationSlot] = {i: _InstallationSlot(i) for i in (config.installation_id, *config.installation_ids, *config.repo_installations.values()) if i is not None}
        self._repo_installations, self._repo_discovery_errors = dict(config.repo_installations), {}
        self._global_owner_action: OwnerActionDiagnostic | None = None
        self._discovery_rate_limit_until: float | None = None
        self._token_refresh_count: int = 0

    @property
    def config(self) -> GitHubAppConfig:
        return self._config

    @property
    def is_halted(self) -> bool:
        with self._lock: return self._is_all_halted_locked()  # noqa: E701

    @property
    def owner_action(self) -> OwnerActionDiagnostic | None:
        with self._lock: return self._diag_locked()  # noqa: E701

    @property
    def token_refresh_count(self) -> int:
        with self._lock:
            return self._token_refresh_count

    def _default_iid(self) -> int | None: return self._config.installation_id if (self._config.installation_id is not None and self._config.repository_allowlist.single_owner() is not None and not ((set(self._config.installation_ids) | set(self._config.repo_installations.values())) - {self._config.installation_id})) else None  # noqa: E701
    def _pinned_iids(self) -> set[int] | None: return ({i for i in (self._config.installation_id, *self._config.installation_ids, *self._config.repo_installations.values()) if i is not None} if (self._config.installation_id is not None or self._config.installation_ids) else None)  # noqa: E701
    def _slot_locked(self, iid: int) -> _InstallationSlot: return self._slots.setdefault(iid, _InstallationSlot(iid))  # noqa: E701
    def _call_unlocked(self, fn: Callable[..., Any], *args: Any) -> Any:
        self._lock.release()
        try: return fn(*args)  # noqa: E701
        finally: self._lock.acquire()  # noqa: E701
    def _diag_locked(self, *, repo: str | None = None, installation_id: int | None = None) -> OwnerActionDiagnostic | None:
        if self._global_owner_action is not None: return self._global_owner_action  # noqa: E701
        if repo is not None:
            slug = normalize_repo_slug(repo)
            if slug in self._repo_discovery_errors: return self._repo_discovery_errors[slug]  # noqa: E701
            if (iid := self._repo_installations.get(slug, self._default_iid())) is not None and (s := self._slots.get(iid)) is not None and s.halted: return s.owner_action  # noqa: E701
        if installation_id is not None: return s.owner_action if (s := self._slots.get(installation_id)) is not None and s.halted else None  # noqa: E701
        if repo is not None: return None  # noqa: E701
        return next((self._slots[i].owner_action for i in sorted(self._slots) if self._slots[i].halted and self._slots[i].owner_action), None) or next((self._repo_discovery_errors[s] for s in sorted(self._repo_discovery_errors)), None)
    def _is_all_halted_locked(self) -> bool:
        if self._global_owner_action is not None:
            return True
        al, default_iid = self._config.repository_allowlist, self._default_iid()
        slot_halted = lambda iid: (s := self._slots.get(iid)) is not None and s.halted  # noqa: E731
        if not all(r in self._repo_discovery_errors or ((i := self._repo_installations.get(r, default_iid)) is not None and slot_halted(i)) for r in al.concrete_repositories):
            return False
        if not al.has_wildcards:
            return True
        if (pinned := self._pinned_iids()) is not None and all(slot_halted(i) for i in pinned):
            return True
        for owner in al.wildcard_owners:
            iids = {iid for r, iid in self._repo_installations.items() if r.split("/", 1)[0] == owner}
            if default_iid is not None and al.single_owner() == owner:
                iids.add(default_iid)
            if not iids or not all(slot_halted(i) for i in iids):
                return False
        return True

    def known_repositories(self) -> tuple[str, ...]:
        """Return concrete repos from allowlist plus known installation mappings."""
        with self._lock:
            al = self._config.repository_allowlist
            return tuple(dict.fromkeys((*al.concrete_repositories, *(s for s in sorted(self._repo_installations) if al.contains(s)))))
    def installation_ids(self) -> tuple[int, ...]:
        with self._lock: return tuple(sorted(self._slots))  # noqa: E701
    def mapped_installation_id(self, repo: str) -> int | None:
        with self._lock: return self._repo_installations.get(normalize_repo_slug(repo), self._default_iid()) if self._config.repository_allowlist.contains(repo) else None  # noqa: E701
    def owner_action_for(self, *, repo: str | None = None, installation_id: int | None = None) -> OwnerActionDiagnostic | None:
        with self._lock: return self._diag_locked(repo=repo, installation_id=installation_id)  # noqa: E701
    def is_halted_for(self, *, repo: str | None = None, installation_id: int | None = None) -> bool:
        with self._lock: return self._is_all_halted_locked() if (repo is None and installation_id is None) else (self._diag_locked(repo=repo, installation_id=installation_id) is not None)  # noqa: E701
    def register_repo_installation(self, repo: str, installation_id: int) -> None:
        slug = self._config.repository_allowlist.assert_allowed(repo)
        if type(installation_id) is not int or installation_id <= 0: raise GitHubAppAuthError("installation_id must be a positive integer")  # noqa: E701
        if (pinned := self._pinned_iids()) is not None and installation_id not in pinned: raise GitHubAppAuthError(f"installation_id {installation_id} is not in configured installations")  # noqa: E701
        with self._lock:
            prev, self._repo_installations[slug], s = self._repo_installations.get(slug), installation_id, self._slot_locked(installation_id)
            if prev != installation_id and s.cached_scope and slug.split("/", 1)[1] not in s.cached_scope: s.cached = s.cached_scope = None  # noqa: E701
            if prev is not None and prev != installation_id and prev in self._slots: self._slots[prev].cached = self._slots[prev].cached_scope = None  # noqa: E701
    def invalidate_repo_installation(self, repo: str) -> None:
        slug = normalize_repo_slug(repo)
        with self._lock:
            self._repo_discovery_errors.pop(slug, None)
            if (prev := self._repo_installations.pop(slug, None)) is not None and prev in self._slots: self._slots[prev].cached = self._slots[prev].cached_scope = None  # noqa: E701
    def health_snapshot(self) -> dict[str, Any]:
        with self._lock:
            g, is_multi = self._global_owner_action, self._config.installation_id is None or len(self._slots) > 1 or bool(self._config.installation_ids or self._config.repo_installations)
            return {"mode": "multi" if is_multi else "single", "halted": self._is_all_halted_locked(), "global_halted": g is not None, "installation_count": len(self._slots), "halted_count": len(self._slots) if g is not None else sum(1 for s in self._slots.values() if s.halted), "mapped_repo_count": len(self._repo_installations), "installations": {str(i): {"installation_id": i, "halted": g is not None or s.halted, "has_cached_token": s.cached is not None, "mapped_repo_count": sum(1 for v in self._repo_installations.values() if v == i), "owner_action_reason": (d.reason if (d := s.owner_action or g) else None), "owner_action_http_status": (d.http_status if d else None)} for i, s in sorted(self._slots.items())}}
    def assert_not_halted(self, *, repo: str | None = None, installation_id: int | None = None) -> None:
        with self._lock:
            if (diag := self._diag_locked(repo=repo, installation_id=installation_id) if (repo is not None or installation_id is not None) else (self._diag_locked() if self._is_all_halted_locked() else None)) is not None: raise MutationsHaltedError(diag)  # noqa: E701
    def _halt_locked(self, *, reason: str, http_status: int | None, endpoint: str, owner_action: str, installation_id: int | None = None, halt_all: bool = False) -> OwnerActionDiagnostic:
        diag = _build_owner_action_diagnostic(reason=reason, app_id=self._config.app_id, installation_id=installation_id or 0, http_status=http_status, endpoint=endpoint, owner_action=owner_action, now_ts=self._clock())
        if installation_id is None or halt_all:
            for slot in self._slots.values(): slot.cached = None  # noqa: E701
            self._global_owner_action = self._global_owner_action or diag
            if installation_id is not None: s = self._slot_locked(installation_id); s.halted, s.owner_action = True, s.owner_action or self._global_owner_action  # noqa: E701, E702
            return self._global_owner_action
        slot = self._slot_locked(installation_id)
        slot.cached, slot.halted, slot.owner_action = None, True, slot.owner_action or diag
        return slot.owner_action

    def record_auth_failure(
        self,
        status_code: int,
        *,
        endpoint: str,
        detail: str = "",
        repo: str | None = None,
        installation_id: int | None = None,
    ) -> OwnerActionDiagnostic:
        """Immediately halt mutations on 401/403/404 auth or revocation failures."""

        del detail  # Never persist untrusted provider response bodies into diagnostics.
        with self._lock:
            iid = installation_id or (self._repo_installations.get(normalize_repo_slug(repo)) if repo is not None else None) or self._default_iid()
        iid_label = iid or 0
        if status_code == 401:
            owner_action = (
                f"GitHub rejected credentials for App {self._config.app_id} installation "
                f"{iid_label} (HTTP 401). Verify the active private key "
                "and App ID, rotate the key per docs/github-app-setup.md, and restart."
            )
        elif status_code == 404:
            owner_action = (
                f"GitHub returned HTTP 404 for installation {iid_label} "
                f"at {endpoint} (installation uninstalled/revoked or allowlisted repository "
                "access removed). Re-verify installation repository access and "
                "CODE_MOWER_GITHUB_APP_INSTALLATION_ID before resuming."
            )
        else:
            owner_action = (
                f"GitHub denied installation {iid_label} access "
                f"(HTTP {status_code} — suspended, revoked, or insufficient permissions). "
                "Check installation suspension status and profile permissions before resuming."
            )
        with self._lock:
            return self._halt_locked(
                installation_id=iid,
                reason="credentials_unavailable",
                http_status=status_code,
                endpoint=endpoint,
                owner_action=owner_action,
            )

    def record_installation_event(
        self,
        action: str,
        *,
        removed_repositories: Sequence[str] = (),
        added_repositories: Sequence[str] = (),
        installation_id: int | None = None,
    ) -> OwnerActionDiagnostic | None:
        """Halt immediately if a webhook signals installation deletion, suspension, or repo removal."""

        normalized = str(action or "").strip().lower()
        iid = installation_id if installation_id is not None else self._default_iid()
        if (pinned := self._pinned_iids()) is not None and iid is not None and iid not in pinned: return None  # noqa: E701
        iid_label = iid or 0
        if normalized in {"deleted", "suspend"}:
            with self._lock:
                return self._halt_locked(
                    installation_id=iid,
                    reason="credentials_unavailable",
                    http_status=None,
                    endpoint="webhook:installation",
                    owner_action=(
                        f"GitHub App installation {iid_label} received "
                        f"installation.{normalized}. Mutations are halted; verify App installation "
                        "state and restart once restored."
                    ),
                )
        if normalized == "removed":
            affected = [
                normalize_repo_slug(slug)
                for slug in removed_repositories
                if self._config.repository_allowlist.contains(slug)
            ]
            if affected:
                with self._lock:
                    active = [s for s in affected if iid is None or self._repo_installations.get(s) in {None, iid}]
                    if not active: return None  # noqa: E701
                    diag = self._halt_locked(
                        installation_id=iid,
                        reason="credentials_unavailable",
                        http_status=None,
                        endpoint="webhook:installation_repositories",
                        owner_action=(
                            f"Allowlisted repository access was removed from installation "
                            f"{iid_label} ({', '.join(sorted(active))}). "
                            "Restore repository access or update the allowlist before resuming."
                        ),
                    )
                    for slug in active: self._repo_installations.pop(slug, None); self._repo_discovery_errors[slug] = diag  # noqa: E701, E702
                    return diag
        if normalized in {"added", "created"} and iid is not None and added_repositories:
            with self._lock:
                if [self._repo_installations.__setitem__(s, iid) or self._repo_discovery_errors.pop(s, None) for r in added_repositories if self._config.repository_allowlist.contains(r) and (s := normalize_repo_slug(r))]: self._slot_locked(iid).cached = None  # noqa: E701
        return None

    def reset_after_owner_recovery(self, *, installation_id: int | None = None) -> None:
        """Explicitly clear the fail-closed halt after owner remediation."""

        with self._lock:
            if installation_id is None:
                self._global_owner_action, self._discovery_rate_limit_until = None, None
                self._repo_discovery_errors.clear()
                targets = list(self._slots.values())
            else:
                for k in [k for k, d in self._repo_discovery_errors.items() if d.installation_id == installation_id]: self._repo_discovery_errors.pop(k, None)  # noqa: E701
                targets = [s] if (s := self._slots.get(installation_id)) is not None else []
            for slot in targets: slot.halted, slot.owner_action, slot.cached, slot.rate_limit_until, slot.clone_rate_limit_until = False, None, None, None, None  # noqa: E701

    def _discover_installation_id_locked(self, slug: str) -> int:
        if slug in self._repo_discovery_errors: raise MutationsHaltedError(self._repo_discovery_errors[slug])  # noqa: E701
        if self._discovery_rate_limit_until is not None and (rem := self._discovery_rate_limit_until - self._monotonic()) > 0: raise GitHubAppRateLimitError(f"installation lookup deferred ({rem:.1f}s remaining)", http_status=429, retry_after_seconds=rem)  # noqa: E701
        self._discovery_rate_limit_until = None
        app_jwt = mint_app_jwt(self._config.app_id, self._config.private_key_pem, now=self._clock(), ttl_seconds=self._config.jwt_ttl_seconds, signer=self._signer, backend=self._config.signing_backend)
        owner, name = slug.split("/", 1)
        endpoint = f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/installation"
        resp = self._call_unlocked(self._transport, "GET", f"{self._config.api_base_url}{endpoint}", {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {app_jwt}", "User-Agent": "code-mower-github-app/1.7", "X-GitHub-Api-Version": GITHUB_API_VERSION}, None, self._timeout_seconds)
        if _is_auth_rate_limit_response(resp.status, resp.headers, resp.body):
            ra = _parse_auth_retry_after_seconds(resp.headers, now=self._clock()) or DEFAULT_AUTH_SECONDARY_RATE_LIMIT_SECONDS
            self._discovery_rate_limit_until = max(self._discovery_rate_limit_until or 0.0, self._monotonic() + ra)
            raise GitHubAppRateLimitError(f"installation lookup rate-limited ({resp.status})", http_status=resp.status, retry_after_seconds=ra)
        if resp.status == 401: raise InstallationRevokedError("App JWT rejected during installation lookup", diagnostic=self._halt_locked(installation_id=None, reason="credentials_unavailable", http_status=401, endpoint=endpoint, owner_action=f"GitHub rejected App {self._config.app_id} JWT at {endpoint} (HTTP 401). Verify private key and App ID.", halt_all=True))  # noqa: E701
        if resp.status in {403, 404}:
            self._repo_discovery_errors[slug] = diag = _build_owner_action_diagnostic(reason="credentials_unavailable", app_id=self._config.app_id, installation_id=0, http_status=resp.status, endpoint=endpoint, owner_action=f"GitHub returned HTTP {resp.status} looking up App {self._config.app_id} installation for {slug}.", now_ts=self._clock())
            raise InstallationRevokedError(f"installation lookup for {slug} failed with HTTP {resp.status}", diagnostic=diag)
        if resp.status != 200: raise GitHubAppAuthError(f"installation lookup for {slug} failed with HTTP {resp.status}")  # noqa: E701
        try: payload = json.loads(resp.body.decode("utf-8"))  # noqa: E701
        except (UnicodeDecodeError, json.JSONDecodeError) as exc: raise GitHubAppAuthError("installation lookup response was not valid JSON") from exc  # noqa: E701
        if not isinstance(payload, dict) or type(iid := payload.get("id")) is not int or iid <= 0: raise GitHubAppAuthError("installation lookup response missing positive integer id")  # noqa: E701
        if (pinned := self._pinned_iids()) is not None and iid not in pinned: raise GitHubAppAuthError(f"discovered installation_id {iid} for {slug} is not in configured installations")  # noqa: E701
        if slug in self._repo_discovery_errors: raise MutationsHaltedError(self._repo_discovery_errors[slug])  # noqa: E701
        cur = self._repo_installations.setdefault(slug, iid); s = self._slot_locked(cur)  # noqa: E702
        if s.cached_scope and slug.split("/", 1)[1] not in s.cached_scope: s.cached = s.cached_scope = None  # noqa: E701
        return cur
    def resolve_installation_id(self, repo: str) -> int:
        slug = self._config.repository_allowlist.assert_allowed(repo)
        with self._lock:
            if self._global_owner_action is not None: raise MutationsHaltedError(self._global_owner_action)  # noqa: E701
            return self._repo_installations.get(slug) or self._default_iid() or self._discover_installation_id_locked(slug)
    def _scoped_repo_names_locked(self, inst_id: int, slug: str | None) -> tuple[str, ...]:
        owners = ({slug.split("/", 1)[0]} if slug is not None else set()) | {r.split("/", 1)[0] for r, iid in self._repo_installations.items() if iid == inst_id}
        allowlist = self._config.repository_allowlist
        if len(owners) == 1:
            owner = next(iter(owners))
            if owner in allowlist.wildcard_owners:
                return ()
            if repos := tuple(r.split("/", 1)[1] for r in allowlist.concrete_repositories if r.split("/", 1)[0] == owner and (self._repo_installations.get(r) == inst_id if (slug is None and self._default_iid() != inst_id) else self._repo_installations.get(r, inst_id) == inst_id)):
                return repos
        if not owners and self._default_iid() == inst_id:
            if (single_owner := allowlist.single_owner()) is not None and single_owner in allowlist.wildcard_owners:
                return ()
            if (single := allowlist.single_owner_repo_names()) is not None:
                return single
        raise GitHubAppAuthError(f"cannot scope installation {inst_id} token to allowlisted repositories; provide repo or repo_installations mapping")
    def _check_active_for_token_locked(self, inst_id: int, slug: str | None, *, require_mapped: bool = False) -> _InstallationSlot:
        if self._global_owner_action is not None: raise MutationsHaltedError(self._global_owner_action)  # noqa: E701
        if slug is not None and slug in self._repo_discovery_errors: raise MutationsHaltedError(self._repo_discovery_errors[slug])  # noqa: E701
        if slug is not None and (cur_iid := self._repo_installations.get(slug)) != inst_id and (require_mapped or cur_iid is not None): raise GitHubAppAuthError(f"installation_id {inst_id} does not match mapped installation {cur_iid} for {slug}")  # noqa: E701
        if (slot := self._slot_locked(inst_id)).halted and slot.owner_action is not None: raise MutationsHaltedError(slot.owner_action)  # noqa: E701
        return slot

    def get_token(self, repo: str | None = None, installation_id: int | None = None, *, force_refresh: bool = False) -> InstallationToken:
        """Return a valid cached installation token or mint and exchange a fresh one."""

        slug = self._config.repository_allowlist.assert_allowed(repo) if repo is not None else None
        if installation_id is not None and (type(installation_id) is not int or installation_id <= 0): raise GitHubAppAuthError("installation_id must be a positive integer")  # noqa: E701
        with self._lock:
            if self._global_owner_action is not None: raise MutationsHaltedError(self._global_owner_action)  # noqa: E701
            if slug is not None and slug in self._repo_discovery_errors: raise MutationsHaltedError(self._repo_discovery_errors[slug])  # noqa: E701
            inst_id = installation_id if installation_id is not None else ((self._repo_installations.get(slug) or self._default_iid() or self._discover_installation_id_locked(slug)) if slug is not None else self._default_iid())
            if inst_id is None: raise GitHubAppAuthError("repo or installation_id is required in multi-installation mode")  # noqa: E701
            if (pinned := self._pinned_iids()) is not None and inst_id not in pinned: raise GitHubAppAuthError(f"installation_id {inst_id} is not in configured installations")  # noqa: E701
            if installation_id is not None and (inst_id not in ((pinned or set()) | ({self._default_iid()} - {None}) | set(self._repo_installations.values())) or (slug is not None and self._repo_installations.get(slug, self._default_iid()) != inst_id)): raise GitHubAppAuthError(f"unknown installation_id {inst_id}")  # noqa: E701
            scoped_repo_names, slot = self._scoped_repo_names_locked(inst_id, slug), self._check_active_for_token_locked(inst_id, slug)
            prior_cached, had_map = slot.cached, (slug is not None and self._repo_installations.get(slug) == inst_id)
            if not force_refresh and prior_cached is not None and slot.cached_scope == scoped_repo_names and not prior_cached.is_expiring(now=datetime.fromtimestamp(self._clock(), tz=timezone.utc), refresh_skew_seconds=self._config.refresh_skew_seconds): return prior_cached  # noqa: E701

        with slot.exchange_lock, self._lock:
            slot, scoped_repo_names = self._check_active_for_token_locked(inst_id, slug, require_mapped=had_map), self._scoped_repo_names_locked(inst_id, slug)
            now_ts = self._clock()
            now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
            if (
                (not force_refresh or slot.cached is not prior_cached)
                and slot.cached is not None
                and slot.cached_scope == scoped_repo_names
                and not slot.cached.is_expiring(
                    now=now_dt,
                    refresh_skew_seconds=self._config.refresh_skew_seconds,
                )
            ):
                return slot.cached

            now_mono = self._monotonic()
            if slot.rate_limit_until is not None:
                remaining = slot.rate_limit_until - now_mono
                if remaining > 0:
                    raise GitHubAppRateLimitError(
                        f"installation token exchange deferred by active rate-limit cooldown "
                        f"({remaining:.1f}s remaining)",
                        http_status=429,
                        retry_after_seconds=remaining,
                        installation_id=inst_id,
                    )
                slot.rate_limit_until = None

            app_jwt = mint_app_jwt(
                self._config.app_id,
                self._config.private_key_pem,
                now=now_ts,
                ttl_seconds=self._config.jwt_ttl_seconds,
                signer=self._signer,
                backend=self._config.signing_backend,
            )
            endpoint = f"/app/installations/{inst_id}/access_tokens"
            url = f"{self._config.api_base_url}{endpoint}"
            request_payload: dict[str, Any] = {
                "permissions": self._config.profile.token_request_permissions(
                    allow_checks_write=self._config.allow_checks_write,
                    allow_actions_read=self._config.allow_actions_read,
                    allow_contents_read=self._config.allow_contents_read,
                )
            }
            if scoped_repo_names:
                request_payload["repositories"] = list(scoped_repo_names)

            response = self._call_unlocked(
                self._transport,
                "POST",
                url,
                {
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {app_jwt}",
                    "Content-Type": "application/json",
                    "User-Agent": "code-mower-github-app/1.7",
                    "X-GitHub-Api-Version": GITHUB_API_VERSION,
                },
                json.dumps(request_payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
                self._timeout_seconds,
            )
            slot = self._slot_locked(inst_id)
            if _is_auth_rate_limit_response(response.status, response.headers, response.body):
                retry_after = _parse_auth_retry_after_seconds(
                    response.headers,
                    now=self._clock(),
                )
                if retry_after is None or retry_after <= 0:
                    retry_after = DEFAULT_AUTH_SECONDARY_RATE_LIMIT_SECONDS
                candidate_until = self._monotonic() + retry_after
                if slot.rate_limit_until is None or candidate_until > slot.rate_limit_until:
                    slot.rate_limit_until = candidate_until
                raise GitHubAppRateLimitError(
                    f"installation token exchange rate-limited with HTTP {response.status}",
                    http_status=response.status,
                    retry_after_seconds=retry_after,
                    installation_id=inst_id,
                )

            if response.status in {401, 403, 404}:
                diagnostic = self._halt_locked(
                    installation_id=inst_id,
                    halt_all=(response.status == 401),
                    reason="credentials_unavailable",
                    http_status=response.status,
                    endpoint=endpoint,
                    owner_action=(
                        f"GitHub rejected installation token exchange for App "
                        f"{self._config.app_id} installation {inst_id} "
                        f"(HTTP {response.status}). Confirm the installation is active, "
                        "not suspended or revoked, and matches the configured private key "
                        "and permissions before resuming."
                    ),
                )
                raise InstallationRevokedError(
                    f"installation token exchange failed with HTTP {response.status}",
                    diagnostic=diagnostic,
                )

            if response.status == 422:
                has_repo_scope = bool(
                    request_payload.get("repositories") or request_payload.get("repository_ids")
                )
                scope_detail = (
                    "One or more configured allowlist repositories may have been removed from "
                    "the installation, or requested permissions are no longer granted."
                    if has_repo_scope
                    else "Requested installation permissions or token parameters were rejected."
                )
                diagnostic = self._halt_locked(
                    installation_id=inst_id,
                    reason="credentials_unavailable",
                    http_status=422,
                    endpoint=endpoint,
                    owner_action=(
                        f"GitHub rejected installation token scope for App "
                        f"{self._config.app_id} installation {inst_id} "
                        f"(HTTP 422). {scope_detail} Reconcile the repository allowlist and "
                        "GitHub App installation settings before resuming."
                    ),
                )
                raise InstallationRevokedError(
                    "installation token exchange failed with HTTP 422 (repository/scope validation failed)",
                    diagnostic=diagnostic,
                )

            if response.status not in {200, 201}:
                raise GitHubAppAuthError(
                    f"installation token exchange failed with unexpected HTTP {response.status}"
                )
            slot = self._check_active_for_token_locked(inst_id, slug, require_mapped=had_map)
            if self._scoped_repo_names_locked(inst_id, slug) != scoped_repo_names: raise GitHubAppAuthError(f"installation {inst_id} repository scope changed during token exchange")  # noqa: E701

            try:
                payload = json.loads(response.body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GitHubAppAuthError("installation token response was not valid JSON") from exc

            if not isinstance(payload, dict):
                raise GitHubAppAuthError("installation token response must be a JSON object")

            token_value = str(payload.get("token") or "").strip()
            if not token_value:
                raise GitHubAppAuthError("installation token response missing token value")

            expires_at = _parse_github_timestamp(str(payload.get("expires_at") or ""))
            if expires_at <= now_dt:
                diagnostic = self._halt_locked(
                    installation_id=inst_id,
                    reason="credentials_unavailable",
                    http_status=response.status,
                    endpoint=endpoint,
                    owner_action=(
                        "GitHub returned an already-expired installation token; check host "
                        "clock synchronization (NTP) and retry."
                    ),
                )
                raise InstallationRevokedError(
                    "received already-expired installation token",
                    diagnostic=diagnostic,
                )

            validation = validate_granted_permissions(
                self._config.profile,
                payload.get("permissions"),
                allow_checks_write=self._config.allow_checks_write,
                allow_actions_read=self._config.allow_actions_read,
                allow_contents_read=self._config.allow_contents_read,
            )
            if not validation.valid:
                diagnostic = self._halt_locked(
                    installation_id=inst_id,
                    reason="policy_denied",
                    http_status=response.status,
                    endpoint=endpoint,
                    owner_action=(
                        f"Installation {inst_id} permissions violate the "
                        f"{self._config.profile.name!r} least-privilege profile: "
                        f"{'; '.join(validation.errors)}. Update GitHub App permissions and restart."
                    ),
                )
                raise InstallationPermissionError(
                    f"installation permissions violate {self._config.profile.name!r} profile",
                    diagnostic=diagnostic,
                )

            repo_entries: list[str] = []
            raw_repos = payload.get("repositories")
            if isinstance(raw_repos, list):
                for item in raw_repos:
                    if isinstance(item, Mapping) and item.get("full_name"):
                        full_name = str(item["full_name"]).lower(); repo_entries.append(full_name)  # noqa: E702
                        if self._config.repository_allowlist.contains(full_name): self._repo_installations.setdefault(full_name, inst_id)  # noqa: E701

            token = InstallationToken(
                token=token_value,
                expires_at=expires_at,
                permissions=validation.granted_permissions,
                repository_selection=str(payload.get("repository_selection") or "selected"),
                repositories=tuple(sorted(set(repo_entries))),
                installation_id=inst_id,
            )
            slot.cached, slot.cached_scope = token, scoped_repo_names
            self._token_refresh_count += 1
            return token

    def _remaining_budget(self, deadline: float) -> float:
        if (rem := deadline - self._monotonic()) <= 0: raise GitHubAppAuthError("worker clone token exchange exceeded claim timeout budget")  # noqa: E701
        return rem
    @contextmanager
    def _lock_before(self, deadline: float) -> Iterator[None]:
        if not self._lock.acquire(timeout=self._remaining_budget(deadline)): raise GitHubAppAuthError("worker clone token exchange exceeded claim timeout budget")  # noqa: E701
        try: self._remaining_budget(deadline); yield  # noqa: E701, E702
        finally: self._lock.release()  # noqa: E701
    def _check_clone_slot_ready_locked(self, inst_id: int, slug: str, *, require_mapped: bool) -> None:
        slot, now_mono = self._check_active_for_token_locked(inst_id, slug, require_mapped=require_mapped), self._monotonic()
        active_until = max((t for t in (slot.rate_limit_until, slot.clone_rate_limit_until) if t is not None), default=None)
        if active_until is not None:
            if (rem := active_until - now_mono) > 0: raise GitHubAppRateLimitError(f"worker clone token exchange deferred by active rate-limit cooldown ({rem:.1f}s remaining)", http_status=429, retry_after_seconds=rem, installation_id=inst_id)  # noqa: E701
            if slot.rate_limit_until is not None and slot.rate_limit_until <= now_mono: slot.rate_limit_until = None  # noqa: E701
            if slot.clone_rate_limit_until is not None and slot.clone_rate_limit_until <= now_mono: slot.clone_rate_limit_until = None  # noqa: E701
    def _mint_single_repo_token(
        self,
        repo: str,
        *,
        label: str,
        request_permissions: Mapping[str, str],
        allowed_permissions: Mapping[str, str],
        required_permissions: Mapping[str, str],
        timeout_seconds: float | None = None,
    ) -> InstallationToken:
        """Mint an uncached, single-repository downscoped token under a shared deadline without halting control-plane ops."""
        slug = self._config.repository_allowlist.assert_allowed(repo)
        if timeout_seconds is not None and (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(float(timeout_seconds))): raise GitHubAppAuthError(f"{label} token timeout must be a finite positive number")  # noqa: E701
        budget = min(self._timeout_seconds, DEFAULT_CLONE_TOKEN_TIMEOUT_SECONDS if timeout_seconds is None else float(timeout_seconds))
        if budget <= 0: raise GitHubAppAuthError(f"{label} token timeout must be positive")  # noqa: E701
        deadline = self._monotonic() + budget
        with self._lock_before(deadline):
            if self._global_owner_action is not None: raise MutationsHaltedError(self._global_owner_action)  # noqa: E701
            if slug in self._repo_discovery_errors: raise MutationsHaltedError(self._repo_discovery_errors[slug])  # noqa: E701
            inst_id = self._repo_installations.get(slug) or self._default_iid()
            had_map = inst_id is not None and ((self._repo_installations.get(slug) == inst_id) or (inst_id != self._default_iid()))
            if inst_id is not None: self._check_clone_slot_ready_locked(inst_id, slug, require_mapped=had_map)  # noqa: E701
            else:
                if self._discovery_rate_limit_until is not None and (rem := self._discovery_rate_limit_until - self._monotonic()) > 0: raise GitHubAppRateLimitError(f"installation lookup deferred ({rem:.1f}s remaining)", http_status=429, retry_after_seconds=rem)  # noqa: E701
                self._discovery_rate_limit_until = None
        app_jwt = mint_app_jwt(self._config.app_id, self._config.private_key_pem, now=self._clock(), ttl_seconds=self._config.jwt_ttl_seconds, signer=self._signer, backend=self._config.signing_backend, timeout_seconds=self._remaining_budget(deadline))
        self._remaining_budget(deadline)
        base_headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {app_jwt}", "User-Agent": "code-mower-github-app/1.7", "X-GitHub-Api-Version": GITHUB_API_VERSION}
        discovered_iid: int | None = None
        if inst_id is None:
            owner, name = slug.split("/", 1)
            disc_resp = self._transport("GET", f"{self._config.api_base_url}/repos/{quote(owner, safe='')}/{quote(name, safe='')}/installation", base_headers, None, self._remaining_budget(deadline))
            if _is_auth_rate_limit_response(disc_resp.status, disc_resp.headers, disc_resp.body):
                ra = _parse_auth_retry_after_seconds(disc_resp.headers, now=self._clock()) or DEFAULT_AUTH_SECONDARY_RATE_LIMIT_SECONDS
                if (rem := deadline - self._monotonic()) > 0 and self._lock.acquire(timeout=rem):
                    try: self._discovery_rate_limit_until = max(self._discovery_rate_limit_until or 0.0, self._monotonic() + ra)  # noqa: E701
                    finally: self._lock.release()  # noqa: E701
                raise GitHubAppRateLimitError(f"installation lookup rate-limited ({disc_resp.status})", http_status=disc_resp.status, retry_after_seconds=ra)
            self._remaining_budget(deadline)
            if disc_resp.status != 200: raise GitHubAppAuthError(f"installation lookup for {slug} failed with HTTP {disc_resp.status}")  # noqa: E701
            try: disc_pl = json.loads(disc_resp.body.decode("utf-8"))  # noqa: E701
            except (UnicodeDecodeError, json.JSONDecodeError) as exc: raise GitHubAppAuthError("installation lookup response was not valid JSON") from exc  # noqa: E701
            if not isinstance(disc_pl, dict) or type(iid := disc_pl.get("id")) is not int or iid <= 0: raise GitHubAppAuthError("installation lookup response missing positive integer id")  # noqa: E701
            if (pinned := self._pinned_iids()) is not None and iid not in pinned: raise GitHubAppAuthError(f"discovered installation_id {iid} for {slug} is not in configured installations")  # noqa: E701
            self._remaining_budget(deadline); discovered_iid = iid  # noqa: E702
        with self._lock_before(deadline):
            if discovered_iid is not None:
                if slug in self._repo_discovery_errors: raise MutationsHaltedError(self._repo_discovery_errors[slug])  # noqa: E701
                inst_id = self._repo_installations.setdefault(slug, discovered_iid)
                s = self._slot_locked(inst_id)
                if s.cached_scope and slug.split("/", 1)[1] not in s.cached_scope: s.cached = s.cached_scope = None  # noqa: E701
            assert inst_id is not None
            had_map = had_map or (self._repo_installations.get(slug) == inst_id) or (inst_id != self._default_iid())
            self._check_clone_slot_ready_locked(inst_id, slug, require_mapped=had_map)
        request_body = json.dumps({"permissions": dict(request_permissions), "repositories": [slug.split("/", 1)[1]]}, sort_keys=True, separators=(",", ":")).encode("utf-8")
        response = self._transport("POST", f"{self._config.api_base_url}/app/installations/{inst_id}/access_tokens", {**base_headers, "Content-Type": "application/json"}, request_body, self._remaining_budget(deadline))
        if _is_auth_rate_limit_response(response.status, response.headers, response.body):
            retry_after = _parse_auth_retry_after_seconds(response.headers, now=self._clock()) or DEFAULT_AUTH_SECONDARY_RATE_LIMIT_SECONDS
            if retry_after <= 0: retry_after = DEFAULT_AUTH_SECONDARY_RATE_LIMIT_SECONDS  # noqa: E701
            if (rem := deadline - self._monotonic()) > 0 and self._lock.acquire(timeout=rem):
                try:
                    slot = self._slot_locked(inst_id)
                    slot.clone_rate_limit_until = max(slot.clone_rate_limit_until or 0.0, self._monotonic() + retry_after)
                finally: self._lock.release()  # noqa: E701
            raise GitHubAppRateLimitError(f"{label} token exchange rate-limited with HTTP {response.status}", http_status=response.status, retry_after_seconds=retry_after, installation_id=inst_id)
        self._remaining_budget(deadline)
        with self._lock_before(deadline): self._check_active_for_token_locked(inst_id, slug, require_mapped=had_map)  # noqa: E701
        if response.status not in {200, 201}: raise GitHubAppAuthError(f"{label} token exchange failed with HTTP {response.status}")  # noqa: E701
        try: payload = json.loads(response.body.decode("utf-8"))  # noqa: E701
        except (UnicodeDecodeError, json.JSONDecodeError) as exc: raise GitHubAppAuthError(f"{label} token response was not valid JSON") from exc  # noqa: E701
        if not isinstance(payload, dict): raise GitHubAppAuthError(f"{label} token response must be a JSON object")  # noqa: E701
        raw_token = payload.get("token")
        token_value = raw_token.strip() if isinstance(raw_token, str) else ""
        if not token_value or any(ord(c) <= 32 or ord(c) >= 127 for c in token_value): raise GitHubAppAuthError(f"{label} token response missing valid token value")  # noqa: E701
        expires_at = _parse_github_timestamp(str(payload.get("expires_at") or ""))
        if expires_at <= datetime.fromtimestamp(self._clock(), tz=timezone.utc): raise GitHubAppAuthError(f"received already-expired {label} token")  # noqa: E701
        raw_perms = payload.get("permissions")
        if not isinstance(raw_perms, Mapping) or not raw_perms or any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw_perms.items()): raise GitHubAppAuthError(f"{label} token permissions are missing or invalid")  # noqa: E701
        granted = {k.strip().lower(): v.strip().lower() for k, v in raw_perms.items()}
        if any(allowed_permissions.get(k) != v for k, v in granted.items()) or any(granted.get(k) != v for k, v in required_permissions.items()): raise GitHubAppAuthError(f"{label} token granted unexpected or insufficient permissions")  # noqa: E701
        raw_sel, raw_repos = payload.get("repository_selection"), payload.get("repositories")
        if not isinstance(raw_sel, str) or raw_sel.strip().lower() != "selected" or not isinstance(raw_repos, list) or len(raw_repos) != 1 or not isinstance(raw_repos[0], Mapping) or not isinstance(raw_repos[0].get("full_name"), str) or raw_repos[0]["full_name"].strip().lower() != slug:
            raise GitHubAppAuthError(f"{label} token missing verified single-repository scope")
        self._remaining_budget(deadline)
        return InstallationToken(token=token_value, expires_at=expires_at, permissions=MappingProxyType(granted), repository_selection="selected", repositories=(slug,), installation_id=inst_id)

    def mint_worker_clone_token(self, repo: str, *, timeout_seconds: float | None = None) -> InstallationToken:
        """Mint an uncached, single-repo read-only token (``contents:read``, ``pull_requests:read``) under a shared deadline without halting control-plane ops."""
        if not self._config.allow_worker_clone_tokens: raise GitHubAppAuthError("worker clone tokens are not enabled")  # noqa: E701
        return self._mint_single_repo_token(repo, label="worker clone", request_permissions=_WORKER_CLONE_REQUEST_PERMISSIONS, allowed_permissions=_WORKER_CLONE_ALLOWED_PERMISSIONS, required_permissions=_WORKER_CLONE_REQUEST_PERMISSIONS, timeout_seconds=timeout_seconds)

    def mint_auto_merge_token(self, repo: str, *, timeout_seconds: float | None = None) -> InstallationToken:
        """Mint an uncached, single-repo token (``contents:write``, ``pull_requests:write``, ``metadata:read``) for atomic squash-merge."""
        if not self._config.allow_auto_merge or self._config.profile.name != "active_pr_ops": raise GitHubAppAuthError("auto-merge tokens are not enabled")  # noqa: E701
        return self._mint_single_repo_token(repo, label="auto-merge", request_permissions=_AUTO_MERGE_REQUEST_PERMISSIONS, allowed_permissions=_AUTO_MERGE_REQUEST_PERMISSIONS, required_permissions=_AUTO_MERGE_REQUIRED_PERMISSIONS, timeout_seconds=timeout_seconds)
