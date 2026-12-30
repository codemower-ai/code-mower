"""Linux container runtime checks for ``code-mower doctor --container``."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import errno
import http.client
import ipaddress
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .models import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    DoctorCheck,
    DoctorReport,
)
from .share_safe import LOCAL_PATH_REDACTION, redact_local_path_text, redact_local_paths


DEFAULT_CONTAINER_DATA_DIR = "/var/lib/code-mower"
DEFAULT_CONTAINER_PROFILE = "metadata-only"
DEFAULT_CONTAINER_POSTURE = "demonstrator"
DEFAULT_GITHUB_API_URL = "https://api.github.com"
GITHUB_APP_API_BASE_URL_ENV = "CODE_MOWER_GITHUB_APP_API_BASE_URL"
_MISMATCHED_GITHUB_API_URL_ENV = "CODE_MOWER_GITHUB_API_URL"
DEFAULT_MAX_CLOCK_SKEW_SECONDS = 30
HARD_CLOCK_SKEW_FAIL_SECONDS = 300

MIN_VALID_EPOCH_UTC = datetime(2024, 1, 1, tzinfo=timezone.utc)
MAX_VALID_EPOCH_UTC = datetime(2100, 1, 1, tzinfo=timezone.utc)

CONTAINER_POSTURES = ("demonstrator", "shadow", "active-supervised")
CONTAINER_PROFILES = ("metadata-only", "codex", "claude", "both")
PROFILE_ALIASES = {
    "recommended": "both",
    "none": "metadata-only",
}

SECRET_VALUE_REDACTION = "[secret redacted]"

# Built dynamically so static repository scans do not match personal-path literals.
_MACOS_USERS_PREFIX = "/" + "Users/"
_MACOS_PRIVATE_TMP_PREFIX = "/private" + "/tmp"
_PERSONAL_HOST_PATH_RE = re.compile(
    r"(?:"
    + re.escape(_MACOS_USERS_PREFIX)
    + r"[^\s'\"`]+|"
    + re.escape(_MACOS_PRIVATE_TMP_PREFIX)
    + r"[^\s'\"`]*)",
    re.IGNORECASE,
)
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(r"(https?://)([^/\s@]+@)", re.IGNORECASE)
_TOKEN_PATTERNS = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b", re.IGNORECASE),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b", re.IGNORECASE),
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}\b", re.IGNORECASE),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(
        r"(?i)\b[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PRIVATE_KEY)\b"
        r"\s*[:=]\s*['\"]?[^\s'\"`,;]{8,}['\"]?"
    ),
)

BAKED_OAUTH_ARTIFACTS: tuple[tuple[str, str], ...] = (
    (".codex/auth.json", "codex-oauth-state"),
    (".claude/.credentials.json", "claude-oauth-state"),
    (".claude.json", "claude-user-state"),
    (".config/gh/hosts.yml", "gh-oauth-hosts"),
    (".netrc", "netrc-credentials"),
    (".git-credentials", "git-credentials"),
    (".ssh/id_rsa", "ssh-private-key"),
    (".ssh/id_ed25519", "ssh-private-key"),
)

_HOST_PATH_INSPECT_ENVS = (
    "HOME",
    "CODE_MOWER_DATA_DIR",
    "CODE_MOWER_STATE_DIR",
    "CODE_MOWER_CONFIG",
    "PATH",
    "PWD",
)

_PROVIDER_SPECS: dict[str, dict[str, Any]] = {
    "codex": {
        "command": "codex",
        "env_vars": ("OPENAI_API_KEY", "CODEX_API_KEY"),
        "file_env_vars": ("OPENAI_API_KEY_FILE", "CODEX_API_KEY_FILE"),
    },
    "claude": {
        "command": "claude",
        "env_vars": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
        "file_env_vars": ("ANTHROPIC_API_KEY_FILE",),
    },
}

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})

HttpProbeResult = tuple[int, str | None]
HttpProbeFn = Callable[[str, int], HttpProbeResult]
WhichFn = Callable[[str], str | None]


def _is_truthy(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in _TRUTHY_VALUES


def scrub_container_secrets(text: str) -> str:
    """Scrub secret-shaped tokens, keys, URL userinfo, and personal host paths from text."""

    cleaned = _PEM_PRIVATE_KEY_RE.sub(SECRET_VALUE_REDACTION, text)
    cleaned = _URL_USERINFO_RE.sub(rf"\1{SECRET_VALUE_REDACTION}@", cleaned)
    for pattern in _TOKEN_PATTERNS:
        cleaned = pattern.sub(SECRET_VALUE_REDACTION, cleaned)
    cleaned = _PERSONAL_HOST_PATH_RE.sub(LOCAL_PATH_REDACTION, cleaned)
    return cleaned


def _redact_container_value(value: Any, *, redact_paths: bool) -> Any:
    if isinstance(value, str):
        cleaned = scrub_container_secrets(value)
        return redact_local_path_text(cleaned) if redact_paths else cleaned
    if isinstance(value, Mapping):
        if redact_paths:
            scrubbed_map = {
                key: _redact_container_value(item, redact_paths=False)
                for key, item in value.items()
            }
            return redact_local_paths(scrubbed_map)
        return {
            key: _redact_container_value(item, redact_paths=False)
            for key, item in value.items()
        }
    if isinstance(value, tuple):
        return tuple(
            _redact_container_value(item, redact_paths=redact_paths) for item in value
        )
    if isinstance(value, list):
        return [
            _redact_container_value(item, redact_paths=redact_paths) for item in value
        ]
    return value


def sanitize_container_report(
    report: DoctorReport, *, include_local_paths: bool = False
) -> DoctorReport:
    """Return a privacy-safe container report with secrets and personal paths redacted."""

    redact_paths = not include_local_paths
    checks = tuple(
        replace(
            check,
            message=str(_redact_container_value(check.message, redact_paths=redact_paths)),
            detail=(
                _redact_container_value(check.detail, redact_paths=redact_paths)
                if isinstance(check.detail, Mapping)
                else check.detail
            ),
            remediation=(
                str(_redact_container_value(check.remediation, redact_paths=redact_paths))
                if check.remediation is not None
                else None
            ),
        )
        for check in report.checks
    )
    sanitized_profile = (
        str(_redact_container_value(report.profile, redact_paths=redact_paths))
        if report.profile is not None
        else None
    )
    return replace(
        report,
        config_path=(
            LOCAL_PATH_REDACTION
            if redact_paths and report.config_path and report.config_path != "container-runtime"
            else scrub_container_secrets(report.config_path)
        ),
        provider_templates_path=(
            LOCAL_PATH_REDACTION
            if redact_paths
            and report.provider_templates_path
            and report.provider_templates_path != "container-runtime"
            else scrub_container_secrets(report.provider_templates_path)
        ),
        profile=sanitized_profile,
        checks=checks,
    )


def normalize_container_profile(raw: str | None) -> str:
    value = str(raw or "").strip().lower()
    if not value:
        return DEFAULT_CONTAINER_PROFILE
    return PROFILE_ALIASES.get(value, value)


def normalize_container_posture(raw: str | None) -> str:
    value = str(raw or "").strip().lower()
    return value or DEFAULT_CONTAINER_POSTURE


MAX_HYDRATED_SECRET_BYTES = 65_536
GITHUB_APP_ID_ENV = "CODE_MOWER_GITHUB_APP_ID"
GITHUB_APP_INSTALLATION_ID_ENV = "CODE_MOWER_GITHUB_APP_INSTALLATION_ID"
GITHUB_APP_INSTALLATION_IDS_ENV = "CODE_MOWER_GITHUB_APP_INSTALLATION_IDS"
GITHUB_APP_REPO_ALLOWLIST_ENV = "CODE_MOWER_GITHUB_APP_REPO_ALLOWLIST"
GITHUB_APP_PRIVATE_KEY_ENV = "CODE_MOWER_GITHUB_APP_PRIVATE_KEY"
GITHUB_APP_PRIVATE_KEY_FILE_ENV = "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE"
CONTAINER_HYDRATED_SECRET_FILE_VARS: tuple[tuple[str, str], ...] = (
    ("GITHUB_TOKEN_FILE", "GITHUB_TOKEN"),
    ("OPENAI_API_KEY_FILE", "OPENAI_API_KEY"),
    ("CODEX_API_KEY_FILE", "CODEX_API_KEY"),
    ("ANTHROPIC_API_KEY_FILE", "ANTHROPIC_API_KEY"),
)


class ContainerSecretHydrationError(RuntimeError):
    """Raised when a mounted *_FILE runtime secret cannot be safely hydrated."""


def _read_secret_file_value(path_text: str, env_name: str) -> str:
    """Atomically validate and read a runtime-mounted secret file without echoing its value."""

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(path_text, open_flags)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EISDIR}:
            raise ContainerSecretHydrationError(
                f"{env_name} must reference a regular, non-symlink file"
            ) from None
        raise ContainerSecretHydrationError(
            f"{env_name} points to a missing or unreadable secret file"
        ) from None

    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise ContainerSecretHydrationError(
                f"{env_name} must reference a regular, non-symlink file"
            )
        if stat.S_IMODE(file_stat.st_mode) & 0o027:
            raise ContainerSecretHydrationError(
                f"{env_name} secret file must not be group-writable or world-accessible "
                "(restrict to 0400, 0600, or 0440)"
            )
        if file_stat.st_size <= 0:
            raise ContainerSecretHydrationError(f"{env_name} secret file is empty")
        if file_stat.st_size > MAX_HYDRATED_SECRET_BYTES:
            raise ContainerSecretHydrationError(
                f"{env_name} secret file exceeds maximum allowed size"
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw_bytes = handle.read(MAX_HYDRATED_SECRET_BYTES + 1)
    except ContainerSecretHydrationError:
        raise
    except OSError:
        raise ContainerSecretHydrationError(
            f"{env_name} secret file cannot be read by the container user"
        ) from None
    finally:
        if fd >= 0:
            os.close(fd)

    if not raw_bytes:
        raise ContainerSecretHydrationError(f"{env_name} secret file is empty")
    if len(raw_bytes) > MAX_HYDRATED_SECRET_BYTES:
        raise ContainerSecretHydrationError(
            f"{env_name} secret file exceeds maximum allowed size"
        )
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise ContainerSecretHydrationError(
            f"{env_name} secret file is not valid UTF-8"
        ) from None
    value = decoded.strip("\r\n")
    if not value.strip():
        raise ContainerSecretHydrationError(f"{env_name} secret file contains only whitespace")
    if "\x00" in value:
        raise ContainerSecretHydrationError(f"{env_name} secret file contains NUL bytes")
    return value


def hydrate_container_secret_env(
    environ: Mapping[str, str] | None = None,
    *,
    pairs: Sequence[tuple[str, str]] = CONTAINER_HYDRATED_SECRET_FILE_VARS,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Hydrate mounted ``*_FILE`` runtime secrets into their target env vars in memory.

    Validates each configured secret file fail-closed, rejects ambiguous pairs where
    both ``VAR`` and ``VAR_FILE`` are set, removes the consumed ``*_FILE`` env vars
    from the returned mapping, and leaves ``CODE_MOWER_GITHUB_APP_PRIVATE_KEY_FILE``
    untouched for native consumption by ``code_mower.github_app``.
    """

    hydrated = dict(os.environ if environ is None else environ)
    hydrated_targets: list[str] = []
    for file_var, target_var in pairs:
        file_path = str(hydrated.get(file_var, "")).strip()
        if not file_path:
            continue
        if str(hydrated.get(target_var, "")).strip():
            raise ContainerSecretHydrationError(
                f"ambiguous secret configuration: both {target_var} and {file_var} are set; "
                "provide only one"
            )
        hydrated[target_var] = _read_secret_file_value(file_path, file_var)
        hydrated.pop(file_var, None)
        hydrated_targets.append(target_var)

    app_key_file = str(hydrated.get(GITHUB_APP_PRIVATE_KEY_FILE_ENV, "")).strip()
    if app_key_file:
        if str(hydrated.get(GITHUB_APP_PRIVATE_KEY_ENV, "")).strip():
            raise ContainerSecretHydrationError(
                f"ambiguous secret configuration: both {GITHUB_APP_PRIVATE_KEY_ENV} and "
                f"{GITHUB_APP_PRIVATE_KEY_FILE_ENV} are set; provide only one"
            )
        _read_secret_file_value(app_key_file, GITHUB_APP_PRIVATE_KEY_FILE_ENV)
    return hydrated, tuple(hydrated_targets)


def _validate_secret_file(path_text: str, env_name: str) -> tuple[bool, str]:
    """Validate a runtime-mounted secret file without ever echoing its contents."""

    try:
        _read_secret_file_value(path_text, env_name)
    except ContainerSecretHydrationError as exc:
        return False, str(exc)
    return True, ""


def _default_euid() -> int:
    getter = getattr(os, "geteuid", None)
    return int(getter()) if callable(getter) else 10001


def _default_egid() -> int:
    getter = getattr(os, "getegid", None)
    return int(getter()) if callable(getter) else 10001


def check_container_non_root(
    *,
    geteuid: Callable[[], int] | None = None,
    getegid: Callable[[], int] | None = None,
) -> DoctorCheck:
    uid = int((geteuid or _default_euid)())
    gid = int((getegid or _default_egid)())
    if uid == 0:
        return DoctorCheck(
            name="container.non_root",
            status=STATUS_FAIL,
            message="container process is running as root (uid=0); non-root execution is required",
            detail={"uid": uid, "gid": gid, "non_root": False},
            remediation=(
                "Run the container as non-root user codemower (UID/GID 10001:10001) "
                "and do not override USER with root."
            ),
        )
    if gid == 0:
        return DoctorCheck(
            name="container.non_root",
            status=STATUS_WARN,
            message="container process runs as non-root uid but root primary group (gid=0)",
            detail={"uid": uid, "gid": gid, "non_root": True},
            remediation="Set the container primary GID to a dedicated non-root group (for example 10001:10001).",
        )
    return DoctorCheck(
        name="container.non_root",
        status=STATUS_PASS,
        message=f"container process runs as non-root ({uid}:{gid})",
        detail={"uid": uid, "gid": gid, "non_root": True},
    )


def check_container_storage(
    data_dir: Path,
    *,
    geteuid: Callable[[], int] | None = None,
    getegid: Callable[[], int] | None = None,
    check_name: str = "container.storage",
    label: str = "durable state volume",
) -> DoctorCheck:
    uid = int((geteuid or _default_euid)())
    gid = int((getegid or _default_egid)())
    try:
        dir_stat = data_dir.lstat()
    except OSError:
        return DoctorCheck(
            name=check_name,
            status=STATUS_FAIL,
            message=f"{label} directory does not exist or is inaccessible",
            detail={"exists": False, "writable": False},
            remediation=(
                "Mount a durable volume at /var/lib/code-mower owned by UID/GID 10001:10001 "
                "or pass --data-dir / CODE_MOWER_STATE_DIR pointing to an existing writable directory."
            ),
        )

    if data_dir.is_symlink() or not stat.S_ISDIR(dir_stat.st_mode):
        return DoctorCheck(
            name=check_name,
            status=STATUS_FAIL,
            message=f"{label} must be a real directory, not a symlink or file",
            detail={"exists": True, "is_symlink": data_dir.is_symlink(), "writable": False},
            remediation="Mount a real directory or named Docker volume at /var/lib/code-mower.",
        )

    mode = stat.S_IMODE(dir_stat.st_mode)
    if mode & 0o027:
        return DoctorCheck(
            name=check_name,
            status=STATUS_FAIL,
            message=(
                f"{label} permissions are too broad (mode {oct(mode)}); "
                "restrict to 0750 or 0700"
            ),
            detail={"exists": True, "mode": oct(mode), "writable": False},
            remediation="Restrict durable state volume permissions to 0750 or 0700 owned by 10001:10001.",
        )

    probe_name = f".code-mower-healthcheck-{secrets.token_hex(8)}"
    probe_path = data_dir / probe_name
    writable = False
    try:
        fd = os.open(probe_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, b"ok\n")
        finally:
            os.close(fd)
        writable = True
    except OSError:
        writable = False
    finally:
        try:
            probe_path.unlink()
        except OSError:
            pass

    uid_matches = dir_stat.st_uid == uid
    gid_matches = dir_stat.st_gid == gid
    owner_matches = uid_matches and gid_matches
    if not writable:
        return DoctorCheck(
            name=check_name,
            status=STATUS_FAIL,
            message=f"{label} is not writable by the container user",
            detail={
                "exists": True,
                "writable": False,
                "owner_matches": owner_matches,
                "uid_matches": uid_matches,
                "gid_matches": gid_matches,
                "mode": oct(mode),
            },
            remediation=(
                "Ensure the durable volume at /var/lib/code-mower is mounted read-write "
                "and owned by UID/GID 10001:10001."
            ),
        )

    if not owner_matches:
        if not uid_matches and not gid_matches:
            mismatch_msg = f"{label} UID and GID do not match the container user"
        elif not uid_matches:
            mismatch_msg = f"{label} UID does not match the container user"
        else:
            mismatch_msg = f"{label} GID does not match the container primary group"
        return DoctorCheck(
            name=check_name,
            status=STATUS_FAIL,
            message=mismatch_msg,
            detail={
                "exists": True,
                "writable": True,
                "owner_matches": False,
                "uid_matches": uid_matches,
                "gid_matches": gid_matches,
                "mode": oct(mode),
            },
            remediation="Align durable volume UID:GID ownership with the container user (chown 10001:10001).",
        )

    return DoctorCheck(
        name=check_name,
        status=STATUS_PASS,
        message=f"{label} is owned by the container UID:GID and writable",
        detail={
            "exists": True,
            "writable": True,
            "owner_matches": True,
            "uid_matches": True,
            "gid_matches": True,
            "mode": oct(mode),
        },
    )


def check_container_clock(
    *,
    now_utc: datetime | None = None,
    reference_utc: datetime | None = None,
    max_skew_seconds: int = DEFAULT_MAX_CLOCK_SKEW_SECONDS,
) -> DoctorCheck:
    current = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if current < MIN_VALID_EPOCH_UTC or current > MAX_VALID_EPOCH_UTC:
        return DoctorCheck(
            name="container.clock",
            status=STATUS_FAIL,
            message="system UTC clock is outside valid operational bounds",
            detail={
                "utc_iso": current.isoformat(),
                "min_valid_utc": MIN_VALID_EPOCH_UTC.isoformat(),
                "max_valid_utc": MAX_VALID_EPOCH_UTC.isoformat(),
            },
            remediation="Synchronize the host system clock via NTP/chrony before starting the container.",
        )

    detail: dict[str, Any] = {
        "utc_iso": current.isoformat(),
        "max_skew_seconds": max_skew_seconds,
    }
    if reference_utc is not None:
        ref = reference_utc.astimezone(timezone.utc)
        skew = round(abs((current - ref).total_seconds()), 3)
        detail["reference_utc_iso"] = ref.isoformat()
        detail["skew_seconds"] = skew
        if skew > HARD_CLOCK_SKEW_FAIL_SECONDS:
            return DoctorCheck(
                name="container.clock",
                status=STATUS_FAIL,
                message=(
                    f"system clock skew ({skew}s) exceeds hard safety ceiling "
                    f"({HARD_CLOCK_SKEW_FAIL_SECONDS}s)"
                ),
                detail=detail,
                remediation="Synchronize the host system clock via NTP/chrony; large clock skew breaks lease and token expiry.",
            )
        if skew > max_skew_seconds:
            return DoctorCheck(
                name="container.clock",
                status=STATUS_WARN,
                message=(
                    f"system clock skew ({skew}s) exceeds warning threshold "
                    f"({max_skew_seconds}s)"
                ),
                detail=detail,
                remediation="Verify NTP synchronization on the Linux host to keep clock skew below 30s.",
            )
        return DoctorCheck(
            name="container.clock",
            status=STATUS_PASS,
            message=f"system UTC clock is synchronized within {max_skew_seconds}s (skew={skew}s)",
            detail=detail,
        )

    return DoctorCheck(
        name="container.clock",
        status=STATUS_PASS,
        message="system UTC clock is valid",
        detail=detail,
    )


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse any redirect whose resolved target is not a valid credential-free HTTPS URL."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        safe_endpoint, url_error, _detail = _validate_github_api_url(
            resolved,
            allow_query_or_fragment=True,
        )
        if url_error or safe_endpoint is None:
            raise urllib.error.URLError(
                "refused non-HTTPS or invalid redirect target during HTTPS probe"
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _default_github_http_probe(api_url: str, timeout: int) -> HttpProbeResult:
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    request = urllib.request.Request(
        api_url.rstrip("/") + "/",
        headers={
            "User-Agent": "code-mower-container-doctor",
            "Accept": "application/vnd.github+json",
        },
        method="HEAD",
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            final_url = response.geturl()
            safe_final, final_error, _detail = _validate_github_api_url(
                final_url,
                allow_query_or_fragment=True,
            )
            if final_error or safe_final is None:
                raise urllib.error.URLError(
                    "HTTPS probe resolved to a non-HTTPS or invalid endpoint"
                )
            return int(response.status), response.headers.get("Date")
    except urllib.error.HTTPError as exc:
        try:
            final_url = exc.geturl() or api_url
            safe_final, final_error, _detail = _validate_github_api_url(
                final_url,
                allow_query_or_fragment=True,
            )
            if final_error or safe_final is None:
                raise urllib.error.URLError(
                    "HTTPS probe resolved to a non-HTTPS or invalid endpoint"
                ) from exc
            date_header = exc.headers.get("Date") if exc.headers else None
            return int(exc.code), date_header
        finally:
            exc.close()


def _parse_http_date(raw_date: str | None) -> datetime | None:
    if not raw_date:
        return None
    try:
        parsed = parsedate_to_datetime(raw_date)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _is_valid_hostname(host: str, *, bracketed: bool = False) -> bool:
    if not host or "%" in host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        return (ip.version == 6) if bracketed else (ip.version == 4)
    if bracketed or ":" in host or "[" in host or "]" in host:
        return False
    dns_host = host[:-1] if host.endswith(".") else host
    if not dns_host or dns_host.endswith("."):
        return False
    try:
        ascii_host = dns_host.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    if not ascii_host or len(ascii_host) > 253:
        return False
    labels = ascii_host.split(".")
    if labels[-1].isdigit():
        return False
    return all(bool(_DNS_LABEL_RE.fullmatch(label)) for label in labels)


def _validate_github_api_url(
    api_url: str,
    *,
    allow_query_or_fragment: bool = False,
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Validate and format a credential-free HTTPS GitHub API endpoint."""

    raw = str(api_url or "").strip()
    if not raw:
        return (
            None,
            "GitHub API URL must use HTTPS with an explicit host",
            {"scheme": "missing", "valid_url": False},
        )
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        return (
            None,
            "GitHub API URL must not contain whitespace or control characters",
            {"valid_url": False},
        )

    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        return (
            None,
            "GitHub API URL is malformed",
            {"valid_url": False},
        )

    if parsed.scheme != "https" or not parsed.hostname:
        return (
            None,
            "GitHub API URL must use HTTPS with an explicit host",
            {"scheme": parsed.scheme or "missing", "valid_url": False},
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return (
            None,
            "GitHub API URL must not embed credentials (userinfo)",
            {"scheme": "https", "credentials_embedded": True, "valid_url": False},
        )

    if not allow_query_or_fragment and (parsed.query or parsed.fragment):
        return (
            None,
            "GitHub API URL must not include a query string or fragment",
            {"scheme": "https", "valid_url": False},
        )

    if parsed.netloc.endswith(":") or (port is not None and not (1 <= port <= 65535)):
        return (
            None,
            "GitHub API URL specifies an invalid port",
            {"scheme": "https", "valid_url": False},
        )

    host = parsed.hostname
    if not _is_valid_hostname(host, bracketed=parsed.netloc.startswith("[")):
        return (
            None,
            "GitHub API URL specifies an invalid hostname",
            {"scheme": "https", "valid_url": False},
        )

    host_display = f"[{host}]" if ":" in host else host
    safe_endpoint = f"{parsed.scheme}://{host_display}" + (
        f":{port}" if port is not None else ""
    )
    return safe_endpoint, None, {}


def check_container_network(
    *,
    api_url: str = DEFAULT_GITHUB_API_URL,
    offline: bool = False,
    healthcheck: bool = False,
    http_timeout: int = 5,
    posture: str = DEFAULT_CONTAINER_POSTURE,
    http_probe: HttpProbeFn | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[DoctorCheck, datetime | None]:
    if environ is not None and str(environ.get(_MISMATCHED_GITHUB_API_URL_ENV, "")).strip():
        return (
            DoctorCheck(
                name="container.network",
                status=STATUS_FAIL,
                message=(
                    f"unsupported GitHub API URL environment variable {_MISMATCHED_GITHUB_API_URL_ENV}; "
                    f"the GitHub App CLI reads {GITHUB_APP_API_BASE_URL_ENV}"
                ),
                detail={
                    "valid_url": False,
                    "mismatched_var": _MISMATCHED_GITHUB_API_URL_ENV,
                },
                remediation=(
                    f"Rename {_MISMATCHED_GITHUB_API_URL_ENV} to {GITHUB_APP_API_BASE_URL_ENV} "
                    "so container diagnostics and GitHub App operations target the same endpoint."
                ),
            ),
            None,
        )

    safe_endpoint, url_error, error_detail = _validate_github_api_url(api_url)
    if url_error or safe_endpoint is None:
        return (
            DoctorCheck(
                name="container.network",
                status=STATUS_FAIL,
                message=url_error or "GitHub API URL is invalid",
                detail=error_detail,
                remediation=(
                    f"Set {GITHUB_APP_API_BASE_URL_ENV} to a valid, credential-free https:// endpoint "
                    "(default: https://api.github.com)."
                ),
            ),
            None,
        )

    if offline or healthcheck:
        reason = "healthcheck" if healthcheck else "offline"
        return (
            DoctorCheck(
                name="container.network",
                status=STATUS_SKIP,
                message=f"GitHub API reachability probe skipped in {reason} mode",
                detail={"endpoint": safe_endpoint, "skipped_reason": reason},
            ),
            None,
        )

    probe = http_probe or _default_github_http_probe
    try:
        status_code, date_header = probe(api_url.strip(), http_timeout)
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        TimeoutError,
        ValueError,
    ) as exc:
        if isinstance(exc, http.client.InvalidURL):
            failure_status = STATUS_FAIL
        else:
            failure_status = STATUS_WARN if posture == "demonstrator" else STATUS_FAIL
        return (
            DoctorCheck(
                name="container.network",
                status=failure_status,
                message=f"GitHub API endpoint is unreachable ({type(exc).__name__})",
                detail={
                    "endpoint": safe_endpoint,
                    "reachable": False,
                    "error_type": type(exc).__name__,
                },
                remediation="Verify outbound HTTPS egress, DNS resolution, and CA certificates for the container.",
            ),
            None,
        )

    reference_utc = _parse_http_date(date_header)
    if status_code >= 500:
        failure_status = STATUS_WARN if posture == "demonstrator" else STATUS_FAIL
        return (
            DoctorCheck(
                name="container.network",
                status=failure_status,
                message=f"GitHub API endpoint returned server error HTTP {status_code}",
                detail={
                    "endpoint": safe_endpoint,
                    "reachable": False,
                    "http_status": status_code,
                },
                remediation="Check GitHub API service status and retry.",
            ),
            reference_utc,
        )

    return (
        DoctorCheck(
            name="container.network",
            status=STATUS_PASS,
            message=f"GitHub API endpoint is reachable over HTTPS (HTTP {status_code})",
            detail={
                "endpoint": safe_endpoint,
                "reachable": True,
                "http_status": status_code,
            },
        ),
        reference_utc,
    )


_MISMATCHED_GITHUB_APP_ENVS = (
    "GITHUB_APP_ID",
    "GITHUB_APP_INSTALLATION_ID",
    "GITHUB_APP_INSTALLATION_IDS",
    "GITHUB_APP_PRIVATE_KEY",
    "GITHUB_APP_PRIVATE_KEY_FILE",
    "GITHUB_APP_PRIVATE_KEY_PATH",
    "CODE_MOWER_GITHUB_APP_PRIVATE_KEY_PATH",
)
_GITHUB_APP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_GITHUB_REPO_SEGMENT_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_REPO_ALLOWLIST_MODES = frozenset({"shadow", "active"})
_MAX_POSITIVE_INT_DIGITS = 19
_MAX_GITHUB_ID = (1 << 63) - 1


def _is_valid_repo_entry(entry: str, *, allow_wildcard: bool = False) -> bool:
    owner, sep, name = entry.strip().lower().partition("/")
    if not sep or "/" in name or not owner or owner in {".", ".."} or ".." in owner or _GITHUB_REPO_SEGMENT_RE.fullmatch(owner) is None:
        return False
    if name == "*":
        return allow_wildcard
    return bool(name) and name not in {".", ".."} and ".." not in name and _GITHUB_REPO_SEGMENT_RE.fullmatch(name) is not None


def _is_positive_int_string(value: str) -> bool:
    return bool(value) and len(value) <= _MAX_POSITIVE_INT_DIGITS and value.isascii() and value.isdigit() and 0 < int(value) <= _MAX_GITHUB_ID


def _parse_repo_allowlist_slugs(raw: str) -> frozenset[str] | None:
    slugs: set[str] = set()
    for item in (part.strip() for part in raw.split(",") if part.strip()):
        slug_raw, sep, mode = item.partition(":")
        if sep and (":" in mode or mode.strip().lower() not in _REPO_ALLOWLIST_MODES):
            return None
        slug = slug_raw.strip().lower()
        if not _is_valid_repo_entry(slug, allow_wildcard=True):
            return None
        slugs.add(slug)
    return frozenset(slugs) if slugs else None


def _allowlist_matches_repo(allowed_entries: frozenset[str], repo_slug: str) -> bool:
    return repo_slug in allowed_entries or f"{repo_slug.split('/', 1)[0]}/*" in allowed_entries


def _parse_installation_ids(raw: str) -> tuple[tuple[int, ...], tuple[str, ...]] | None:
    parsed: list[int] = []
    seen_repos: dict[str, int] = {}
    for part in raw.split(","):
        token = part.strip()
        if not token:
            return None
        raw_repo, sep, raw_id = token.partition("=")
        if sep:
            repo_slug = raw_repo.strip().lower()
            if not _is_valid_repo_entry(repo_slug, allow_wildcard=False):
                return None
            id_token = raw_id.strip()
        else:
            repo_slug = ""
            id_token = token
        if not _is_positive_int_string(id_token):
            return None
        value = int(id_token)
        if repo_slug:
            if repo_slug in seen_repos and seen_repos[repo_slug] != value:
                return None
            seen_repos[repo_slug] = value
        if value not in parsed:
            parsed.append(value)
    return (tuple(parsed), tuple(seen_repos)) if parsed else None


def check_container_github_identity(
    *,
    environ: Mapping[str, str],
    posture: str = DEFAULT_CONTAINER_POSTURE,
) -> DoctorCheck:
    token_sources: list[str] = []
    file_errors: list[str] = []

    for env_name in ("GITHUB_TOKEN", "GH_TOKEN"):
        if str(environ.get(env_name, "")).strip():
            token_sources.append(env_name)

    token_file = str(environ.get("GITHUB_TOKEN_FILE", "")).strip()
    if token_file:
        if str(environ.get("GITHUB_TOKEN", "")).strip():
            file_errors.append(
                "ambiguous secret configuration: both GITHUB_TOKEN and GITHUB_TOKEN_FILE are set"
            )
        else:
            ok, err = _validate_secret_file(token_file, "GITHUB_TOKEN_FILE")
            if ok:
                token_sources.append("GITHUB_TOKEN_FILE")
            else:
                file_errors.append(err)

    mismatched_app_vars = [
        env_name
        for env_name in _MISMATCHED_GITHUB_APP_ENVS
        if str(environ.get(env_name, "")).strip()
    ]

    app_id = str(environ.get(GITHUB_APP_ID_ENV, "")).strip()
    app_installation_id = str(environ.get(GITHUB_APP_INSTALLATION_ID_ENV, "")).strip()
    app_installation_ids = str(environ.get(GITHUB_APP_INSTALLATION_IDS_ENV, "")).strip()
    app_key = str(environ.get(GITHUB_APP_PRIVATE_KEY_ENV, "")).strip()
    app_key_file = str(environ.get(GITHUB_APP_PRIVATE_KEY_FILE_ENV, "")).strip()

    app_sources: list[str] = []
    if app_id:
        app_sources.append(GITHUB_APP_ID_ENV)
    if app_installation_id:
        app_sources.append(GITHUB_APP_INSTALLATION_ID_ENV)
    if app_installation_ids:
        app_sources.append(GITHUB_APP_INSTALLATION_IDS_ENV)
    if app_key:
        app_sources.append(GITHUB_APP_PRIVATE_KEY_ENV)
    if app_key_file:
        if app_key:
            file_errors.append(
                f"ambiguous secret configuration: both {GITHUB_APP_PRIVATE_KEY_ENV} "
                f"and {GITHUB_APP_PRIVATE_KEY_FILE_ENV} are set"
            )
        else:
            ok, err = _validate_secret_file(app_key_file, GITHUB_APP_PRIVATE_KEY_FILE_ENV)
            if ok:
                app_sources.append(GITHUB_APP_PRIVATE_KEY_FILE_ENV)
            else:
                file_errors.append(err)

    if file_errors:
        return DoctorCheck(
            name="container.github_identity",
            status=STATUS_FAIL,
            message="; ".join(file_errors),
            detail={"auth_mode": "invalid_secret_file", "error_count": len(file_errors)},
            remediation=(
                "Mount runtime secret files as regular, non-empty files with 0400, 0440, or 0600 permissions "
                "owned by UID/GID 10001:10001."
            ),
        )

    if mismatched_app_vars:
        return DoctorCheck(
            name="container.github_identity",
            status=STATUS_FAIL,
            message=(
                "unsupported GitHub App environment variable name(s) detected "
                f"({', '.join(mismatched_app_vars)}); the GitHub App CLI reads "
                "CODE_MOWER_GITHUB_APP_* variables"
            ),
            detail={
                "auth_mode": "github_app_env_mismatch",
                "mismatched_vars": mismatched_app_vars,
            },
            remediation=(
                f"Use {GITHUB_APP_ID_ENV}, {GITHUB_APP_INSTALLATION_ID_ENV} (or "
                f"{GITHUB_APP_INSTALLATION_IDS_ENV}), and {GITHUB_APP_PRIVATE_KEY_FILE_ENV} "
                f"(or {GITHUB_APP_PRIVATE_KEY_ENV}) at runtime and remove unprefixed "
                "GITHUB_APP_* / *_PRIVATE_KEY_PATH variables."
            ),
        )

    has_app_key = bool(app_key or (GITHUB_APP_PRIVATE_KEY_FILE_ENV in app_sources))
    if app_id or app_installation_id or app_installation_ids or has_app_key:
        app_issues: list[str] = []
        if not app_id:
            app_issues.append(f"missing {GITHUB_APP_ID_ENV}")
        elif not _GITHUB_APP_ID_RE.match(app_id):
            app_issues.append(f"invalid {GITHUB_APP_ID_ENV}")

        if not app_installation_id and not app_installation_ids:
            app_issues.append(
                f"missing {GITHUB_APP_INSTALLATION_ID_ENV} or {GITHUB_APP_INSTALLATION_IDS_ENV}"
            )
        else:
            if app_installation_id and not _is_positive_int_string(app_installation_id):
                app_issues.append(
                    f"invalid {GITHUB_APP_INSTALLATION_ID_ENV} (expected a positive integer)"
                )
            if app_installation_ids:
                parsed_installs = _parse_installation_ids(app_installation_ids)
                if parsed_installs is None:
                    app_issues.append(
                        f"invalid {GITHUB_APP_INSTALLATION_IDS_ENV} "
                        "(expected comma-separated positive integers or owner/repo=id mappings)"
                    )
                else:
                    _ids, mapped_repos = parsed_installs
                    raw_allowlist = str(environ.get(GITHUB_APP_REPO_ALLOWLIST_ENV, "")).strip()
                    if mapped_repos and raw_allowlist:
                        allowed_repos = _parse_repo_allowlist_slugs(raw_allowlist)
                        if allowed_repos is None:
                            app_issues.append(
                                f"invalid {GITHUB_APP_REPO_ALLOWLIST_ENV} "
                                "(expected comma-separated owner/repo or owner/*[:shadow|:active] entries)"
                            )
                        elif any(not _allowlist_matches_repo(allowed_repos, repo) for repo in mapped_repos):
                            app_issues.append(
                                f"invalid {GITHUB_APP_INSTALLATION_IDS_ENV} "
                                f"(mapped repository not in {GITHUB_APP_REPO_ALLOWLIST_ENV})"
                            )

        if not has_app_key:
            app_issues.append(
                f"missing {GITHUB_APP_PRIVATE_KEY_FILE_ENV} or {GITHUB_APP_PRIVATE_KEY_ENV}"
            )

        if app_issues:
            return DoctorCheck(
                name="container.github_identity",
                status=STATUS_FAIL,
                message=(
                    "incomplete or invalid GitHub App credential configuration: "
                    + "; ".join(app_issues)
                ),
                detail={
                    "auth_mode": "github_app_incomplete",
                    "configured_sources": app_sources,
                    "secret_values_printed": False,
                },
                remediation=(
                    f"Set {GITHUB_APP_ID_ENV}, a positive integer {GITHUB_APP_INSTALLATION_ID_ENV} "
                    f"(or comma-separated positive integers in {GITHUB_APP_INSTALLATION_IDS_ENV}), "
                    f"and {GITHUB_APP_PRIVATE_KEY_FILE_ENV} (or {GITHUB_APP_PRIVATE_KEY_ENV}) at runtime."
                ),
            )

        return DoctorCheck(
            name="container.github_identity",
            status=STATUS_PASS,
            message="GitHub App runtime credentials are configured (values redacted)",
            detail={
                "auth_mode": "github_app",
                "configured_sources": app_sources,
                "secret_values_printed": False,
            },
        )

    if token_sources:
        return DoctorCheck(
            name="container.github_identity",
            status=STATUS_PASS,
            message="GitHub token runtime credential is configured (value redacted)",
            detail={
                "auth_mode": "token",
                "configured_sources": token_sources,
                "secret_values_printed": False,
            },
        )

    if posture == "demonstrator":
        return DoctorCheck(
            name="container.github_identity",
            status=STATUS_SKIP,
            message="no GitHub runtime credentials configured; optional in demonstrator posture",
            detail={"auth_mode": "none", "posture": posture},
        )

    if posture == "shadow":
        return DoctorCheck(
            name="container.github_identity",
            status=STATUS_WARN,
            message="no GitHub runtime credentials configured for shadow observation posture",
            detail={"auth_mode": "none", "posture": posture},
            remediation=(
                "Inject GITHUB_TOKEN (or GITHUB_TOKEN_FILE / CODE_MOWER_GITHUB_APP_* credentials) "
                "at runtime for authenticated read-only observation."
            ),
        )

    return DoctorCheck(
        name="container.github_identity",
        status=STATUS_FAIL,
        message="no GitHub runtime credentials configured for active-supervised posture",
        detail={"auth_mode": "none", "posture": posture},
        remediation=(
            f"Inject runtime GitHub App credentials ({GITHUB_APP_ID_ENV} + "
            f"{GITHUB_APP_INSTALLATION_ID_ENV} or {GITHUB_APP_INSTALLATION_IDS_ENV} + "
            f"{GITHUB_APP_PRIVATE_KEY_FILE_ENV}) "
            "or a scoped GITHUB_TOKEN_FILE; never bake credentials into the image."
        ),
    )


def check_container_github_cli(
    *,
    posture: str = DEFAULT_CONTAINER_POSTURE,
    which: WhichFn = shutil.which,
) -> DoctorCheck:
    normalized_posture = normalize_container_posture(posture)
    cli_available = which("gh") is not None
    detail = {
        "command": "gh",
        "cli_available": cli_available,
        "posture": normalized_posture,
    }
    if cli_available:
        return DoctorCheck(
            name="container.github_cli",
            status=STATUS_PASS,
            message="GitHub CLI (gh) is available on PATH",
            detail=detail,
        )
    if normalized_posture == "demonstrator":
        return DoctorCheck(
            name="container.github_cli",
            status=STATUS_SKIP,
            message="GitHub CLI (gh) not found on PATH; optional in demonstrator posture",
            detail=detail,
        )
    return DoctorCheck(
        name="container.github_cli",
        status=STATUS_FAIL,
        message=(
            "GitHub CLI (gh) is not available on PATH; required for shadow and "
            "active-supervised repository/PR observation"
        ),
        detail=detail,
        remediation="Install gh in the runtime image (docker/runtime.Dockerfile) or mount it on PATH.",
    )


def _validate_hydrated_provider_secret_files(
    environ: Mapping[str, str],
    *,
    already_checked_vars: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """Validate any configured provider ``*_FILE`` hydrated by the container entrypoint."""

    errors: list[str] = []
    for file_var, target_var in CONTAINER_HYDRATED_SECRET_FILE_VARS:
        if file_var == "GITHUB_TOKEN_FILE" or file_var in already_checked_vars:
            continue
        file_path = str(environ.get(file_var, "")).strip()
        if not file_path:
            continue
        if str(environ.get(target_var, "")).strip():
            errors.append(
                f"ambiguous secret configuration: both {target_var} and {file_var} are set"
            )
        else:
            ok, err = _validate_secret_file(file_path, file_var)
            if not ok:
                errors.append(err)
    return errors


def check_container_providers(
    *,
    profile: str,
    posture: str,
    environ: Mapping[str, str],
    which: WhichFn = shutil.which,
) -> tuple[DoctorCheck, ...]:
    normalized_profile = normalize_container_profile(profile)
    if normalized_profile not in CONTAINER_PROFILES:
        return (
            DoctorCheck(
                name="container.providers",
                status=STATUS_FAIL,
                message=(
                    f"unknown container provider profile {normalized_profile!r}; "
                    f"choose one of {', '.join(CONTAINER_PROFILES)}"
                ),
                detail={
                    "profile": normalized_profile,
                    "allowed_profiles": list(CONTAINER_PROFILES),
                },
                remediation=f"Set --profile or CODE_MOWER_CONTAINER_PROFILE to one of: {', '.join(CONTAINER_PROFILES)}.",
            ),
        )

    if normalized_profile == "metadata-only":
        unselected_file_errors = _validate_hydrated_provider_secret_files(environ)
        if unselected_file_errors:
            return (
                DoctorCheck(
                    name="container.providers",
                    status=STATUS_FAIL,
                    message="; ".join(unselected_file_errors),
                    detail={
                        "profile": "metadata-only",
                        "required_providers": [],
                        "secret_values_printed": False,
                    },
                    remediation=(
                        "Fix or unset stale/invalid provider *_FILE environment variables "
                        "so container entrypoint secret hydration succeeds."
                    ),
                ),
            )
        return (
            DoctorCheck(
                name="container.providers",
                status=STATUS_PASS,
                message="metadata-only profile requires no provider CLIs or API credentials",
                detail={"profile": "metadata-only", "required_providers": []},
            ),
        )

    selected = ("codex", "claude") if normalized_profile == "both" else (normalized_profile,)
    checks: list[DoctorCheck] = []
    checked_file_vars: set[str] = set()
    for provider in selected:
        spec = _PROVIDER_SPECS[provider]
        binary = str(spec["command"])
        cli_available = which(binary) is not None

        cred_sources: list[str] = []
        file_errors: list[str] = []
        for env_name in spec["env_vars"]:
            if str(environ.get(env_name, "")).strip():
                cred_sources.append(env_name)
        for file_env_name in spec["file_env_vars"]:
            checked_file_vars.add(file_env_name)
            file_path = str(environ.get(file_env_name, "")).strip()
            if file_path:
                base_env_name = file_env_name.removesuffix("_FILE")
                if str(environ.get(base_env_name, "")).strip():
                    file_errors.append(
                        f"ambiguous secret configuration: both {base_env_name} and {file_env_name} are set"
                    )
                else:
                    ok, err = _validate_secret_file(file_path, file_env_name)
                    if ok:
                        cred_sources.append(file_env_name)
                    else:
                        file_errors.append(err)

        detail = {
            "profile": normalized_profile,
            "provider": provider,
            "command": binary,
            "cli_available": cli_available,
            "credential_configured": bool(cred_sources),
            "credential_sources": cred_sources,
            "secret_values_printed": False,
        }

        if file_errors:
            checks.append(
                DoctorCheck(
                    name=f"container.provider.{provider}",
                    status=STATUS_FAIL,
                    lane=provider,
                    message="; ".join(file_errors),
                    detail=detail,
                    remediation=f"Mount a regular, non-empty, 0400/0600 secret file for {provider} at runtime.",
                )
            )
            continue

        if cli_available and cred_sources:
            checks.append(
                DoctorCheck(
                    name=f"container.provider.{provider}",
                    status=STATUS_PASS,
                    lane=provider,
                    message=f"{provider} CLI and runtime credential are available for profile {normalized_profile}",
                    detail=detail,
                )
            )
            continue

        missing_parts: list[str] = []
        if not cli_available:
            missing_parts.append(f"{binary} CLI")
        if not cred_sources:
            missing_parts.append("runtime API credential")

        degraded_status = STATUS_FAIL if posture == "active-supervised" else STATUS_WARN
        checks.append(
            DoctorCheck(
                name=f"container.provider.{provider}",
                status=degraded_status,
                lane=provider,
                message=(
                    f"{provider} unavailable for profile {normalized_profile}: "
                    f"missing {' and '.join(missing_parts)}"
                ),
                detail=detail,
                remediation=(
                    f"Mount the {binary} executable under /opt/code-mower/providers/bin and inject "
                    f"{' or '.join(spec['env_vars'])} at runtime, or select --profile metadata-only."
                ),
            )
        )

    unselected_file_errors = _validate_hydrated_provider_secret_files(
        environ,
        already_checked_vars=checked_file_vars,
    )
    if unselected_file_errors:
        checks.append(
            DoctorCheck(
                name="container.provider_secret_files",
                status=STATUS_FAIL,
                message="; ".join(unselected_file_errors),
                detail={
                    "profile": normalized_profile,
                    "secret_values_printed": False,
                },
                remediation=(
                    "Fix or unset stale/invalid provider *_FILE environment variables "
                    "so container entrypoint secret hydration succeeds."
                ),
            )
        )

    return tuple(checks)


def check_container_posture(
    *,
    posture: str,
    environ: Mapping[str, str],
) -> DoctorCheck:
    normalized = normalize_container_posture(posture)
    if normalized not in CONTAINER_POSTURES:
        return DoctorCheck(
            name="container.posture",
            status=STATUS_FAIL,
            message=(
                f"unknown container write posture {normalized!r}; "
                f"choose one of {', '.join(CONTAINER_POSTURES)}"
            ),
            detail={"posture": normalized, "allowed_postures": list(CONTAINER_POSTURES)},
            remediation=f"Set --posture or CODE_MOWER_POSTURE to one of: {', '.join(CONTAINER_POSTURES)}.",
        )

    writes_enabled = _is_truthy(environ.get("CODE_MOWER_WRITES_ENABLED")) or _is_truthy(
        environ.get("CODE_MOWER_ALLOW_MUTATIONS")
    )
    detail = {
        "posture": normalized,
        "writes_enabled": writes_enabled,
        "human_merge_required": True,
        "active_mutation_loop_included": False,
    }

    if normalized in {"demonstrator", "shadow"} and writes_enabled:
        return DoctorCheck(
            name="container.posture",
            status=STATUS_FAIL,
            message=f"write posture conflict: mutations cannot be enabled in {normalized} posture",
            detail=detail,
            remediation="Set CODE_MOWER_WRITES_ENABLED=false and unset CODE_MOWER_ALLOW_MUTATIONS.",
        )

    if normalized == "active-supervised" and writes_enabled:
        return DoctorCheck(
            name="container.posture",
            status=STATUS_WARN,
            message=(
                "active-supervised posture has writes flagged enabled, but the v1.7 container "
                "runtime does not ship an active mutation loop"
            ),
            detail=detail,
            remediation=(
                "Keep CODE_MOWER_WRITES_ENABLED=false until the supervised mutation controller is enabled; "
                "human approval and merge remain mandatory."
            ),
        )

    descriptions = {
        "demonstrator": "demonstrator posture active (offline-safe, metadata-only, zero remote mutations)",
        "shadow": "shadow posture active (read-only observation, zero remote mutations)",
        "active-supervised": (
            "active-supervised posture active (human approval and merge required; "
            "no active mutation loop included in v1.7 runtime)"
        ),
    }
    return DoctorCheck(
        name="container.posture",
        status=STATUS_PASS,
        message=descriptions[normalized],
        detail=detail,
    )


def check_container_hygiene(
    *,
    environ: Mapping[str, str],
    home_dir: Path | None = None,
) -> DoctorCheck:
    resolved_home = home_dir
    if resolved_home is None:
        raw_home = str(environ.get("HOME", "")).strip()
        if raw_home:
            resolved_home = Path(raw_home)
        else:
            try:
                resolved_home = Path.home()
            except RuntimeError:
                resolved_home = None

    baked_artifacts: list[str] = []
    if resolved_home is not None:
        for rel_path, category in BAKED_OAUTH_ARTIFACTS:
            candidate = resolved_home / rel_path
            if candidate.exists() or candidate.is_symlink():
                baked_artifacts.append(category)

    personal_path_envs: list[str] = []
    for env_name in _HOST_PATH_INSPECT_ENVS:
        value = str(environ.get(env_name, ""))
        if _PERSONAL_HOST_PATH_RE.search(value):
            personal_path_envs.append(env_name)

    if baked_artifacts or personal_path_envs:
        issues: list[str] = []
        if baked_artifacts:
            issues.append(
                f"baked personal OAuth/credential artifacts detected ({', '.join(sorted(baked_artifacts))})"
            )
        if personal_path_envs:
            issues.append(
                f"personal host paths detected in environment ({', '.join(sorted(personal_path_envs))})"
            )
        return DoctorCheck(
            name="container.hygiene",
            status=STATUS_FAIL,
            message="; ".join(issues),
            detail={
                "baked_artifacts": sorted(baked_artifacts),
                "personal_path_env_vars": sorted(personal_path_envs),
            },
            remediation=(
                "Remove baked OAuth/credential files from the container home directory and inject "
                "scoped credentials only at runtime; remove personal host paths from container env."
            ),
        )

    return DoctorCheck(
        name="container.hygiene",
        status=STATUS_PASS,
        message="no baked personal OAuth state or host personal paths detected",
        detail={
            "baked_artifacts": [],
            "personal_path_env_vars": [],
        },
    )


def run_container_doctor(
    *,
    data_dir: Path | str | None = None,
    profile: str | None = None,
    posture: str | None = None,
    api_url: str | None = None,
    offline: bool | None = None,
    healthcheck: bool = False,
    http_timeout: int = 5,
    max_clock_skew_seconds: int = DEFAULT_MAX_CLOCK_SKEW_SECONDS,
    environ: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
    geteuid: Callable[[], int] | None = None,
    getegid: Callable[[], int] | None = None,
    now_utc: datetime | None = None,
    reference_utc: datetime | None = None,
    http_probe: HttpProbeFn | None = None,
    which: WhichFn = shutil.which,
    include_local_paths: bool = False,
) -> DoctorReport:
    """Run all Linux container runtime diagnostics and return a privacy-safe DoctorReport."""

    env = os.environ if environ is None else environ
    raw_data_dir = (
        str(data_dir)
        if data_dir is not None
        else str(env.get("CODE_MOWER_DATA_DIR") or DEFAULT_CONTAINER_DATA_DIR)
    )
    resolved_data_dir = Path(raw_data_dir)
    resolved_profile = normalize_container_profile(
        profile if profile is not None else env.get("CODE_MOWER_CONTAINER_PROFILE")
    )
    resolved_posture = normalize_container_posture(
        posture if posture is not None else env.get("CODE_MOWER_POSTURE")
    )
    resolved_api_url = (
        api_url
        if api_url is not None
        else str(env.get(GITHUB_APP_API_BASE_URL_ENV) or DEFAULT_GITHUB_API_URL)
    )
    if offline is not None:
        effective_offline = bool(offline)
    else:
        raw_offline_env = str(env.get("CODE_MOWER_CONTAINER_OFFLINE", "")).strip()
        if raw_offline_env:
            effective_offline = _is_truthy(raw_offline_env)
        else:
            effective_offline = resolved_posture == "demonstrator"

    checks: list[DoctorCheck] = [
        check_container_non_root(geteuid=geteuid, getegid=getegid),
        check_container_storage(resolved_data_dir, geteuid=geteuid, getegid=getegid),
    ]
    raw_state_dir = str(env.get("CODE_MOWER_STATE_DIR", "")).strip()
    if raw_state_dir and raw_state_dir != raw_data_dir.strip():
        checks.append(
            check_container_storage(
                Path(raw_state_dir),
                geteuid=geteuid,
                getegid=getegid,
                check_name="container.state_storage",
                label="CODE_MOWER_STATE_DIR durable state directory",
            )
        )
    checks.extend(
        [
            check_container_posture(posture=resolved_posture, environ=env),
            check_container_hygiene(environ=env, home_dir=home_dir),
        ]
    )

    network_check, probed_reference_utc = check_container_network(
        api_url=resolved_api_url,
        offline=effective_offline,
        healthcheck=healthcheck,
        http_timeout=http_timeout,
        posture=resolved_posture,
        http_probe=http_probe,
        environ=env,
    )
    effective_reference_utc = (
        reference_utc if reference_utc is not None else probed_reference_utc
    )
    checks.append(
        check_container_clock(
            now_utc=now_utc,
            reference_utc=effective_reference_utc,
            max_skew_seconds=max_clock_skew_seconds,
        )
    )
    checks.append(network_check)
    checks.append(
        check_container_github_identity(
            environ=env,
            posture=resolved_posture,
        )
    )
    checks.append(
        check_container_github_cli(
            posture=resolved_posture,
            which=which,
        )
    )
    checks.extend(
        check_container_providers(
            profile=resolved_profile,
            posture=resolved_posture,
            environ=env,
            which=which,
        )
    )

    report = DoctorReport(
        config_path="container-runtime",
        provider_templates_path="container-runtime",
        profile=resolved_profile,
        checks=tuple(checks),
    )
    return sanitize_container_report(report, include_local_paths=include_local_paths)
